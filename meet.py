#!/usr/bin/env -S uv run --script
# /// script
# dependencies = ["google-genai", "pywebview", "markdown", "httpx", "icalendar", "recurring-ical-events",
#   "pyobjc-framework-Cocoa; sys_platform == 'darwin'"]
# ///
"""meet: record meetings (mic + call audio) and turn them into notes with Gemini.

  meet              open the app (record, see status, browse all transcripts)
  meet file.m4a     transcribe an existing recording in Terminal (no window)
  meet --setup      install dependencies and build the audio helper (used by the installer)

Files (MEET_DIR, default ~/Desktop/MeetingNotes):
  recordings/<id>.m4a     audio
  notes/<id>.md           notes + transcript
  notes/<id>.json         meeting info (name, time, status)
"""
import json, os, re, shutil, subprocess, sys, threading, time
from datetime import datetime
from pathlib import Path

def bundled(name):
    """Path of a binary shipped inside Meet.app, or None when running as a script."""
    base = getattr(sys, "_MEIPASS", None)
    if base and (Path(base) / name).exists():
        return str(Path(base) / name)
    return None


FFMPEG = bundled("bin/ffmpeg") or "ffmpeg"
APP_VERSION = "dev"  # set by the build (GitHub Actions)
REPO = "memby-org/meet-recorder"
CONFIG = Path("~/.config/meet/config.json").expanduser()
KEYCHAIN_SERVICE = "meet-gemini-api-key"
DEFAULTS = {"mic": "default", "sys": "system", "model": "gemini-3.8-flash",
            "folder": "~/Desktop/MeetingNotes", "me": ""}


def load_config():
    try:
        return json.loads(CONFIG.read_text())
    except Exception:
        return {}


def save_config(**kw):
    cfg = {**load_config(), **kw}
    cfg = {k: v for k, v in cfg.items() if v not in (None, "")}
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds the private calendar link
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(cfg, indent=2))
    os.chmod(CONFIG, 0o600)


def apply_settings():
    """Settings screen > environment variables > defaults."""
    global MIC, SYS, MODEL, OUT, REC, NOTES, LOGS, ME
    cfg = load_config()
    MIC = cfg.get("mic") or os.environ.get("MEET_MIC") or DEFAULTS["mic"]
    SYS = cfg.get("sys") or os.environ.get("MEET_SYS") or DEFAULTS["sys"]
    MODEL = cfg.get("model") or os.environ.get("GEMINI_MODEL") or DEFAULTS["model"]
    OUT = Path(cfg.get("folder") or os.environ.get("MEET_DIR") or DEFAULTS["folder"]).expanduser()
    # reuse existing folders whatever their capitalisation (older versions used Notes/ and Recordings/)
    def pick(name):
        for cand in (name, name.capitalize()):
            if (OUT / cand).is_dir():
                return OUT / cand
        return OUT / name
    REC, NOTES, LOGS = pick("recordings"), pick("notes"), OUT / ".logs"
    ME = cfg.get("me") or first_name() or "the user"


def get_key():
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except FileNotFoundError:
        pass
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def set_key(key):
    import getpass
    key = key.strip()
    # Google has more than one key format; accept any plain ASCII token (Test checks it for real).
    # Quotes/backslashes are refused because the key is passed inside a quoted `security` command.
    if not re.fullmatch(r"[\x21-\x7e]{20,400}", key) or '"' in key or "\\" in key:
        raise RuntimeError("That doesn't look like an API key (check for spaces or missing characters).")
    # sent through stdin of `security -i`, so the key is not visible in the process list
    cmd = f'add-generic-password -U -a "{getpass.getuser()}" -s "{KEYCHAIN_SERVICE}" -w "{key}"\n'
    r = subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or "Could not save the key to Keychain.")


def first_name():
    try:
        import pwd
        n = pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0].split()
        return n[0] if n else ""
    except Exception:
        return ""


def list_audio_devices():
    r = subprocess.run([FFMPEG, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                       capture_output=True, text=True)
    out, audio = [], False
    for line in r.stderr.splitlines():
        if "audio devices" in line:
            audio = True
            continue
        m = re.search(r"\]\s*\[(\d+)\]\s*(.+)$", line)
        if audio and m:
            out.append(m.group(2).strip())
    return out

PROMPT = """You are given a meeting recording (Google Meet/Slack, mostly Lithuanian, sometimes English).
The audio is STEREO: the LEFT channel is {me} (the user's own mic); the RIGHT channel is the
other participants (call audio). Label left-channel speech "{me}".
If speech is too faint or unclear, write "(neaišku)" instead of guessing words.
If the recording contains little or no intelligible speech, output only "# (no speech)" and stop.
Never invent people, names, topics or tasks that are not clearly audible.
Write the notes in the meeting's main language. Be precise; never invent tasks, names or dates
that were not said.

Output Markdown with exactly these sections:
# <short meeting title>
## Summary
3-5 bullet points.
## Decisions
Bullets. Write "None" if none.
## Tasks
Checklist: `- [ ] Task — owner — deadline` (use "?" when owner/deadline not stated).
## Key discussion points
Bullets grouped by topic.
## Open questions
Bullets.
## Transcript
Verbatim transcript with timestamps [mm:ss] and speaker labels
(real names if said, otherwise Speaker A, Speaker B...).
Rules: use the fewest speakers that fit the voices. Write each utterance once; never repeat
lines or invent speakers. Skip silence. A short meeting gets a short transcript.
"""

PROMPT_HEAD = PROMPT[:PROMPT.index("Output Markdown")]
NOTES_PROMPT = PROMPT_HEAD + """Output Markdown with exactly these sections (no transcript):
# <short meeting title>
## Summary
3-5 bullet points.
## Decisions
Bullets. Write "None" if none.
## Tasks
Checklist: `- [ ] Task — owner — deadline` (use "?" when owner/deadline not stated).
## Key discussion points
Bullets grouped by topic.
## Open questions
Bullets.
"""
TRANSCRIPT_PROMPT = PROMPT_HEAD + """Output only the transcript, in Markdown, starting with the line "## Transcript".
Verbatim, with timestamps [mm:ss] and speaker labels (real names if said, otherwise Speaker A, Speaker B...).
Rules: use the fewest speakers that fit the voices. Write each utterance once; never repeat
lines or invent speakers. Skip silence. A short meeting gets a short transcript.
"""


# ---------- storage ----------

def ensure_dirs():
    for d in (REC, NOTES, LOGS):
        d.mkdir(parents=True, exist_ok=True)


def slug(name):
    s = re.sub(r"[^\w-]+", "-", name, flags=re.UNICODE).strip("-")
    return s[:40] or "meeting"


def meta_path(mid):
    return NOTES / f"{mid}.json"


def load_meta(mid):
    try:
        return json.loads(meta_path(mid).read_text(encoding="utf-8"))
    except Exception:
        return None


def save_meta(meta):
    p = meta_path(meta["id"])
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def update_meta(mid, **kw):
    meta = load_meta(mid) or {"id": mid}
    meta.update(kw)
    save_meta(meta)
    return meta


def md_title(text):
    m = re.search(r"^#\s+(.+)$", text, re.M)
    return m.group(1).strip() if m else None


def parse_stem_time(stem):
    for fmt, n in (("%Y-%m-%d_%H%M%S", 17), ("%Y-%m-%d_%H%M", 15)):
        try:
            return datetime.strptime(stem[:n], fmt)
        except ValueError:
            pass
    return None


def migrate_legacy():
    """Move old flat-folder files (<stamp>.m4a / <stamp>.md) into recordings/ and notes/."""
    stems = {p.stem for p in OUT.glob("*.m4a")} | {p.stem for p in OUT.glob("*.md")}
    for stem in stems:
        audio, md = OUT / f"{stem}.m4a", OUT / f"{stem}.md"
        if audio.exists():
            shutil.move(str(audio), REC / audio.name)
        text = ""
        if md.exists():
            text = md.read_text(encoding="utf-8", errors="replace")
            shutil.move(str(md), NOTES / md.name)
        if not meta_path(stem).exists():
            t = parse_stem_time(stem) or datetime.fromtimestamp((REC / f"{stem}.m4a").stat().st_mtime
                                                                if (REC / f"{stem}.m4a").exists() else time.time())
            save_meta({"id": stem, "name": md_title(text) or f"Meeting {t:%m-%d %H:%M}", "started": t.isoformat(timespec="seconds"),
                       "ended": None, "duration": None,
                       "status": "done" if text else "stopped", "error": None})


def import_existing():
    """List meetings made before this app (notes/recordings without an info file)."""
    stems = {p.stem for p in NOTES.glob("*.md")} | {p.stem for p in REC.glob("*.m4a")}
    for stem in sorted(stems):
        if meta_path(stem).exists():
            continue
        md, audio = NOTES / f"{stem}.md", REC / f"{stem}.m4a"
        text = md.read_text(encoding="utf-8", errors="replace") if md.exists() else ""
        src = md if md.exists() else audio
        t = parse_stem_time(stem) or datetime.fromtimestamp(src.stat().st_mtime)
        rest = re.sub(r"^\d{4}-\d{2}-\d{2}_\d{4,6}_?", "", stem).replace("-", " ").replace("_", " ").strip()
        name = rest or md_title(text) or f"Meeting {t:%m-%d %H:%M}"
        save_meta({"id": stem, "name": name, "started": t.isoformat(timespec="seconds"),
                   "ended": None, "duration": None,
                   "status": "done" if text else "stopped",
                   "error": None if text else "Recorded before this app; no notes yet. Click Transcribe."})


def recover_orphans():
    """A meeting left 'recording'/'transcribing' means the app was closed mid-way."""
    for p in NOTES.glob("*.json"):
        meta = load_meta(p.stem)
        if meta and meta.get("status") in ("recording", "transcribing"):
            audio = REC / f"{p.stem}.m4a"
            try:
                finalize_audio(p.stem)
            except Exception:
                pass
            if audio.exists() and audio.stat().st_size > 0:
                update_meta(p.stem, status="stopped", error="App closed before notes were made. Click Transcribe.")
            else:
                update_meta(p.stem, status="failed", error="Recording was not saved.")


def snippet(text):
    m = re.search(r"^##\s+(Summary|Santrauka)\s*\n+\s*[*-]\s+(.+)$", text, re.M | re.I)
    return m.group(2).strip() if m else ""


FOLDER_COLORS = ["#5b6cff", "#ff8ad8", "#5ad1ff", "#ffb35a", "#5ee0a0", "#b56cff", "#ff6b6b", "#ffd166"]


def folders_path():
    return OUT / ".folders.json"


def load_folders():
    try:
        return json.loads(folders_path().read_text(encoding="utf-8"))
    except Exception:
        return []


def save_folders(folders):
    p = folders_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(folders, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def norm_name(name):
    return re.sub(r"\s+", " ", re.sub(r"[^\w ]+", " ", (name or "").lower())).strip()


def auto_folder(name):
    """Folder of the most recent earlier meeting with the same name, if it was filed."""
    want = norm_name(name)
    if not want:
        return None
    ids = {f["id"] for f in load_folders()}
    best = None
    for p in NOTES.glob("*.json"):
        meta = load_meta(p.stem) or {}
        if meta.get("folder") in ids and norm_name(meta.get("name")) == want:
            if best is None or (meta.get("started") or "") > (best.get("started") or ""):
                best = meta
    return best["folder"] if best else None


def list_meetings(q=""):
    q = q.strip().lower()
    out = []
    for p in NOTES.glob("*.json"):
        meta = load_meta(p.stem)
        if not meta:
            continue
        md = NOTES / f"{p.stem}.md"
        text = md.read_text(encoding="utf-8", errors="replace") if md.exists() else ""
        if q and q not in text.lower() and q not in meta.get("name", "").lower():
            continue
        out.append({**meta, "snippet": snippet(text)})
    out.sort(key=lambda m: m.get("started") or "", reverse=True)
    return out


def render_md(text):
    import markdown
    text = re.sub(r"^[*-]\s+([*-]\s+\[[ xX]\])", r"\1", text, flags=re.M)  # "*   - [ ]" -> "- [ ]"
    # The transcript comes from an AI listening to other people: treat it as untrusted.
    # Escape raw HTML so a spoken/injected "<img onerror=...>" is shown as text, never run.
    text = text.replace("&", "&amp;").replace("<", "&lt;")
    html = markdown.markdown(text, extensions=["sane_lists", "nl2br"])
    html = re.sub(r"</?(a|img)\b[^>]*>", "", html, flags=re.I)  # no links or remote images either
    def ts(m):
        h, mi, se = (m.group(1), m.group(2), m.group(3)) if m.group(3) else ("0", m.group(1), m.group(2))
        return f'<span class="ts" data-t="{int(h) * 3600 + int(mi) * 60 + int(se)}">[{m.group(0)[1:-1]}]</span>'
    html = re.sub(r"\[(\d{1,2}):(\d{2})(?::(\d{2}))?\]", ts, html)
    html = re.sub(r"<li>\s*\[ \]\s*", '<li class="task">', html)
    html = re.sub(r"<li>\s*\[x\]\s*", '<li class="task done">', html, flags=re.I)
    return html


# ---------- transcription ----------

def dedupe(text):
    out, prev = [], None
    for line in text.splitlines():
        line = re.sub(r"((?:[^.!?\n]+[.!?]\s*){1,3}?)\1{2,}", r"\1", line)
        if line.strip() and line == prev:
            continue
        out.append(line)
        prev = line
    return "\n".join(out)


def loudness(path):
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path), "-af", "volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"max_volume: (-?[\d.]+) dB", r.stderr)
    return float(m.group(1)) if m else -91.0


def audio_len(path):
    """Length of an audio file in seconds (0 if unknown)."""
    try:
        out = subprocess.run([FFMPEG, "-i", str(path)], capture_output=True, text=True).stderr
        h, m, sec = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out).groups()
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except Exception:
        return 0


def transcribe(audio):
    from google import genai
    from google.genai import types
    key = get_key()
    if not key:
        raise RuntimeError("No Gemini API key. Add it in Settings.")
    client = genai.Client(api_key=key)
    f = client.files.upload(file=str(audio))
    while f.state and f.state.name == "PROCESSING":
        time.sleep(3)
        f = client.files.get(name=f.name)
    if f.state and f.state.name == "FAILED":
        raise RuntimeError("Gemini failed to process the audio.")
    def ask(prompt, cut=None):
        resp = client.models.generate_content(model=MODEL, contents=[f, prompt.replace("{me}", ME)],
            config=types.GenerateContentConfig(max_output_tokens=65536))
        text = (resp.text or "").strip()
        if text:
            if cut is not None:
                cand = (getattr(resp, "candidates", None) or [None])[0]
                r = getattr(getattr(cand, "finish_reason", None), "name", None)
                cut.append(r == "MAX_TOKENS")
            return text
        # say why: finish reason (e.g. MAX_TOKENS, SAFETY, RECITATION) and any block reason
        cand = (getattr(resp, "candidates", None) or [None])[0]
        reason = getattr(getattr(cand, "finish_reason", None), "name", None) or getattr(cand, "finish_reason", None)
        fb = getattr(resp, "prompt_feedback", None)
        block = getattr(getattr(fb, "block_reason", None), "name", None) if fb else None
        usage = getattr(resp, "usage_metadata", None)
        used = getattr(usage, "candidates_token_count", None) if usage else None
        raise RuntimeError("Gemini returned no answer"
                           + (f" (reason: {reason}" if reason else " (no reason given")
                           + (f", blocked: {block}" if block else "")
                           + (f", {used} tokens used" if used else "") + ").")

    try:
        # Two smaller requests instead of one huge one: long meetings no longer run out of answer space,
        # and the notes survive even if the transcript fails.
        notes = ask(NOTES_PROMPT)
        try:
            transcript = ask(TRANSCRIPT_PROMPT)
            # Gemini can stop mid-meeting when it runs out of answer space: continue from the last timestamp.
            total = audio_len(audio)
            for _ in range(6):
                stamps = re.findall(r"\[(\d{1,3}):(\d{2})\]", transcript)
                last = int(stamps[-1][0]) * 60 + int(stamps[-1][1]) if stamps else 0
                if not stamps or (total and last >= total - 45):
                    break
                cut = []
                more = ask(TRANSCRIPT_PROMPT + f"\nThe transcript up to [{last//60:02d}:{last%60:02d}] is already done. "
                           f"Continue the transcript from [{last//60:02d}:{last%60:02d}] to the end of the recording. "
                           "Output only the new lines, without the heading.", cut)
                lines = [l for l in more.splitlines() if not l.startswith("## ")]
                new = [l for l in lines if (m := re.match(r"\s*\[(\d{1,3}):(\d{2})\]", l)) is None
                       or int(m[1]) * 60 + int(m[2]) > last]
                if not any(re.match(r"\s*\[", l) for l in new):
                    break
                transcript = transcript.rstrip() + "\n" + "\n".join(new).strip()
            if not transcript.lstrip().startswith("## "):
                transcript = "## Transcript\n" + transcript
        except Exception as e:
            transcript = f"## Transcript\n(The transcript could not be made: {e} Click Transcribe to try again.)"
    finally:
        try:
            client.files.delete(name=f.name)
        except Exception:
            pass
    return dedupe(notes.rstrip() + "\n\n" + transcript.strip() + "\n")


# ---------- app logic ----------

# ---------- system audio without BlackHole (Core Audio process tap, macOS 14.2+) ----------

TAP_SWIFT = r'''
import Foundation
import CoreAudio
import AudioToolbox

// meet-audiotap <fifo>: captures all system audio output and writes raw float32 PCM to <fifo>.
// First line on stdout: "FORMAT <rate> <channels>".

func fail(_ msg: String, _ st: OSStatus = 0) -> Never {
    FileHandle.standardError.write("meet-audiotap: \(msg) (status \(st))\n".data(using: .utf8)!)
    exit(1)
}
guard CommandLine.arguments.count > 1 else { fail("usage: meet-audiotap <fifo>") }
let outPath = CommandLine.arguments[1]
signal(SIGPIPE, SIG_IGN)

func defaultOutputUID() -> String {
    var addr = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultSystemOutputDevice,
                                          mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    var dev = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    var st = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &dev)
    if st != noErr { fail("no default output device", st) }
    addr.mSelector = kAudioDevicePropertyDeviceUID
    var uid: Unmanaged<CFString>? = nil
    size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    st = AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, &uid)
    if st != noErr || uid == nil { fail("cannot read output device UID", st) }
    return uid!.takeRetainedValue() as String
}

let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
desc.uuid = UUID()
desc.name = "Meet call audio"
desc.isPrivate = true
desc.muteBehavior = .unmuted

var tapID = AudioObjectID(kAudioObjectUnknown)
var st = AudioHardwareCreateProcessTap(desc, &tapID)
if st != noErr { fail("cannot create audio tap (allow System Audio Recording for Terminal)", st) }

let outUID = defaultOutputUID()
let agg: [String: Any] = [
    kAudioAggregateDeviceNameKey: "Meet-Tap",
    kAudioAggregateDeviceUIDKey: UUID().uuidString,
    kAudioAggregateDeviceMainSubDeviceKey: outUID,
    kAudioAggregateDeviceIsPrivateKey: true,
    kAudioAggregateDeviceIsStackedKey: false,
    kAudioAggregateDeviceTapAutoStartKey: true,
    kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outUID]],
    kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                       kAudioSubTapUIDKey: desc.uuid.uuidString]],
]
var aggID = AudioObjectID(kAudioObjectUnknown)
st = AudioHardwareCreateAggregateDevice(agg as CFDictionary, &aggID)
if st != noErr { AudioHardwareDestroyProcessTap(tapID); fail("cannot create aggregate device", st) }

var fmtAddr = AudioObjectPropertyAddress(mSelector: kAudioTapPropertyFormat,
                                         mScope: kAudioObjectPropertyScopeGlobal,
                                         mElement: kAudioObjectPropertyElementMain)
var asbd = AudioStreamBasicDescription()
var fsize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
st = AudioObjectGetPropertyData(tapID, &fmtAddr, 0, nil, &fsize, &asbd)
if st != noErr { fail("cannot read tap format", st) }
if asbd.mFormatFlags & kAudioFormatFlagIsFloat == 0 || asbd.mBitsPerChannel != 32 { fail("unexpected tap format") }
let channels = Int(asbd.mChannelsPerFrame)
print("FORMAT \(Int(asbd.mSampleRate)) \(channels)")
fflush(stdout)

let fd = open(outPath, O_WRONLY)   // waits until ffmpeg opens the pipe
if fd < 0 { fail("cannot open output pipe") }

var procID: AudioDeviceIOProcID? = nil
func cleanup() {
    if let p = procID { AudioDeviceStop(aggID, p); AudioDeviceDestroyIOProcID(aggID, p) }
    AudioHardwareDestroyAggregateDevice(aggID)
    AudioHardwareDestroyProcessTap(tapID)
}

let writeQueue = DispatchQueue(label: "meet.write")
let ioQueue = DispatchQueue(label: "meet.io", qos: .userInteractive)
st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, ioQueue) { _, inData, _, _, _ in
    let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inData))
    var data = Data()
    if abl.count == 1 {
        guard let p = abl[0].mData else { return }
        data = Data(bytes: p, count: Int(abl[0].mDataByteSize))
    } else if abl.count > 1 {
        let n = abl.count, frames = Int(abl[0].mDataByteSize) / 4
        var out = [Float](repeating: 0, count: frames * n)
        for c in 0..<n {
            guard let p = abl[c].mData?.assumingMemoryBound(to: Float.self) else { continue }
            for i in 0..<frames { out[i * n + c] = p[i] }
        }
        data = out.withUnsafeBufferPointer { Data(buffer: $0) }
    }
    if data.isEmpty { return }
    writeQueue.async {
        data.withUnsafeBytes { raw in
            var off = 0
            while off < raw.count {
                let w = write(fd, raw.baseAddress! + off, raw.count - off)
                if w <= 0 { cleanup(); exit(0) }   // ffmpeg closed the pipe: recording stopped
                off += w
            }
        }
    }
}
if st != noErr { cleanup(); fail("cannot create IO proc", st) }
st = AudioDeviceStart(aggID, procID)
if st != noErr { cleanup(); fail("cannot start capture", st) }

signal(SIGTERM, SIG_IGN); signal(SIGINT, SIG_IGN)
let sources = [SIGTERM, SIGINT].map { sig -> DispatchSourceSignal in
    let s = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    s.setEventHandler { cleanup(); exit(0) }
    s.resume()
    return s
}
dispatchMain()
'''

TAP_PLIST = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.meet.audiotap</string>
<key>CFBundleName</key><string>Meet audio tap</string>
<key>NSAudioCaptureUsageDescription</key><string>Meet records the call audio of your meetings.</string>
</dict></plist>'''

TAP = {"status": "not checked", "path": None}


def mac_version():
    import platform
    try:
        return tuple(int(x) for x in platform.mac_ver()[0].split("."))
    except Exception:
        return ()


def build_tap():
    """Compile the helper once (needs macOS 14.2+ and Apple's command line tools)."""
    import hashlib, tempfile
    try:
        if bundled("bin/meet-audiotap"):
            TAP.update(status="ready", path=bundled("bin/meet-audiotap"))
            return TAP
        v = mac_version()
        if not v:
            raise RuntimeError("only works on macOS")
        if v < (14, 2):
            raise RuntimeError(f"needs macOS 14.2+, this Mac has {'.'.join(map(str, v))}")
        if not shutil.which("swiftc"):
            raise RuntimeError("Apple command line tools missing: run  xcode-select --install")
        h = hashlib.sha1(TAP_SWIFT.encode()).hexdigest()[:10]
        out = CONFIG.parent / "bin" / f"meet-audiotap-{h}"
        if not out.exists():
            TAP["status"] = "building"
            out.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory() as d:
                src, plist = Path(d) / "main.swift", Path(d) / "Info.plist"
                src.write_text(TAP_SWIFT)
                plist.write_text(TAP_PLIST)
                r = subprocess.run(["swiftc", "-O", "-o", str(out), str(src), "-Xlinker", "-sectcreate",
                                    "-Xlinker", "__TEXT", "-Xlinker", "__info_plist", "-Xlinker", str(plist)],
                                   capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    raise RuntimeError("build failed: " + (r.stderr.strip()[-300:] or "unknown error"))
        TAP.update(status="ready", path=str(out))
    except Exception as e:
        TAP.update(status=f"unavailable: {e}", path=None)
    return TAP


def start_tap(fifo, log):
    """Start the helper; returns (process, rate, channels)."""
    p = subprocess.Popen([TAP["path"], str(fifo)], stdout=subprocess.PIPE, stderr=log)
    import select
    ready, _, _ = select.select([p.stdout], [], [], 60)  # first run may wait for the permission prompt
    line = p.stdout.readline().decode(errors="replace").strip() if ready else ""
    m = re.match(r"FORMAT (\d+) (\d+)", line)
    if not m:
        p.kill()
        raise RuntimeError("System audio capture did not start (check System Settings > Privacy & Security > "
                           "Screen & System Audio Recording for Terminal).")
    return p, m.group(1), m.group(2)


def mic_input():
    """ffmpeg input arguments for the microphone (replaced by a test tone in automated tests)."""
    return ["-thread_queue_size", "4096", "-f", "avfoundation", "-i", f":{MIC}"]


def stop_ff(procs, tap=None, drain=()):
    """Finish recordings cleanly.
    procs: ffmpeg reading a device -> told to finish with 'q'.
    drain: ffmpeg reading the call-audio pipe -> finishes on its own once the helper closes the pipe."""
    procs = [p for p in procs if p is not None and p.poll() is None]
    drain = [p for p in drain if p is not None and p.poll() is None]
    for p in procs:
        try:
            p.stdin.write(b"q")
            p.stdin.flush()
        except Exception:
            pass
    if tap is not None and tap.poll() is None:
        tap.terminate()
        try:
            tap.wait(timeout=5)
        except Exception:
            tap.kill()
    for p in drain:
        try:
            p.wait(timeout=10)
        except Exception:
            try:
                p.stdin.write(b"q")
                p.stdin.flush()
            except Exception:
                pass
    for p in procs + drain:
        try:
            p.wait(timeout=20)
        except Exception:
            p.terminate()
            p.wait()


def finalize_audio(mid):
    """Combine the separate mic and call-audio files into recordings/<id>.m4a (left = you, right = others)."""
    out = REC / f"{mid}.m4a"
    mic_f, sys_f = LOGS / f"{mid}.mic.m4a", LOGS / f"{mid}.sys.m4a"
    if out.exists() and not mic_f.exists():
        return
    has_mic = mic_f.exists() and mic_f.stat().st_size > 2000
    has_sys = sys_f.exists() and sys_f.stat().st_size > 2000
    if not has_mic and not has_sys:
        if out.exists():
            return
        raise RuntimeError("Nothing was recorded.")
    dur = (load_meta(mid) or {}).get("duration") or 0
    end = f",atrim=end={int(dur) + 1}" if dur else ""
    mono = "aformat=sample_rates=48000:channel_layouts=mono,apad"
    if has_mic and has_sys:
        inputs = ["-i", str(mic_f), "-i", str(sys_f)]
        graph = f"[0:a]{mono}[m];[1:a]{mono}[s];[m][s]amerge=inputs=2{end}[a]"
    elif has_mic:
        inputs = ["-i", str(mic_f)]
        graph = f"[0:a]{mono},pan=stereo|c0=c0|c1=0*c0{end}[a]"
    else:
        inputs = ["-i", str(sys_f)]
        graph = f"[0:a]{mono},pan=stereo|c0=0*c0|c1=c0{end}[a]"
    if not end:  # unknown length: stop when the inputs end instead of padding forever
        graph = graph.replace(",apad", "")
    r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", graph,
                        "-map", "[a]", "-ar", "16000", "-c:a", "aac", "-b:a", "64k", str(out)],
                       capture_output=True, text=True)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError("Could not combine the recording: " + (r.stderr.strip()[-200:] or "unknown error"))
    warn = []
    if not has_mic or loudness(mic_f) < -60:
        warn.append("Your microphone recorded silence — check Settings → Microphone and that Meet is allowed "
                    "in System Settings → Privacy & Security → Microphone.")
    if not has_sys:
        warn.append("No call audio was recorded — only your microphone.")
    def secs(f):
        r = subprocess.run([FFMPEG, "-hide_banner", "-i", str(f), "-f", "null", "-"], capture_output=True, text=True)
        t = re.findall(r"time=(\d+):(\d+):([\d.]+)", r.stderr)
        return round(int(t[-1][0]) * 3600 + int(t[-1][1]) * 60 + float(t[-1][2]), 1) if t else None
    update_meta(mid, warning=" ".join(warn) or None,
                audio_seconds={"mic": secs(mic_f) if has_mic else 0, "call": secs(sys_f) if has_sys else 0})
    for f in (mic_f, sys_f):
        if f.exists():
            f.unlink()


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.mid = None
        self.started = None
        self.transcribing = set()
        self.on_change = lambda: None

    def state(self):
        with self.lock:
            return {
                "recording": self.proc is not None,
                "id": self.mid, "name": (load_meta(self.mid) or {}).get("name") if self.mid else None,
                "started": self.started,
                "transcribing": sorted(self.transcribing),
            }

    def start(self, name):
        with self.lock:
            if self.proc:
                return {"ok": False, "error": "Already recording."}
            ensure_dirs()
            now = datetime.now()
            name = name.strip() or f"Meeting {now:%H:%M}"
            folder = auto_folder(name)
            mid = f"{now:%Y-%m-%d_%H%M%S}_{slug(name)}"
            audio = REC / f"{mid}.m4a"
            log = open(LOGS / f"{mid}.log", "wb")
            tap, fifo, source = None, None, SYS
            if SYS == "system":
                try:
                    if TAP["status"] != "ready":
                        build_tap()
                    if TAP["status"] != "ready":
                        raise RuntimeError(TAP["status"])
                    fifo = LOGS / f"{mid}.fifo"
                    os.mkfifo(fifo)
                    tap, rate, ch = start_tap(fifo, log)
                    sys_in = ["-thread_queue_size", "4096", "-f", "f32le", "-ar", rate, "-ac", ch, "-i", str(fifo)]
                except Exception as e:
                    if fifo and fifo.exists():
                        fifo.unlink()
                    fifo = None
                    if "BlackHole 2ch" not in list_audio_devices():
                        log.close()
                        return {"ok": False, "error": f"Could not capture call audio: {e}"}
                    source = "BlackHole 2ch"  # fallback to the old setup
            if source != "system":
                sys_in = ["-f", "avfoundation", "-i", f":{source}"]
            # Mic and call audio go to two separate files, so one side stalling or failing
            # never stops the other. They are combined into one stereo file after Stop.
            mic_f, sys_f = LOGS / f"{mid}.mic.m4a", LOGS / f"{mid}.sys.m4a"

            def ff(inp, out):
                return subprocess.Popen(
                    [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *inp,
                     "-ac", "1", "-ar", "48000", "-c:a", "aac", "-b:a", "96k", str(out)],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
            mic_p = ff(mic_input(), mic_f)
            sys_p = ff(sys_in, sys_f)
        time.sleep(1.5)
        if mic_p.poll() is not None:
            stop_ff([], tap, drain=[sys_p]) if tap else stop_ff([sys_p])
            if fifo and fifo.exists():
                fifo.unlink()
            log.close()
            err = (LOGS / f"{mid}.log").read_text(errors="replace").strip()[-400:]
            return {"ok": False, "error": f"Could not start the microphone. {err or 'Check Settings → Microphone.'}"}
        sys_ok = sys_p.poll() is None
        if not sys_ok:
            stop_ff([], tap)
            tap = None
        with self.lock:
            self.proc, self.mid, self.started = mic_p, mid, time.time()
            self._sys, self._log, self._tap, self._fifo = (sys_p if sys_ok else None), log, tap, fifo
        save_meta({"id": mid, "name": name, "started": now.isoformat(timespec="seconds"),
                   "ended": None, "duration": None, "status": "recording", "error": None,
                   "folder": folder, "call_audio": (("system" if tap else source) if sys_ok else "none"),
                   "warning": None if sys_ok else "Call audio could not be recorded; only your microphone."})
        self.on_change()
        return {"ok": True, "id": mid}

    def stop(self, transcribe_after=True):
        with self.lock:
            proc, mid, started = self.proc, self.mid, self.started
            if not proc:
                return {"ok": False, "error": "Not recording."}
            self.proc = self.mid = self.started = None
            sys_p, tap, fifo, log = self._sys, self._tap, self._fifo, self._log
            if transcribe_after:
                self.transcribing.add(mid)  # shows "Making notes…" right away
        ended, duration = datetime.now().isoformat(timespec="seconds"), int(time.time() - started)

        def finish():
            # Finalizing the files can take a few seconds; done here so Stop responds instantly.
            if tap:
                stop_ff([proc], tap, drain=[sys_p])
            else:
                stop_ff([proc, sys_p])
            if fifo and fifo.exists():
                fifo.unlink()
            log.close()
            update_meta(mid, ended=ended, duration=duration, status="stopped")
            if transcribe_after:
                with self.lock:
                    self.transcribing.discard(mid)
                self.process(mid)
            self.on_change()

        if transcribe_after:
            update_meta(mid, status="transcribing", ended=ended, duration=duration)
            threading.Thread(target=finish, daemon=True).start()
            self.on_change()
        else:
            finish()  # app is closing: finish the files before it quits
        return {"ok": True, "id": mid}

    def process(self, mid):
        with self.lock:
            if mid in self.transcribing:
                return {"ok": False, "error": "Already transcribing."}
            self.transcribing.add(mid)
        update_meta(mid, status="transcribing", error=None)
        threading.Thread(target=self._process, args=(mid,), daemon=True).start()
        self.on_change()
        return {"ok": True}

    def _process(self, mid):
        audio = REC / f"{mid}.m4a"
        try:
            finalize_audio(mid)
            if not audio.exists():
                raise RuntimeError("Recording file is missing.")
            meta = load_meta(mid) or {}
            dur = meta.get("duration") or 0
            got = meta.get("audio_seconds") or {}
            heard = max(got.get("mic") or 0, got.get("call") or 0)
            perm = ("Check System Settings → Privacy & Security → Microphone and → Screen & System Audio "
                    "Recording: Meet must be allowed in both. Then quit and reopen Meet.")
            if dur >= 5 and got and heard < dur * 0.5 and not meta.get("force"):
                raise RuntimeError(f"Almost no audio was captured: microphone {got.get('mic') or 0} s and call "
                                   f"{got.get('call') or 0} s of a {dur} s recording. Notes were not made, so "
                                   f"nothing gets invented. {perm}")
            if loudness(audio) < -45 and not meta.get("force"):
                raise RuntimeError(f"The recording is silent. Notes were not made, so nothing gets invented. {perm}")
            text = transcribe(audio)
            (NOTES / f"{mid}.md").write_text(text, encoding="utf-8")
            update_meta(mid, status="done", error=None, model=MODEL)
        except Exception as e:
            msg = str(e)
            if "NOT_FOUND" in msg and "model" in msg.lower():
                msg = (f"The model '{MODEL}' isn't available for this key anymore. "
                       "Pick another in Settings → Model, then click Transcribe.")
            update_meta(mid, status="failed", error=msg[:500])
        finally:
            with self.lock:
                self.transcribing.discard(mid)
            self.on_change()


# ---------- calendar (Google Calendar via its private iCal link) ----------

def parse_events(ics_bytes, day=None, days=7):
    """Timed events from an .ics feed for `days` days from `day`, recurring ones included, in local time."""
    import icalendar, recurring_ical_events
    from datetime import timedelta
    day = day or datetime.now()
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    cal = icalendar.Calendar.from_ical(ics_bytes)
    out = []
    for ev in recurring_ical_events.of(cal).between(start, start + timedelta(days=days)):
        s, e = ev.get("DTSTART"), ev.get("DTEND")
        if not s or not isinstance(s.dt, datetime):
            continue  # skip all-day events
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        st = s.dt.astimezone().replace(tzinfo=None) if s.dt.tzinfo else s.dt
        en = (e.dt.astimezone().replace(tzinfo=None) if e and e.dt.tzinfo else e.dt) if e else st + timedelta(minutes=30)
        out.append({"uid": f"{ev.get('UID', '')}@{st.isoformat()}", "title": str(ev.get("SUMMARY", "Meeting")).strip(),
                    "start": st.isoformat(timespec="minutes"), "end": en.isoformat(timespec="minutes")})
    out.sort(key=lambda x: x["start"])
    return out


class Calendar:
    def __init__(self):
        self.events, self.error, self.fetched = [], None, 0
        self.dismissed, self.recorded = set(), set()
        self.lock = threading.Lock()

    @property
    def url(self):
        return load_config().get("ics_url")

    def refresh(self):
        url = self.url
        if not url:
            self.events, self.error = [], None
            return
        try:
            import httpx
            r = httpx.get(url, timeout=15, follow_redirects=True)
            r.raise_for_status()
            evs = parse_events(r.content)
            with self.lock:
                self.events, self.error, self.fetched = evs, None, time.time()
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code == 404:
                self.error = "Google says this link doesn't exist. Copy the Secret address in iCal format again."
            elif code:
                self.error = f"Google Calendar answered with error {code}."
            else:
                self.error = "Could not reach Google Calendar. Check your internet connection."
            # never include the URL itself: it is a password to the calendar

    def loop(self, on_change):
        while True:
            self.refresh()
            on_change()
            for _ in range(10):  # re-check 'meeting starting now' every 30 s, refetch every 5 min
                time.sleep(30)
                on_change()

    def now_event(self):
        now = datetime.now()
        with self.lock:
            for ev in self.events:
                st, en = datetime.fromisoformat(ev["start"]), datetime.fromisoformat(ev["end"])
                live = (st - now).total_seconds() <= 60 and now < en and (now - st).total_seconds() < 15 * 60
                if live and ev["uid"] not in self.dismissed and ev["uid"] not in self.recorded \
                        and not any((load_meta(p.stem) or {}).get("event", {}).get("uid") == ev["uid"]
                                    for p in NOTES.glob("*.json")):
                    return ev
        return None

    def find(self, uid):
        with self.lock:
            return next((e for e in self.events if e["uid"] == uid), None)


# ---------- self-update (Meet.app only) ----------

def vtuple(v):
    try:
        return tuple(int(x) for x in str(v).lstrip("v").split("."))
    except Exception:
        return ()


def app_bundle():
    if not getattr(sys, "frozen", False):
        return None
    for parent in Path(sys.executable).resolve().parents:
        if parent.suffix == ".app":
            return parent
    return None


class Updater:
    def __init__(self):
        self.state, self.latest, self.url, self.error = "idle", None, None, None

    def check(self):
        if not app_bundle() or APP_VERSION == "dev":
            self.state = "dev"
            return
        try:
            import httpx
            r = httpx.get(f"https://api.github.com/repos/{REPO}/releases/latest", timeout=15,
                          headers={"Accept": "application/vnd.github+json"})
            if r.status_code == 404:  # repo private or no releases yet
                self.state = "unavailable"
                return
            r.raise_for_status()
            j = r.json()
            asset = next((a for a in j.get("assets", []) if a.get("name") == "Meet.zip"), None)
            self.latest = str(j.get("tag_name", "")).lstrip("v")
            self.url = asset["browser_download_url"] if asset else None
            self.state = "available" if self.url and vtuple(self.latest) > vtuple(APP_VERSION) else "current"
        except Exception:
            self.state = "unavailable"

    def loop(self):
        while True:
            if self.state not in ("downloading", "restarting"):
                self.check()
            time.sleep(30 * 60)

    def install(self, quit_app):
        """Download, verify, swap Meet.app in place, relaunch."""
        import httpx, plistlib, shlex, tempfile
        prefix = f"https://github.com/{REPO}/releases/download/"
        try:
            if not (self.url or "").startswith(prefix):
                raise RuntimeError("Unexpected download address.")
            cur = app_bundle()
            if cur and "/AppTranslocation/" in str(cur):
                raise RuntimeError("macOS is running Meet from a temporary copy. Quit Meet, drag it into "
                                   "Applications in Finder, and open it from there; then update again.")
            if not cur or not os.access(cur.parent, os.W_OK):
                raise RuntimeError(f"Can't write to {cur.parent if cur else 'the app folder'}. Download the new version by hand.")
            self.state, self.error = "downloading", None
            tmp = Path(tempfile.mkdtemp(prefix="meet-update-"))
            zpath = tmp / "Meet.zip"
            with httpx.stream("GET", self.url, follow_redirects=True, timeout=180) as r:
                r.raise_for_status()
                with open(zpath, "wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
            subprocess.run(["ditto", "-x", "-k", str(zpath), str(tmp / "x")], check=True, capture_output=True)
            new = tmp / "x" / "Meet.app"
            info = plistlib.loads((new / "Contents" / "Info.plist").read_bytes())
            if info.get("CFBundleIdentifier") != "org.memby.meet":
                raise RuntimeError("Downloaded file is not Meet.")
            v = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(new)], capture_output=True)
            if v.returncode != 0:
                raise RuntimeError("Downloaded app failed the signature check.")
            q = shlex.quote
            old = Path(str(cur) + ".old")
            script = tmp / "swap.sh"
            script.write_text(f"""#!/bin/bash
while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.3; done
rm -rf {q(str(old))}
if mv {q(str(cur))} {q(str(old))} && mv {q(str(new))} {q(str(cur))}; then rm -rf {q(str(old))}
else [ -d {q(str(old))} ] && [ ! -d {q(str(cur))} ] && mv {q(str(old))} {q(str(cur))}; fi
open {q(str(cur))}
rm -rf {q(str(tmp))}
""")
            subprocess.Popen(["/bin/bash", str(script)], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.state = "restarting"
            quit_app()
        except Exception as e:
            self.state, self.error = "failed", str(e)[:200]


class AudioServer:
    """Serves recordings to the app window only: 127.0.0.1, random token, range requests for seeking."""

    def __init__(self):
        import secrets, hmac
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
        from urllib.parse import unquote
        token = secrets.token_hex(16)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                parts = self.path.split("?")[0].split("/")
                try:
                    if len(parts) != 3 or not hmac.compare_digest(parts[1], token):
                        raise ValueError
                    name = unquote(parts[2])
                    if not name.endswith(".m4a"):
                        raise ValueError
                    f = REC / f"{safe_id(name[:-4])}.m4a"
                    size = f.stat().st_size
                except Exception:
                    self.send_error(404)
                    return
                start, end = 0, size - 1
                m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
                if m and (m.group(1) or m.group(2)):
                    if m.group(1):
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else size - 1
                    else:
                        start = max(0, size - int(m.group(2)))
                    end = min(end, size - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Content-Type", "audio/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                with open(f, "rb") as fh:
                    fh.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = fh.read(min(65536, left))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        left -= len(chunk)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port, self.token = self.httpd.server_address[1], token
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, mid):
        from urllib.parse import quote
        return f"http://127.0.0.1:{self.port}/{self.token}/{quote(mid)}.m4a"


def to_trash(path):
    """Move a file to the macOS Trash (recoverable). Falls back to ~/.Trash."""
    path = Path(path)
    if not path.exists():
        return
    try:
        from Foundation import NSFileManager, NSURL
        ok, _, err = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
            NSURL.fileURLWithPath_(str(path)), None, None)
        if ok:
            return
    except Exception:
        pass
    trash = Path.home() / ".Trash"
    trash.mkdir(exist_ok=True)
    dest = trash / path.name
    if dest.exists():
        dest = trash / f"{path.stem} {datetime.now():%H%M%S}{path.suffix}"
    shutil.move(str(path), dest)


SECTION_KEYS = [
    ("summary", "Summary", ("summary", "santrauka")),
    ("decisions", "Decisions", ("decision", "sprendim")),
    ("tasks", "Tasks", ("task", "užduot", "uzduot", "action")),
    ("points", "Key points", ("key discussion", "discussion", "diskusij", "punkt")),
    ("questions", "Open questions", ("question", "klausim")),
    ("transcript", "Transcript", ("transcript", "transkrip")),
]


def section_key(heading):
    h = heading.lower()
    for key, _, words in SECTION_KEYS:
        if any(w in h for w in words):
            return key
    return None


def split_sections(md):
    """[(key, text)] for each '## ' section of the notes."""
    out, cur, key = [], [], None
    for line in md.splitlines():
        if line.startswith("## "):
            if cur:
                out.append((key, "\n".join(cur).strip()))
            key, cur = section_key(line), [line]
        elif line.startswith("# ") and not out and not cur:
            continue
        elif cur:
            cur.append(line)
    if cur:
        out.append((key, "\n".join(cur).strip()))
    return out


def sections_text(md, keys, name=None):
    parts = [t for k, t in split_sections(md) if k in keys]
    title = name or md_title(md) or "Meeting"
    return (f"# {title}\n\n" + "\n\n".join(parts)).strip() + "\n"


def summary_text(md, name=None):
    """Title + Summary, Decisions and Tasks (any language the notes use), ready to paste."""
    return sections_text(md, {"summary", "decisions", "tasks"}, name)


def clipboard(text):
    """Copy text as UTF-8. pbcopy alone guesses Mac Roman inside a GUI app (no LANG), mangling ą/ė/š."""
    try:
        from AppKit import NSPasteboard, NSPasteboardTypeString
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        if pb.setString_forType_(text, NSPasteboardTypeString):
            return
    except Exception:
        pass
    env = {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8", "LC_CTYPE": "UTF-8"}
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), env=env)


def safe_id(mid):
    mid = str(mid or "")
    if not re.fullmatch(r"[\w .()-]{1,120}", mid) or mid.startswith("."):
        raise ValueError("bad meeting id")
    return mid


class Api:
    """Methods callable from the page as window.pywebview.api.<name>()."""

    def __init__(self, rec, cal):
        self._rec = rec
        self._cal = cal
        self._main = None
        self._upd = Updater()
        self._audio = None
        self._quit = lambda: None

    def status(self):
        ev = self._cal.now_event()
        return {**self._rec.state(), "now_event": ev}

    def start(self, name=""):
        return self._rec.start(name or "")

    def start_event(self, uid):
        ev = self._cal.find(uid)
        if not ev:
            return {"ok": False, "error": "Event not found."}
        r = self._rec.start(ev["title"])
        if r.get("ok"):
            self._cal.recorded.add(uid)
            update_meta(r["id"], event={"uid": ev["uid"], "title": ev["title"], "start": ev["start"], "end": ev["end"]})
        return r

    def dismiss_event(self, uid):
        self._cal.dismissed.add(uid)
        self._rec.on_change()

    def stop(self):
        return self._rec.stop()

    def list(self, q=""):
        return list_meetings(q or "")

    def folders(self):
        return load_folders()

    def create_folder(self, name):
        name = (name or "").strip()[:60]
        if not name:
            return {"ok": False, "error": "Give the folder a name."}
        fs = load_folders()
        if any(f["name"].lower() == name.lower() for f in fs):
            return {"ok": False, "error": "A folder with this name already exists."}
        import secrets
        f = {"id": secrets.token_hex(4), "name": name, "color": FOLDER_COLORS[len(fs) % len(FOLDER_COLORS)]}
        save_folders(fs + [f])
        return {"ok": True, "folder": f}

    def rename_folder(self, fid, name):
        name = (name or "").strip()[:60]
        fs = load_folders()
        for f in fs:
            if f["id"] == fid and name:
                f["name"] = name
        save_folders(fs)
        return {"ok": bool(name)}

    def delete_folder(self, fid):
        save_folders([f for f in load_folders() if f["id"] != fid])
        for p in NOTES.glob("*.json"):
            meta = load_meta(p.stem)
            if meta and meta.get("folder") == fid:
                update_meta(p.stem, folder=None)
        return {"ok": True}

    def move(self, mid, fid=None):
        mid = safe_id(mid)
        if fid and fid not in {f["id"] for f in load_folders()}:
            return {"ok": False, "error": "Folder not found."}
        update_meta(mid, folder=fid or None)
        return {"ok": True}

    def get(self, mid):
        mid = safe_id(mid)
        meta = load_meta(mid)
        if not meta:
            return None
        md = NOTES / f"{mid}.md"
        text = md.read_text(encoding="utf-8", errors="replace") if md.exists() else ""
        has_audio = (REC / f"{mid}.m4a").exists()
        if has_audio and self._audio is None:
            try:
                self._audio = AudioServer()
            except Exception:
                pass
        present = [k for k, _ in split_sections(text) if k]
        return {**meta, "html": render_md(text) if text else "", "has_audio": has_audio,
                "sections": [{"key": k, "label": lbl} for k, lbl, _ in SECTION_KEYS if k in present],
                "audio_url": self._audio.url(mid) if (has_audio and self._audio) else None}

    def retry(self, mid, force=False):
        mid = safe_id(mid)
        if not (REC / f"{mid}.m4a").exists():
            return {"ok": False, "error": "The recording was deleted, so it can't be transcribed again."}
        old = NOTES / f"{mid}.md"
        if old.exists():  # keep the previous notes in case the new ones are worse
            shutil.copy2(old, LOGS / f"{mid}.previous.md")
        update_meta(mid, force=bool(force))
        return self._rec.process(mid)

    def delete(self, mid, what="all"):
        mid = safe_id(mid)
        s = self._rec.state()
        if s["id"] == mid or mid in s["transcribing"]:
            return {"ok": False, "error": "This meeting is still recording or making notes."}
        try:
            to_trash(REC / f"{mid}.m4a")
            if what == "all":
                for f in (NOTES / f"{mid}.md", meta_path(mid), LOGS / f"{mid}.log"):
                    to_trash(f)
            elif load_meta(mid):
                update_meta(mid, audio_deleted=True)
        except Exception as e:
            return {"ok": False, "error": f"Could not delete: {str(e)[:200]}"}
        return {"ok": True}

    def rename(self, mid, name):
        mid = safe_id(mid)
        name = (name or "").strip()
        if name:
            update_meta(mid, name=name)
        return {"ok": bool(name)}

    def copy(self, mid, part="all"):
        mid = safe_id(mid)
        md = NOTES / f"{mid}.md"
        if not md.exists():
            return {"ok": False}
        text = md.read_text(encoding="utf-8", errors="replace")
        if part == "summary":
            text = summary_text(text, (load_meta(mid) or {}).get("name"))
        elif isinstance(part, list):
            text = sections_text(text, set(part), (load_meta(mid) or {}).get("name"))
        clipboard(text)
        return {"ok": True}

    def reveal(self, mid):
        mid = safe_id(mid)
        target = NOTES / f"{mid}.md"
        if not target.exists():
            target = REC / f"{mid}.m4a"
        subprocess.run(["open", "-R", str(target)] if target.exists() else ["open", str(OUT)])

    def show_main(self):
        if self._main:
            self._main.show()
            self._main.restore()

    def user(self):
        return {"name": ME if ME != "the user" else ""}

    def settings(self):
        key = get_key() or ""
        cfg = load_config()
        try:
            devices = list_audio_devices()
        except Exception:
            devices = []
        return {"key_set": bool(key), "key_hint": key[-4:] if key else "",
                "model": MODEL, "mic": MIC, "sys": SYS, "me": ME if ME != "the user" else "",
                "folder": str(OUT).replace(str(Path.home()), "~"), "tap": TAP["status"], "calendar": bool(cfg.get("ics_url")),
                "cal_count": len(self.calendar()["events"]), "cal_error": self._cal.error,
                "devices": devices}

    def save_settings(self, d):
        d = d or {}
        if self._rec.state()["recording"]:
            return {"ok": False, "error": "Stop the recording before changing settings."}
        try:
            if (d.get("key") or "").strip():
                set_key(d["key"].strip())
            save_config(model=(d.get("model") or "").strip(), mic=d.get("mic"), sys=d.get("sys"),
                        me=(d.get("me") or "").strip(), folder=(d.get("folder") or "").strip())
            apply_settings()
            ensure_dirs()
            migrate_legacy()
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        if "ics" in d and (d["ics"] or "").strip():
            r = self.set_calendar(d["ics"])
            if not r["ok"]:
                return r
        return {"ok": True}

    def update_status(self):
        u = self._upd
        return {"current": APP_VERSION, "latest": u.latest, "state": u.state, "error": u.error}

    def check_update(self):
        self._upd.check()
        return self.update_status()

    def install_update(self):
        s = self._rec.state()
        if s["recording"] or s["transcribing"]:
            return {"ok": False, "error": "Finish the recording and notes first."}
        if self._upd.state != "available" and self._upd.state != "failed":
            return {"ok": False, "error": "No update available."}
        threading.Thread(target=self._upd.install, args=(self._quit,), daemon=True).start()
        return {"ok": True}

    def models(self):
        """Gemini models this key can use for notes (for the Settings list)."""
        key = get_key()
        if not key:
            return []
        try:
            from google import genai
            client = genai.Client(api_key=key)
            out = set()
            for m in client.models.list():
                name = (m.name or "").removeprefix("models/")
                acts = getattr(m, "supported_actions", None) or []
                if not name.startswith("gemini") or (acts and "generateContent" not in acts):
                    continue
                if any(x in name for x in ("embedding", "image", "tts", "live", "native-audio", "robotics")):
                    continue
                out.add(name)
            return sorted(out, reverse=True)
        except Exception:
            return []

    def open_key_page(self):
        subprocess.run(["open", "https://aistudio.google.com/apikey"])

    def test_key(self, key=""):
        from google import genai
        key = (key or "").strip() or get_key()
        if not key:
            return {"ok": False, "error": "No key entered."}
        try:
            client = genai.Client(api_key=key)  # keep a reference: a discarded client closes its connection
            client.models.get(model=MODEL)
            return {"ok": True, "msg": f"Key works with {MODEL}."}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def calendar(self):
        now = datetime.now().isoformat(timespec="minutes")
        today = now[:10]
        with self._cal.lock:
            evs = list(self._cal.events)
        # which meeting was recorded from which calendar event
        by_uid = {}
        for p in NOTES.glob("*.json"):
            meta = load_meta(p.stem) or {}
            uid = (meta.get("event") or {}).get("uid")
            if uid:
                by_uid[uid] = {"id": meta["id"], "status": meta.get("status")}
        out, future = [], 0
        for e in evs:
            state = "past" if e["end"] <= now else ("live" if e["start"] <= now else "upcoming")
            if state == "past" and e["start"][:10] != today:
                continue
            if state == "upcoming":
                future += 1
                if future > 8:
                    continue
            out.append({**e, "state": state, "meeting": by_uid.get(e["uid"])})
        return {"connected": bool(self._cal.url), "error": self._cal.error, "events": out}

    def set_calendar(self, url):
        url = (url or "").strip()
        if url and not re.match(r"^https://calendar\.google\.com/calendar/ical/[^/\s]+/private-[A-Za-z0-9]+/basic\.ics$", url):
            if "/public/" in url:
                return {"ok": False, "error": "That's the Public address. Copy the Secret address in iCal format instead."}
            return {"ok": False, "error": "Paste the 'Secret address in iCal format' link (…/private-…/basic.ics)."}
        save_config(ics_url=url or None)
        self._cal.refresh()
        self._rec.on_change()
        return {"ok": not self._cal.error, "error": self._cal.error}


# ---------- UI ----------

MAIN_HTML = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; img-src data:; media-src http://127.0.0.1:*; font-src 'none'; connect-src 'none'; form-action 'none'; base-uri 'none'"><style>
:root{--bg:#05060a;--glass:rgba(255,255,255,.035);--glass2:rgba(255,255,255,.06);--edge:rgba(255,255,255,.08);--edge2:rgba(140,150,255,.22);
--text:#eceef5;--dim:#a7abbd;--muted:#6c7086;--blue:#5b6cff;--violet:#8a5cff;--rec:#ff4d5e;--warn:#f5b043;--ok:#5ee0a0}
*{box-sizing:border-box}
html,body{margin:0;height:100%;font:13.5px/1.55 -apple-system,BlinkMacSystemFont,"SF Pro Text","Inter",sans-serif;color:var(--text);-webkit-font-smoothing:antialiased;
background:radial-gradient(1200px 600px at 95% -10%,rgba(72,60,255,.35),transparent 60%),radial-gradient(900px 500px at -10% 110%,rgba(40,90,255,.18),transparent 60%),var(--bg);overflow:hidden}
::selection{background:rgba(91,108,255,.45)}
.app{display:grid;grid-template-columns:268px 1fr;gap:10px;height:100vh;padding:10px}
.panel{background:var(--glass);border:1px solid var(--edge);border-radius:18px;backdrop-filter:blur(30px);-webkit-backdrop-filter:blur(30px);min-height:0}
aside{display:flex;flex-direction:column;-webkit-user-select:none;cursor:default}
.brand{display:flex;align-items:center;gap:9px;padding:16px 16px 10px;font-weight:600;letter-spacing:.01em}
.logo{width:22px;height:22px;border-radius:50%;background:conic-gradient(from 200deg,#7cf,#6b5cff,#e07cff,#7cf);box-shadow:0 0 14px rgba(110,100,255,.6)}
.newbtn{flex-shrink:0;height:38px;min-width:38px;display:flex;align-items:center;justify-content:center;gap:6px;padding:0 10px;border-radius:12px;background:var(--glass2);border:1px solid var(--edge);color:var(--text);font-size:20px;font-weight:300;line-height:1}
.newbtn:not(.livebtn){padding:0}.livebtn{font-size:12.5px;font-weight:600;font-variant-numeric:tabular-nums}
.newbtn:hover{border-color:var(--edge2)}
.livebtn{color:var(--rec);border-color:rgba(255,77,94,.35);background:rgba(255,77,94,.08)}
input{width:100%;padding:9px 12px;border:1px solid var(--edge);border-radius:12px;background:rgba(255,255,255,.04);color:var(--text);font:inherit;outline:none;transition:border-color .15s,box-shadow .15s}
input::placeholder{color:var(--muted)}input:focus{border-color:var(--edge2);box-shadow:0 0 0 4px rgba(91,108,255,.12)}
.search{padding:0 12px 6px;display:flex;gap:8px;align-items:center}.search input{flex:1;min-width:0}
.list{overflow:auto;flex:1;padding:4px 8px 14px}
.grp{padding:12px 10px 4px;font-size:11px;color:var(--muted);font-weight:500}
.fold{display:flex;align-items:center;gap:8px;padding:7px 10px;margin-top:4px;border-radius:10px;color:var(--text);font-weight:600;font-size:13px;-webkit-user-select:none}
.fold:hover{background:rgba(255,255,255,.04)}.fold.drop{background:rgba(91,108,255,.18);box-shadow:inset 0 0 0 1px var(--edge2)}
.fold .ch{color:var(--muted);font-size:9px;width:10px;transition:transform .15s}.fold.shut .ch{transform:rotate(-90deg)}
.fold .fi{width:13px;height:13px;border-radius:4px;flex-shrink:0}.fold .fn{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fold .n{color:var(--muted);font-weight:500;font-size:11.5px}.fold .fa{display:none;gap:2px}.fold:hover .fa{display:flex}.fold:hover .n{display:none}
.fa span{padding:0 5px;border-radius:6px;color:var(--muted);font-weight:500;font-size:12px}.fa span:hover{color:var(--text);background:rgba(255,255,255,.08)}
.fa .sure{color:#ff8a96}
.fitems{padding-left:14px}.fitems.shut{display:none}
.fold input{padding:3px 8px;font-size:12.5px;border-radius:8px}
.newf{color:var(--muted);padding:8px 10px;font-size:12.5px}.newf:hover{color:var(--text)}
.item.dragging{opacity:.4}
.fmenu{position:absolute;right:0;top:42px;z-index:20;background:rgba(16,17,28,.98);border:1px solid var(--edge2);border-radius:14px;padding:6px;min-width:220px;box-shadow:0 20px 50px rgba(0,0,0,.5)}
.fmenu div{padding:8px 10px;border-radius:9px;display:flex;gap:9px;align-items:center;font-size:13px;color:var(--dim)}.fmenu div:hover{background:rgba(255,255,255,.06);color:var(--text)}
.fmenu .cur{color:var(--text)}.fmenu .cur:after{content:"✓";margin-left:auto;color:#8f9bff}.fmenu .sep{height:1px;padding:0;margin:4px;background:var(--edge)}
.item{padding:7px 10px;border-radius:10px;display:flex;align-items:center;gap:8px;color:var(--dim)}
.item:hover{background:rgba(255,255,255,.04);color:var(--text)}.item.sel{background:var(--glass2);color:var(--text);box-shadow:inset 0 0 0 1px var(--edge)}
.item .t{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sd{width:6px;height:6px;border-radius:50%;flex-shrink:0}
.s-recording,.s-failed{background:var(--rec)}.s-transcribing,.s-stopped{background:var(--warn)}
.s-transcribing,.s-recording{animation:pulse 1.4s ease-in-out infinite}@keyframes pulse{50%{opacity:.3}}
.player{position:sticky;top:14px;z-index:5;display:flex;align-items:center;gap:12px;padding:10px 14px 10px 10px;margin:0 0 26px;border-radius:999px;
background:#10111c;border:1px solid var(--edge2);box-shadow:0 10px 30px rgba(0,0,0,.45)}
.player::before{content:"";position:absolute;z-index:-1;left:-2000px;right:-2000px;top:-48px;bottom:-28px;pointer-events:none;
background:rgba(10,11,19,.78);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);
-webkit-mask-image:linear-gradient(180deg,#000 0%,#000 70%,transparent 100%);mask-image:linear-gradient(180deg,#000 0%,#000 70%,transparent 100%)}
.pp{width:36px;height:36px;padding:0;border:0;border-radius:50%;display:flex;align-items:center;justify-content:center;background:linear-gradient(135deg,var(--blue),var(--violet));color:#fff;font-size:13px;flex-shrink:0}
.bar{flex:1;height:6px;border-radius:9px;background:rgba(255,255,255,.08);position:relative;cursor:pointer}.bar:hover{height:8px}
.fill{position:absolute;inset:0 auto 0 0;width:0;border-radius:9px;background:linear-gradient(90deg,var(--blue),var(--violet))}
.pt{font-size:12px;color:var(--dim);font-variant-numeric:tabular-nums;min-width:86px;text-align:right}
.sp{padding:4px 9px;font-size:12px;border-radius:999px}
.del{color:#ff8a96}.del:hover{border-color:rgba(255,77,94,.45);background:rgba(255,77,94,.1)}
.delask{margin-top:14px;border-color:rgba(255,77,94,.35);background:rgba(255,77,94,.06)}.delask b{display:block;color:var(--text)}.delask span{font-size:12.5px}.delask .row{display:flex;gap:8px;margin-top:12px}
.danger{background:rgba(255,77,94,.85);border-color:transparent;color:#fff;font-weight:600}.danger:hover{background:var(--rec)}
.ts{color:#8f9bff;cursor:pointer;font-variant-numeric:tabular-nums;border-radius:5px;padding:0 2px}.ts:hover{background:rgba(91,108,255,.18);color:#fff}
.working{display:flex;gap:16px;align-items:center}.working b{display:block;color:var(--text);font-weight:600}.working span{font-size:12.5px}
.wave{display:flex;gap:4px;align-items:center;height:30px}.wave i{display:block;width:4px;height:8px;border-radius:4px;background:linear-gradient(180deg,var(--blue),var(--violet));animation:wv 1s ease-in-out infinite}
.wave.red i{background:var(--rec)}
.wave i:nth-child(2){animation-delay:.12s}.wave i:nth-child(3){animation-delay:.24s}.wave i:nth-child(4){animation-delay:.36s}.wave i:nth-child(5){animation-delay:.48s}
@keyframes wv{0%,100%{height:8px;opacity:.6}50%{height:28px;opacity:1}}
.skel i{display:block;height:12px;margin:14px 0;border-radius:6px;background:linear-gradient(90deg,rgba(255,255,255,.04),rgba(255,255,255,.10),rgba(255,255,255,.04));background-size:300% 100%;animation:sh 1.6s linear infinite}
.skel i:nth-child(2){width:86%}.skel i:nth-child(3){width:72%}.skel i:nth-child(4){width:90%}.skel i:nth-child(5){width:60%}
@keyframes sh{0%{background-position:100% 0}100%{background-position:-100% 0}}
.item .d{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
button{font:inherit;cursor:default;border:1px solid var(--edge);background:var(--glass2);color:var(--text);padding:7px 14px;border-radius:999px;transition:border-color .15s,background .15s}
button:hover{border-color:var(--edge2);background:rgba(255,255,255,.09)}button:disabled{opacity:.45}
.go{background:linear-gradient(135deg,var(--blue),var(--violet));border:0;font-weight:600;box-shadow:0 6px 24px rgba(91,108,255,.35)}
.go:hover{filter:brightness(1.1);background:linear-gradient(135deg,var(--blue),var(--violet))}
.stopb{background:rgba(255,77,94,.14);border-color:rgba(255,77,94,.4);color:#ff8a96;font-weight:600;padding:10px 22px}
main{position:relative;overflow:auto;border-color:var(--edge2);box-shadow:0 0 80px rgba(70,80,255,.10),inset 0 1px 0 rgba(255,255,255,.04)}
.home{min-height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:40px 24px;text-align:center}
.orb{width:104px;height:104px;border-radius:50%;position:relative;margin-bottom:26px;
background:radial-gradient(circle at 32% 28%,rgba(255,255,255,.95),rgba(255,255,255,0) 22%),conic-gradient(from 0deg,#5ad1ff,#5b6cff,#b56cff,#ff8ad8,#ffd39a,#5ad1ff);
box-shadow:0 0 0 1px rgba(255,255,255,.25) inset,0 10px 60px rgba(91,108,255,.55),0 0 120px rgba(138,92,255,.35);animation:spin 14s linear infinite}
.orb:after{content:"";position:absolute;inset:7px;border-radius:50%;background:radial-gradient(circle at 60% 70%,rgba(20,24,60,.55),rgba(20,24,60,.05) 70%);backdrop-filter:blur(6px)}
.orb.rec{background:radial-gradient(circle at 32% 28%,rgba(255,255,255,.9),rgba(255,255,255,0) 22%),conic-gradient(from 0deg,#ff4d5e,#ff8a5c,#ff4da6,#b56cff,#ff4d5e);
box-shadow:0 0 0 1px rgba(255,255,255,.25) inset,0 10px 60px rgba(255,77,94,.5),0 0 120px rgba(255,77,94,.3);animation:spin 6s linear infinite,breathe 2.4s ease-in-out infinite}
@keyframes spin{to{transform:rotate(360deg)}}@keyframes breathe{50%{transform:scale(1.06) rotate(180deg)}}
.hello{font-size:28px;font-weight:300;letter-spacing:-.02em;line-height:1.25}.hello b{font-weight:600}
.hello2{font-size:28px;font-weight:300;letter-spacing:-.02em;color:var(--dim);margin-bottom:28px}
.timer{font-size:56px;font-weight:200;letter-spacing:-.03em;font-variant-numeric:tabular-nums;line-height:1;margin:4px 0 10px}
.compose{display:flex;gap:8px;width:min(520px,100%);padding:6px;border:1px solid var(--edge);border-radius:999px;background:rgba(255,255,255,.04)}
.compose input{border:0;background:transparent;box-shadow:none;padding-left:16px}
.chips{display:flex;flex-wrap:wrap;gap:8px;justify-content:center;margin-top:22px;max-width:640px}
.agenda{width:min(560px,100%);margin-top:26px;text-align:left}
.agd{font-size:11px;color:var(--muted);font-weight:600;letter-spacing:.06em;text-transform:uppercase;margin:16px 4px 6px}
.ev{display:flex;align-items:center;gap:12px;padding:9px 12px;border-radius:12px;border:1px solid transparent}
.ev:hover{background:rgba(255,255,255,.035);border-color:var(--edge)}
.ev .tm{width:92px;flex-shrink:0;font-variant-numeric:tabular-nums;color:var(--dim);font-size:12.5px}
.ev .tt{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--text)}
.ev .st{font-size:12px;color:var(--muted);white-space:nowrap}
.ev.past .tt,.ev.past .tm{color:var(--muted)}.ev.past .tt{text-decoration:none}
.ev.live{border-color:rgba(255,77,94,.35);background:rgba(255,77,94,.07)}
.ev.live .tm{color:#ff8a96;font-weight:600;width:auto;white-space:nowrap}.ev .lv{width:7px;height:7px;border-radius:50%;background:var(--rec);box-shadow:0 0 8px var(--rec);animation:pulse 1.4s infinite;flex-shrink:0}
.ev button{padding:5px 12px;font-size:12px}.ev .ok{color:var(--ok);font-size:12px;margin:0;cursor:pointer}.ev .ok:hover{text-decoration:underline}
.chip{display:inline-flex;align-items:center;gap:7px;padding:7px 13px;font-size:12.5px;color:var(--dim)}
.chip:hover{color:var(--text)}.chip .ic{width:7px;height:7px;border-radius:50%;background:var(--blue);box-shadow:0 0 8px var(--blue)}
.chip.now .ic{background:var(--rec);box-shadow:0 0 8px var(--rec)}.chip.done{opacity:.45}
.chip b{font-weight:600;color:var(--text);font-variant-numeric:tabular-nums}
.cal{margin-top:18px;width:min(520px,100%);text-align:left;font-size:12.5px;color:var(--dim);background:rgba(255,255,255,.03);border:1px solid var(--edge);border-radius:14px;padding:14px}
.cal ol{margin:6px 0 10px;padding-left:18px}.cal .row{display:flex;gap:8px;margin-top:8px}
.updbar{position:fixed;top:18px;left:50%;transform:translateX(-50%);z-index:50;display:flex;align-items:center;gap:14px;padding:10px 10px 10px 18px;border-radius:999px;
background:rgba(14,15,26,.96);border:1px solid var(--edge2);box-shadow:0 14px 40px rgba(0,0,0,.5),0 0 40px rgba(91,108,255,.35);font-size:13.5px;animation:drop .35s ease-out}
.updbar b{color:#fff}.updbar span{color:var(--dim)}.updbar b,.updbar span,.updbar button{white-space:nowrap;flex:none}.updbar{width:max-content;max-width:calc(100vw - 40px)}.updbar button{padding:7px 14px}
@keyframes drop{from{transform:translate(-50%,-30px);opacity:0}}
.updb{margin:0 10px;padding:10px 12px;border-radius:12px;display:flex;gap:8px;align-items:center;font-weight:600;color:#fff;background:linear-gradient(135deg,var(--blue),var(--violet));box-shadow:0 6px 20px rgba(91,108,255,.3)}
.updb.busy{background:var(--glass2);color:var(--dim);box-shadow:none;font-weight:500}.upderr{margin:4px 14px 0;font-size:11.5px;color:#ff8a96}
.gear{margin:6px 10px 12px;padding:9px 12px;border-radius:12px;color:var(--dim);display:flex;gap:8px;align-items:center}
.gear:hover,.gear.on{background:rgba(255,255,255,.05);color:var(--text)}
.set{max-width:620px;margin:0 auto;padding:48px 44px 96px}.set h1{font-size:30px;font-weight:300;letter-spacing:-.025em;margin:0 0 28px}
.field{margin-bottom:20px}.field label{display:block;font-size:12px;color:var(--dim);margin-bottom:7px;font-weight:500}
.field .row{display:flex;gap:8px}.field .help{font-size:12px;color:var(--muted);margin-top:6px}.field .help a{color:var(--dim)}
select{width:100%;padding:9px 12px;border:1px solid var(--edge);border-radius:12px;background:rgba(255,255,255,.04);color:var(--text);font:inherit;outline:none;-webkit-appearance:none}
.ok{color:var(--ok);font-size:12px;margin-top:8px}
.conn{display:flex;align-items:center;gap:12px;padding:12px 12px 12px 16px;border:1px solid rgba(94,224,160,.28);background:rgba(94,224,160,.07);border-radius:14px}
.conn.bad{border-color:rgba(255,77,94,.35);background:rgba(255,77,94,.07)}
.conn .cd{width:9px;height:9px;border-radius:50%;background:var(--ok);box-shadow:0 0 10px var(--ok);flex-shrink:0}
.conn.bad .cd{background:var(--rec);box-shadow:0 0 10px var(--rec)}
.conn .ct{flex:1;min-width:0}.conn .ct b{display:block;font-weight:600;color:var(--text)}.conn .ct span{font-size:12px;color:var(--dim)}
.conn button{padding:6px 12px;font-size:12.5px}.replace{margin-top:8px}
.keywarn{margin-top:18px}
.err{color:#ff8a96;font-size:12px;margin-top:10px}.hint{color:var(--muted);font-size:12px;margin-top:10px}
.doc{max-width:720px;margin:0 auto;padding:48px 44px 96px}
.head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px}
.head h1{font-size:30px;font-weight:300;letter-spacing:-.025em;margin:0;outline:none;line-height:1.2;border-radius:8px}
.head h1:focus{box-shadow:0 0 0 2px var(--edge2)}
.sub{color:var(--muted);font-size:12.5px;margin:8px 0 34px;font-variant-numeric:tabular-nums}
.actions{display:flex;gap:6px;flex-shrink:0;margin-top:4px}
.note{background:rgba(255,255,255,.04);border:1px solid var(--edge);border-radius:14px;padding:14px 16px;margin-bottom:28px;color:var(--dim)}
.note button{margin-top:10px}
.body{color:#cfd2de}.body h1{display:none}
.body h2{font-size:11px;font-weight:600;color:var(--muted);letter-spacing:.08em;text-transform:uppercase;margin:34px 0 10px}
.body ul{padding-left:0;margin:0;list-style:none}.body li{margin:7px 0;padding-left:18px;position:relative}
.body li:before{content:"";position:absolute;left:3px;top:.7em;width:5px;height:5px;border-radius:50%;background:linear-gradient(135deg,var(--blue),var(--violet))}
.body p{margin:6px 0}.body strong{color:var(--text)}
.body li.task{padding-left:28px}
.body li.task:before{left:0;top:3px;width:16px;height:16px;border-radius:6px;background:transparent;box-shadow:inset 0 0 0 1.5px rgba(140,150,255,.45)}
.body li.done:before{background:linear-gradient(135deg,var(--blue),var(--violet));box-shadow:none}
.body h2:last-of-type~p{color:var(--dim);font-size:13px;line-height:1.8}
::-webkit-scrollbar{width:10px}::-webkit-scrollbar-thumb{background:rgba(255,255,255,.08);border-radius:9px;border:3px solid transparent;background-clip:padding-box}
</style></head><body><div class="app">
<aside class="panel">
  <div class="brand"><span class="logo"></span>Meet</div>
  <div class="search"><input id="q" placeholder="Search transcripts"><div id="newb"></div></div>
  <div class="list" id="list"></div>
  <div id="upd"></div>
  <div class="gear" onclick="openSettings()"><span>⚙︎</span> Settings</div>
</aside>
<main class="panel" id="main"></main>
</div><script>
let keyOk=true, sel=null, st={}, cal={connected:false,events:[]}, user={name:""}, lastList="", lastDoc="", homeSig="", showCalForm=false;
const $=id=>document.getElementById(id);
const esc=s=>(s||"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const clock=s=>{s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return(h?h+":"+String(m).padStart(2,"0"):m)+":"+String(x).padStart(2,"0")};
const hm=iso=>iso?iso.slice(11,16):"";
const day=iso=>{const d=new Date(iso.slice(0,10)+"T12:00"),t=new Date();const k=x=>x.toDateString();
  if(k(d)===k(t))return"";const tm=new Date(t);tm.setDate(t.getDate()+1);if(k(d)===k(tm))return"Tomorrow ";return d.toLocaleDateString("en-GB",{weekday:"short"})+" "};
const when=iso=>iso?new Date(iso).toLocaleString("lt-LT",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"}):"";
const api=()=>window.pywebview.api;
const greet=()=>{const h=new Date().getHours();return h<5?"Good night":h<12?"Good morning":h<18?"Good afternoon":"Good evening"};

function renderSide(){
  const sig=st.recording?"rec":"idle";
  const el=$("newb");
  if(el.dataset.sig!==sig){el.dataset.sig=sig;
    el.innerHTML=st.recording?`<div class="newbtn livebtn" title="Recording — open" onclick="goHome()"><span class="sd s-recording"></span><span id="st"></span></div>`
      :`<div class="newbtn" title="Record a meeting" onclick="goHome(true)">+</div>`}
  if(st.recording&&$("st"))$("st").textContent=clock(Date.now()/1000-st.started);
}
function group(iso){const d=new Date(iso),n=new Date();const day=x=>new Date(x.getFullYear(),x.getMonth(),x.getDate());const diff=(day(n)-day(d))/864e5;
  return diff<1?"Today":diff<2?"Yesterday":diff<7?"This week":diff<31?"This month":"Earlier"}
let folders=[];let shut={};try{shut=JSON.parse(localStorage.getItem("meet.shut")||"{}")}catch(e){}
const saveShut=()=>{try{localStorage.setItem("meet.shut",JSON.stringify(shut))}catch(e){}};
const when2=iso=>{const d=new Date(iso),t=new Date();return d.toDateString()===t.toDateString()?hm(iso):iso.slice(5,10)};
function itemHtml(m,showFolder){const f=showFolder&&folders.find(x=>x.id===m.folder);
  return `<div class="item ${m.id===sel?"sel":""}" draggable="true" data-id="${esc(m.id)}" onclick="pick(this.dataset.id)" title="${esc(m.snippet)}">${m.status!=="done"?`<span class="sd s-${m.status}"></span>`:""}<span class="t">${esc(m.name)}</span>${f?`<span class="d" style="color:${esc(f.color)}">${esc(f.name)}</span>`:""}<span class="d">${when2(m.started)}</span></div>`}
async function loadList(force){
  const q=$("q").value.trim();const [items,fs]=await Promise.all([api().list(q),api().folders()]);
  const sig=JSON.stringify([items,fs,sel,shut]);if(sig===lastList&&!force)return;lastList=sig;folders=fs;
  if(document.querySelector(".fold input"))return; // don't wipe a name being typed
  let h="";
  if(q){h=items.map(m=>itemHtml(m,true)).join("")||`<div class="grp">Nothing found</div>`}
  else{const ids=new Set(fs.map(f=>f.id));const groups=[{id:"",name:"Inbox",color:"rgba(255,255,255,.22)"},...[...fs].sort((a,b)=>a.name.localeCompare(b.name))];
    for(const f of groups){const its=items.filter(m=>(f.id?m.folder===f.id:!ids.has(m.folder)));
      if(!f.id&&!its.length&&fs.length)continue;
      const closed=!!shut[f.id||"inbox"];
      h+=`<div class="fold ${closed?"shut":""}" data-fid="${esc(f.id)}" onclick="toggleFold(this)" ondragover="event.preventDefault();this.classList.add('drop')" ondragleave="this.classList.remove('drop')" ondrop="dropOn(event,this)">
        <span class="ch">▼</span><span class="fi" style="background:${esc(f.color)}"></span><span class="fn">${esc(f.name)}</span><span class="n">${its.length}</span>
        ${f.id?`<span class="fa"><span title="Rename" onclick="event.stopPropagation();renameFold(this)">✎</span><span title="Delete folder" onclick="event.stopPropagation();delFold(this)">✕</span></span>`:""}</div>
        <div class="fitems ${closed?"shut":""}">${its.map(m=>itemHtml(m,false)).join("")||`<div class="grp" style="padding-left:12px">Empty — drag meetings here</div>`}</div>`}
    h+=`<div class="newf" onclick="newFold(this)">＋ New folder</div>`;
    if(!items.length&&!fs.length)h=`<div class="grp">No meetings yet</div>`+h}
  $("list").innerHTML=h;
  document.querySelectorAll(".item[draggable]").forEach(el=>{el.ondragstart=e=>{e.dataTransfer.setData("text/plain",el.dataset.id);el.classList.add("dragging")};el.ondragend=()=>el.classList.remove("dragging")});
}
function toggleFold(el){const k=el.dataset.fid||"inbox";shut[k]=!shut[k];saveShut();lastList="";loadList(true)}
async function dropOn(e,el){e.preventDefault();el.classList.remove("drop");const mid=e.dataTransfer.getData("text/plain");if(!mid)return;
  await api().move(mid,el.dataset.fid||null);lastList="";lastDoc="";loadList(true);if(sel===mid)loadDoc()}
function nameInput(el,val,done){el.innerHTML=`<span class="ch"></span><input value="${esc(val)}" placeholder="Folder name">`;const i=el.querySelector("input");el.onclick=null;
  i.onclick=e=>e.stopPropagation();i.focus();i.select();let fin=false;const go=async ok=>{if(fin)return;fin=true;const v=i.value.trim();i.onblur=null;i.remove();if(ok&&v)await done(v);lastList="";loadList(true)};
  i.onkeydown=e=>{if(e.key==="Enter")go(true);if(e.key==="Escape")go(false)};i.onblur=()=>go(true)}
function newFold(el){el.className="fold";nameInput(el,"",async n=>{const r=await api().create_folder(n);if(!r.ok)alertBox(r.error)})}
function renameFold(b){const el=b.closest(".fold");nameInput(el,el.querySelector(".fn").textContent,n=>api().rename_folder(el.dataset.fid,n))}
async function delFold(b){if(!b.classList.contains("sure")){b.classList.add("sure");b.textContent="Delete?";setTimeout(()=>{b.classList.remove("sure");b.textContent="✕"},2500);return}
  await api().delete_folder(b.closest(".fold").dataset.fid);lastList="";lastDoc="";loadList(true);if(sel)loadDoc()}
async function folderMenu(btn){const old=document.querySelector(".fmenu");if(old){old.remove();return}
  const m=await api().get(sel);const fs=await api().folders();const cur=m.folder||"";
  const d=document.createElement("div");d.className="fmenu";
  d.innerHTML=[{id:"",name:"Inbox",color:"rgba(255,255,255,.22)"},...fs].map(f=>`<div class="${f.id===cur?"cur":""}" data-fid="${esc(f.id)}"><span class="fi" style="width:12px;height:12px;border-radius:4px;background:${esc(f.color)}"></span>${esc(f.name)}</div>`).join("")+`<div class="sep"></div><div data-new="1">＋ New folder…</div>`;
  btn.parentElement.style.position="relative";btn.parentElement.appendChild(d);
  d.onclick=async e=>{const it=e.target.closest("div[data-fid],div[data-new]");if(!it)return;e.stopPropagation();
    if(it.dataset.new){it.innerHTML=`<input placeholder="Folder name" style="padding:4px 8px">`;const i=it.querySelector("input");i.focus();i.onclick=x=>x.stopPropagation();
      i.onkeydown=async x=>{if(x.key==="Enter"&&i.value.trim()){const r=await api().create_folder(i.value.trim());if(r.ok){await api().move(sel,r.folder.id)}d.remove();lastList="";lastDoc="";loadList(true);loadDoc()}};return}
    await api().move(sel,it.dataset.fid||null);d.remove();lastList="";lastDoc="";loadList(true);loadDoc()}}
document.addEventListener("click",e=>{const m=document.querySelector(".fmenu");if(m&&!e.target.closest(".fmenu")&&!e.target.closest(".fbtn"))m.remove()});
function pick(id){view="home";document.querySelector(".gear").classList.remove("on");sel=id;lastList="";lastDoc="";homeSig="";loadList();loadDoc()}
function goHome(focus){setTimeout(()=>{if(focus&&$("name"))$("name").focus()},60);sel=null;view="home";document.querySelector(".gear").classList.remove("on");lastList="";homeSig="";loadList();renderHome()}
let view="home",setData=null;
async function openSettings(){view="settings";sel=null;lastList="";loadList();document.querySelector(".gear").classList.add("on");
  setData=await api().settings();const d=setData;
  const opt=(v,list)=>{const l=[...new Set([v,...list])].filter(Boolean);return l.map(x=>`<option ${x===v?"selected":""}>${esc(x)}</option>`).join("")};
  const micOpt=(v,list)=>`<option value="default" ${v==="default"?"selected":""}>Auto (follows your Mac's input)</option>`+[...new Set([v,...list])].filter(x=>x&&x!=="default").map(x=>`<option ${x===v?"selected":""}>${esc(x)}</option>`).join("");
  const u=await api().update_status();
  $("main").innerHTML=`<div class="set"><h1>Settings</h1>
    <div class="field"><label>Version</label><div class="conn ${u.state==="available"?"":""}" style="${u.state==="available"?"":"border-color:var(--edge);background:rgba(255,255,255,.03)"}"><div class="ct"><b>Meet ${esc(u.current)}</b><span>${{available:"Update "+esc(u.latest||"")+" is ready",current:"Up to date",unavailable:"Can't check for updates (repository not public?)",dev:"Running from source",failed:esc(u.error||"Update failed"),downloading:"Downloading update…",restarting:"Restarting…",idle:"Not checked yet"}[u.state]||""}</span></div>
      ${u.state==="available"?`<button class="go" onclick="installUpdate()">Update now</button>`:`<button onclick="checkUpdate()">Check now</button>`}</div></div>
    <div class="field"><label>Gemini API key</label>
      ${d.key_set?`<div class="conn"><span class="cd"></span><div class="ct"><b>Connected</b><span>Saved in Keychain · ends with ${esc(d.key_hint)}</span></div><button onclick="testKey()">Test</button><button onclick="showRow('s_keyrow')">Replace</button></div>`:""}
      <div class="row ${d.key_set?"replace":""}" id="s_keyrow" ${d.key_set?'style="display:none"':""}><input id="s_key" type="password" placeholder="Paste your Gemini API key" autocomplete="off">${d.key_set?"":`<button onclick="testKey()">Test</button>`}</div>
      <div class="help">Get one at <a href="#" onclick="api().open_key_page();return false">aistudio.google.com/apikey</a>. Stored in the macOS Keychain, not in a file.</div><div id="s_keymsg"></div></div>
    <div class="field"><label>Model</label><input id="s_model" value="${esc(d.model)}" list="models"><datalist id="models"></datalist>
      <div class="help" id="s_models">Loading the models your key can use…</div></div>
    <div class="field"><label>Your microphone</label><select id="s_mic">${micOpt(d.mic,d.devices.filter(x=>!/blackhole|aggregate/i.test(x)))}</select></div>
    <div class="field"><label>Call audio</label><select id="s_sys"><option value="system" ${d.sys==="system"?"selected":""}>Auto (system audio, no BlackHole needed)</option>${[...new Set([d.sys,...d.devices])].filter(x=>x&&x!=="system").map(x=>`<option ${x===d.sys?"selected":""}>${esc(x)}</option>`).join("")}</select>
      <div class="help">${d.sys==="system"?`Status: ${esc(d.tap)}. Records everything your Mac plays (call, videos, notifications). Falls back to BlackHole if unavailable.`:"BlackHole mode: call apps must output to your Multi-Output Device."}</div></div>
    <div class="field"><label>Your name in transcripts</label><input id="s_me" value="${esc(d.me)}" placeholder="e.g. Paulius"></div>
    <div class="field"><label>Notes folder</label><input id="s_folder" value="${esc(d.folder)}"></div>
    <div class="field"><label>Google Calendar</label>
      ${d.calendar?(d.cal_error?`<div class="conn bad"><span class="cd"></span><div class="ct"><b>Can't load calendar</b><span>${esc(d.cal_error)}</span></div><button onclick="showRow('s_icsrow')">Replace link</button><button onclick="disconnectCal()">Disconnect</button></div>`
        :`<div class="conn"><span class="cd"></span><div class="ct"><b>Connected</b><span>${d.cal_count?"Next meetings are showing on the home screen":"No meetings in the next 7 days"}</span></div><button onclick="showRow('s_icsrow')">Replace link</button><button onclick="disconnectCal()">Disconnect</button></div>`):""}
      <div class="row ${d.calendar?"replace":""}" id="s_icsrow" ${d.calendar?'style="display:none"':""}><input id="s_ics" type="password" placeholder="Secret address in iCal format (…/private-…/basic.ics)"></div>
      <div class="help">Google Calendar → Settings → your calendar → Integrate calendar → <b>Secret address in iCal format</b>.</div></div>
    <button class="go" style="padding:10px 22px" onclick="saveSettings(this)">Save</button><div id="s_msg"></div></div>`;
  loadModels();
}
let updState="";
async function renderUpd(){const u=await api().update_status();const sig=JSON.stringify(u);if(sig===updState)return;updState=sig;const el=$("upd");
  const bar=$("updbar");if(bar&&u.state!=="available")bar.remove();
  let later="";try{later=localStorage.getItem("meet.later")||""}catch(e){}
  if(u.state==="available"&&later!==u.latest&&!$("updbar")){document.body.insertAdjacentHTML("beforeend",`<div class="updbar" id="updbar"><b>New version ${esc(u.latest)}</b><span>is ready · ~20 s, Meet restarts</span><button class="go" onclick="installUpdate()">Update now</button><button onclick="try{localStorage.setItem('meet.later','${esc(u.latest)}')}catch(e){};this.parentElement.remove()">Later</button></div>`)}
  if(u.state==="available")el.innerHTML=`<div class="updb" onclick="installUpdate()">↑ Update to ${esc(u.latest)}</div>`;
  else if(u.state==="downloading"||u.state==="restarting")el.innerHTML=`<div class="updb busy">Updating… Meet will restart</div>`;
  else if(u.state==="failed")el.innerHTML=`<div class="updb" onclick="installUpdate()">↑ Retry update</div><div class="upderr">${esc(u.error)}</div>`;
  else el.innerHTML=""}
async function installUpdate(){const b=$("updbar");if(b)b.remove();const r=await api().install_update();if(!r.ok){alertBox(r.error);return}updState="";renderUpd()}
async function checkUpdate(){const b=event&&event.target;if(b){b.disabled=true;b.textContent="Checking…"}
  await api().check_update();updState="";await renderUpd();if(view==="settings"){await openSettings();const t=new Date().toLocaleTimeString("lt-LT",{hour:"2-digit",minute:"2-digit"});
  const sp=document.querySelector(".set .conn .ct span");if(sp)sp.textContent+=` · checked ${t}`}}
function alertBox(msg){const el=$("upd");el.insertAdjacentHTML("beforeend",`<div class="upderr">${esc(msg)}</div>`)}
async function loadModels(){const list=await api().models();const dl=$("models"),h=$("s_models");if(!dl)return;
  dl.innerHTML=list.map(x=>`<option value="${esc(x)}">`).join("");
  h.textContent=list.length?`Available: ${list.slice(0,6).join(", ")}${list.length>6?"…":""}. Pro models: more accurate, slower, cost more.`:"Couldn't load the model list (check the API key).";
  if(list.length&&!list.includes($("s_model").value))h.innerHTML=`<span style="color:#ff8a96">“${esc($("s_model").value)}” isn't available for your key.</span> `+esc(h.textContent)}
async function renameLive(el){const n=el.textContent.trim();if(n&&st.id&&n!==st.name){await api().rename(st.id,n);lastList="";loadList(true)}}
let copyPick=null;try{copyPick=JSON.parse(localStorage.getItem("meet.copy")||"null")}catch(e){}
async function copyMenu(btn){const old=document.querySelector(".cmenu");if(old){old.remove();return}
  const m=await api().get(sel);const secs=m.sections||[];const on=k=>copyPick?copyPick.includes(k):k!=="transcript";
  const d=document.createElement("div");d.className="fmenu cmenu";
  d.innerHTML=secs.map(x=>`<label style="display:flex;gap:10px;align-items:center;padding:8px 10px;border-radius:9px;font-size:13px;color:var(--text);cursor:pointer"><input type="checkbox" value="${esc(x.key)}" ${on(x.key)?"checked":""} style="width:auto;accent-color:#5b6cff">${esc(x.label)}</label>`).join("")
    +`<div class="sep"></div><div style="gap:8px;padding:6px"><button class="go" style="flex:1" id="cpsel">Copy selected</button><button id="cpall">Everything</button></div>`;
  btn.parentElement.style.position="relative";btn.parentElement.appendChild(d);
  d.onclick=e=>e.stopPropagation();
  const done=t=>{btn.textContent=t;setTimeout(()=>btn.textContent="Copy ▾",1500);d.remove()};
  d.querySelector("#cpsel").onclick=async()=>{const keys=[...d.querySelectorAll("input:checked")].map(i=>i.value);if(!keys.length)return;
    copyPick=keys;try{localStorage.setItem("meet.copy",JSON.stringify(keys))}catch(e){};await api().copy(sel,keys);done("Copied ✓")};
  d.querySelector("#cpall").onclick=async()=>{await api().copy(sel,"all");done("Copied ✓")}}
document.addEventListener("click",e=>{const m=document.querySelector(".cmenu");if(m&&!e.target.closest(".cmenu")&&!e.target.closest(".cbtn"))m.remove()});
function showRow(id){const r=$(id);r.style.display="flex";r.querySelector("input").focus()}
async function disconnectCal(){await api().set_calendar("");cal=await api().calendar();homeSig="";openSettings()}
async function testKey(){const m=$("s_keymsg");m.className="hint";m.textContent="Testing…";const r=await api().test_key($("s_key").value);m.className=r.ok?"ok":"err";m.textContent=r.ok?r.msg:r.error}
async function saveSettings(b){b.disabled=true;const r=await api().save_settings({key:$("s_key").value,model:$("s_model").value,mic:$("s_mic").value,sys:$("s_sys").value,me:$("s_me").value,folder:$("s_folder").value,ics:$("s_ics").value});
  b.disabled=false;const m=$("s_msg");m.className=r.ok?"ok":"err";m.textContent=r.ok?"Saved.":r.error;
  if(r.ok){keyOk=(await api().settings()).key_set;homeSig="";user=await api().user();cal=await api().calendar();keyOk=(await api().settings()).key_set;lastList="";$("s_key").value="";$("s_ics").value="";openSettings();setTimeout(()=>{const x=$("s_msg");if(x){x.className="ok";x.textContent="Saved."}},50)}}

function renderHome(){
  if(sel||view==="settings")return;
  const evs=cal.events||[];
  const sig=JSON.stringify([st.recording,st.id,cal,showCalForm,user,keyOk]);
  if(sig===homeSig||document.activeElement===$("recname")){if(st.recording&&$("t"))$("t").textContent=clock(Date.now()/1000-st.started);return}
  homeSig=sig;
  if(st.recording){
    $("main").innerHTML=`<div class="home"><div class="orb rec"></div><div class="hello2" style="margin:0">Recording</div>
      <div class="timer" id="t">${clock(Date.now()/1000-st.started)}</div><div class="hello" style="font-size:20px;margin-bottom:28px"><b id="recname" contenteditable="true" spellcheck="false" title="Click to rename" style="outline:none;border-radius:6px;padding:0 4px" onkeydown="if(event.key==='Enter'){event.preventDefault();this.blur()}" onblur="renameLive(this)">${esc(st.name)}</b> <span style="font-size:13px;color:var(--muted)">✎</span></div>
      <button class="stopb" onclick="stopRec()">Stop &amp; make notes</button><div class="hint">You can close this window — the pill on screen keeps showing the recording.</div></div>`;
    return}
  const dayLabel=iso=>{const d=day(iso).trim();return d?(d==="Tomorrow"?"Tomorrow":new Date(iso.slice(0,10)+"T12:00").toLocaleDateString("en-GB",{weekday:"long",day:"numeric",month:"short"})):"Today"};
  let agenda="",lastDay="";
  for(const e of evs){const dl=dayLabel(e.start);if(dl!==lastDay){agenda+=`<div class="agd">${dl}</div>`;lastDay=dl}
    const mt=e.meeting;const time=`${hm(e.start)}–${hm(e.end)}`;
    let right="";
    if(mt&&(mt.status==="recording"))right=`<span class="st" style="color:#ff8a96">● Recording</span>`;
    else if(mt)right=`<span class="ok" data-id="${esc(mt.id)}" onclick="pick(this.dataset.id)">${mt.status==="done"?"✓ Notes":mt.status==="transcribing"?"Making notes…":"Open"}</span>`;
    else if(e.state==="past")right=`<span class="st">Not recorded</span>`;
    else right=`<button class="${e.state==="live"?"go":""}" data-uid="${esc(e.uid)}" onclick="recEvent(this.dataset.uid)">${e.state==="live"?"Record now":"Record"}</button>`;
    agenda+=`<div class="ev ${e.state}">${e.state==="live"?`<span class="lv"></span>`:""}<span class="tm">${e.state==="live"?"Now · ":""}${time}</span><span class="tt">${esc(e.title)}</span>${right}</div>`}
  const calPart=cal.connected?(cal.error?`<div class="err">${esc(cal.error)} <a href="#" style="color:inherit" onclick="showCalForm=true;homeSig='';renderHome()">Fix link</a></div>`:(evs.length?`<div class="agenda">${agenda}</div>`:`<div class="hint">No meetings in your calendar for the next 7 days.</div>`))
    :`<div class="chips"><button class="chip" onclick="showCalForm=true;homeSig='';renderHome()"><span class="ic"></span>Connect Google Calendar</button></div>`;
  const form=showCalForm?`<div class="cal">Google Calendar → <b>Settings</b> → pick your calendar → <b>Integrate calendar</b> → copy <b>Secret address in iCal format</b>.
      <div class="row"><input id="ics" placeholder="https://calendar.google.com/calendar/ical/…/basic.ics"><button class="go" onclick="saveCal()">Connect</button></div>
      <div class="err" id="calerr"></div><div class="hint">Stays on this Mac only. ${cal.connected?`<a href="#" style="color:inherit" onclick="saveCal(true)">Disconnect</a>`:""}</div></div>`:"";
  $("main").innerHTML=`<div class="home"><div class="orb"></div>
    <div class="hello">${greet()}${user.name?`, <b>${esc(user.name)}</b>`:""}</div><div class="hello2">What are we recording?</div>
    <div class="compose"><input id="name" placeholder="Meeting name" onkeydown="if(event.key==='Enter')startRec()"><button class="go" id="go" onclick="startRec()">Record</button></div>
    <div class="err" id="err"></div>${keyOk?"":`<div class="chips keywarn"><button class="chip now" onclick="openSettings()"><span class="ic"></span>Add your Gemini API key to make notes</button></div>`}${calPart}${form}</div>`;
}
async function startRec(){const b=$("go");b.disabled=true;b.textContent="Starting…";const r=await api().start($("name").value);
  if(!r.ok){b.disabled=false;b.textContent="Record";$("err").textContent=r.error;return}homeSig="";await tick()}
async function recEvent(uid){const r=await api().start_event(uid);if(!r.ok){$("err").textContent=r.error;return}goHome();await tick()}
async function stopRec(){const b=document.querySelector(".stopb");if(b){if(b.disabled)return;b.disabled=true;b.textContent="Saving…"}
  const id=st.id;await api().stop();await tick();if(id)pick(id)}
async function saveCal(off){const r=await api().set_calendar(off?"":$("ics").value);if(!r.ok&&!off){$("calerr").textContent=r.error;return}
  showCalForm=false;cal=await api().calendar();homeSig="";renderHome()}

async function loadDoc(){
  if(!sel||document.activeElement===$("h"))return;
  const m=await api().get(sel);if(!m)return;const sig=JSON.stringify(m);if(sig===lastDoc)return;lastDoc=sig;
  let note="";
  const wave=c=>`<div class="wave ${c}"><i></i><i></i><i></i><i></i><i></i></div>`;
  if(m.status==="recording")note=`<div class="note working">${wave("red")}<div><b>Recording…</b><span>Notes appear here after you stop.</span></div></div>`;
  else if(m.status==="transcribing")note=`<div class="note working">${wave("")}<div><b>Making notes…</b><span>Gemini is listening to the recording · about a minute per 10 minutes of audio</span></div></div><div class="skel"><i></i><i></i><i></i><i></i><i></i></div>`;
  if(m.warning&&m.status==="done")note=`<div class="note" style="border-color:rgba(245,176,67,.35);color:#f5c97a">${esc(m.warning)}</div>`;
  else if(m.status==="failed"||m.status==="stopped")note=`<div class="note"><div class="err" style="margin:0">${esc(m.error||"Not transcribed yet.")}</div>${m.has_audio?`<button class="go" onclick="retry()">Transcribe</button>${/no audio|silent/i.test(m.error||"")?`<button style="margin-left:8px" onclick="retry(true)">Make notes anyway</button>`:""}`:""}</div>`;
  const keep=$("pl")&&$("pl").dataset.mid===sel&&m.audio_url?$("pl"):null;
  $("main").innerHTML=`<div class="doc"><div id="plslot"></div><div class="head"><h1 id="h" contenteditable="true" spellcheck="false" title="Click to rename" onkeydown="if(event.key==='Enter'){event.preventDefault();this.blur()}" onblur="rename(this)">${esc(m.name)}</h1>
    <div class="actions">${m.html?`<button class="go" onclick="copyNotes(this,'summary')">Copy summary &amp; tasks</button><button class="cbtn" onclick="copyMenu(this)">Copy ▾</button>`:""}<button class="fbtn" onclick="folderMenu(this)">📁 ${esc((folders.find(f=>f.id===m.folder)||{name:"Inbox"}).name)} ▾</button>${m.has_audio&&m.html?`<button onclick="retranscribe(this)">Re-transcribe</button>`:""}<button onclick="api().reveal(sel)">Finder</button><button class="del" onclick="askDelete(${m.has_audio},${!!m.html})">Delete</button></div></div><div id="delbox"></div>
    <div class="sub">${when(m.started)}${m.duration?" · "+clock(m.duration):""}${m.model?" · "+esc(m.model):""}</div>${note}<div class="body">${m.html||""}</div></div>`;
  if(keep)$("plslot").replaceWith(keep);
  else if(m.audio_url&&m.status!=="recording")$("plslot").replaceWith(makePlayer(m.audio_url,sel));
}
function makePlayer(url,mid){
  const d=document.createElement("div");d.className="player";d.id="pl";d.dataset.mid=mid;
  d.innerHTML=`<button class="pp" id="pp" title="Play / pause (space)">▶</button><div class="bar" id="bar"><div class="fill" id="fill"></div></div><span class="pt" id="pt">0:00</span><button class="sp" id="sp" title="Speed">1×</button>`;
  const a=document.createElement("audio");a.id="au";a.preload="metadata";a.src=url;d.appendChild(a);
  const fmt=t=>clock(isFinite(t)?t:0);
  const upd=()=>{d.querySelector("#fill").style.width=(a.duration?100*a.currentTime/a.duration:0)+"%";d.querySelector("#pt").textContent=fmt(a.currentTime)+" / "+fmt(a.duration)};
  a.addEventListener("timeupdate",upd);a.addEventListener("loadedmetadata",upd);
  a.addEventListener("play",()=>d.querySelector("#pp").textContent="❚❚");a.addEventListener("pause",()=>d.querySelector("#pp").textContent="▶");
  d.querySelector("#pp").onclick=()=>a.paused?a.play().catch(()=>{}):a.pause();
  d.querySelector("#bar").onclick=e=>{const r=e.currentTarget.getBoundingClientRect();if(a.duration)a.currentTime=a.duration*(e.clientX-r.left)/r.width};
  const speeds=[1,1.25,1.5,2];d.querySelector("#sp").onclick=e=>{a.playbackRate=speeds[(speeds.indexOf(a.playbackRate)+1)%speeds.length];e.target.textContent=a.playbackRate+"×"};
  return d}
document.addEventListener("click",e=>{const t=e.target.closest(".ts");const a=$("au");if(t&&a){a.currentTime=+t.dataset.t;a.play().catch(()=>{})}});
document.addEventListener("keydown",e=>{const a=$("au");if(e.code==="Space"&&a&&!["INPUT","TEXTAREA"].includes(document.activeElement.tagName)&&!document.activeElement.isContentEditable){e.preventDefault();a.paused?a.play().catch(()=>{}):a.pause()}});
function askDelete(audio,notes){$("delbox").innerHTML=`<div class="note delask"><b>Delete this meeting?</b><span>Files go to the Trash, so you can still restore them from there.</span>
  <div class="row">${notes&&audio?`<button onclick="doDelete('audio')">Only the recording</button>`:""}<button class="danger" onclick="doDelete('all')">${audio&&notes?"Recording and notes":"Delete"}</button><button onclick="$('delbox').innerHTML=''">Cancel</button></div></div>`}
async function doDelete(what){const r=await api().delete(sel,what);if(!r.ok){$("delbox").innerHTML=`<div class="note"><div class="err" style="margin:0">${esc(r.error)}</div></div>`;return}
  const p=$("pl");if(p){const a=p.querySelector("audio");if(a)a.pause();p.remove()}
  if(what==="all"){sel=null;lastList="";goHome()}else{lastDoc="";lastList="";tick()}}
function retranscribe(btn){if(btn.dataset.sure){retry();return}btn.dataset.sure=1;btn.textContent="Replace notes? Click again";btn.classList.add("go");
  setTimeout(()=>{if(btn.isConnected){delete btn.dataset.sure;btn.textContent="Re-transcribe";btn.classList.remove("go")}},4000)}
async function retry(force){await api().retry(sel,!!force);lastDoc="";await tick()}
async function rename(el){const n=el.textContent.trim();if(n){await api().rename(sel,n);lastDoc="";lastList="";tick()}}
async function copyNotes(b,part){const t=b.innerHTML;await api().copy(sel,part);b.textContent="Copied ✓";setTimeout(()=>b.innerHTML=t,1500)}

async function tick(){st=await api().status();renderSide();await loadList();if(sel)await loadDoc();else renderHome()}
let qTimer,n=0;
window.addEventListener("pywebviewready",async()=>{
  user=await api().user();cal=await api().calendar();keyOk=(await api().settings()).key_set;
  $("q").addEventListener("input",()=>{clearTimeout(qTimer);qTimer=setTimeout(()=>{lastList="";loadList()},200)});
  tick();renderUpd();setInterval(async()=>{if(++n%30===0){cal=await api().calendar();renderUpd()}tick()},1000);
});
</script></body></html>"""

PILL_HTML = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; img-src data:; media-src http://127.0.0.1:*; font-src 'none'; connect-src 'none'; form-action 'none'; base-uri 'none'"><style>
html,body{margin:0;height:100%;background:transparent;overflow:hidden;font:13px -apple-system,BlinkMacSystemFont,sans-serif;-webkit-user-select:none;cursor:default;color:#eceef5}
.p{position:absolute;inset:4px;border-radius:999px;background:rgba(8,9,16,.9);border:1px solid rgba(140,150,255,.28);box-shadow:0 6px 24px rgba(0,0,0,.4),0 0 24px rgba(91,108,255,.25);
display:flex;align-items:center;gap:9px;padding:0 6px 0 14px;backdrop-filter:blur(20px)}
.dot{width:9px;height:9px;border-radius:50%;background:#ff4d5e;box-shadow:0 0 10px #ff4d5e;flex-shrink:0;animation:pulse 1.4s ease-in-out infinite}
.dot.busy{background:#f5b043;box-shadow:0 0 10px #f5b043}.dot.cal{background:#5b6cff;box-shadow:0 0 10px #5b6cff}
@keyframes pulse{50%{opacity:.3}}
.txt{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#a7abbd}.txt b{color:#eceef5;font-weight:600;font-variant-numeric:tabular-nums}
button{font:inherit;font-weight:600;border:0;border-radius:999px;padding:5px 12px;cursor:default;color:#fff;background:linear-gradient(135deg,#5b6cff,#8a5cff)}
button.stop{background:rgba(255,77,94,.18);color:#ff8a96;border:1px solid rgba(255,77,94,.4)}
button.x{background:transparent;color:#6c7086;padding:5px 7px}
</style></head><body><div class="p pywebview-drag-region">
<span class="dot" id="d"></span><span class="txt pywebview-drag-region" id="x">…</span><span id="btns"></span></div><script>
const clock=s=>{s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return(h?h+":"+String(m).padStart(2,"0"):m)+":"+String(x).padStart(2,"0")};
const esc=s=>(s||"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let sig="";const A=()=>window.pywebview.api;
async function tick(){
  const s=await A().status(),d=document.getElementById("d"),x=document.getElementById("x"),b=document.getElementById("btns");
  let mode,html;
  if(s.recording){mode="rec";d.className="dot";x.innerHTML=`<b>REC ${clock(Date.now()/1000-s.started)}</b> · ${esc(s.name)}`;html=`<button class="stop" onclick="this.disabled=true;this.textContent='Saving…';A().stop()">Stop</button>`}
  else if(s.now_event){mode="cal"+s.now_event.uid;d.className="dot cal";x.innerHTML=`<b>${esc(s.now_event.title)}</b> is starting`;
    html=`<button data-uid="${esc(s.now_event.uid)}" onclick="A().start_event(this.dataset.uid)">Record</button><button class="x" data-uid="${esc(s.now_event.uid)}" onclick="A().dismiss_event(this.dataset.uid)">✕</button>`}
  else{mode="busy"+s.transcribing.length;d.className="dot busy";x.innerHTML=`Making notes${s.transcribing.length>1?" ("+s.transcribing.length+")":""}…`;html=`<button onclick="A().show_main()">Open</button>`}
  if(mode!==sig){sig=mode;b.innerHTML=html}
}
window.addEventListener("pywebviewready",()=>{tick();setInterval(tick,1000)});
</script></body></html>"""


QUITTING = threading.Event()  # set when Meet is closing: background threads must stop touching windows/AppKit


def menubar(rec, api):
    """Red '● 12:34' in the macOS menu bar + 'REC' Dock badge while recording."""
    try:
        from AppKit import (NSApp, NSStatusBar, NSVariableStatusItemLength, NSMenu, NSMenuItem, NSColor,
                            NSFont, NSForegroundColorAttributeName, NSFontAttributeName)
        from Foundation import NSObject, NSAttributedString
        from PyObjCTools import AppHelper
    except Exception as e:
        print(f"Menu bar badge off: {e}")
        return

    class MeetMenuTarget(NSObject):
        def openMain_(self, sender):
            api.show_main()

        def stopRec_(self, sender):
            threading.Thread(target=rec.stop, daemon=True).start()

    ui = {}

    def setup():
        item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        target = MeetMenuTarget.alloc().init()
        menu = NSMenu.alloc().init()
        for title, sel in (("Open Meet", "openMain:"), ("Stop recording", "stopRec:")):
            mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, "")
            mi.setTarget_(target)
            menu.addItem_(mi)
        item.setMenu_(menu)
        item.setVisible_(False)
        ui.update(item=item, target=target, stop=menu.itemAtIndex_(1))

    def apply(text, red, recording):
        item = ui.get("item")
        if not item or QUITTING.is_set():
            return
        if text is None:
            item.setVisible_(False)
        else:
            color = NSColor.systemRedColor() if red else NSColor.secondaryLabelColor()
            font = NSFont.monospacedDigitSystemFontOfSize_weight_(13, 0.2)
            item.button().setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(
                text, {NSForegroundColorAttributeName: color, NSFontAttributeName: font}))
            ui["stop"].setHidden_(not recording)
            item.setVisible_(True)
        NSApp.dockTile().setBadgeLabel_("REC" if recording else None)

    def clock(sec):
        sec = int(max(0, sec))
        h, m, x = sec // 3600, sec % 3600 // 60, sec % 60
        return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"

    AppHelper.callAfter(setup)
    last = object()
    while not QUITTING.is_set():
        s = rec.state()
        if s["recording"]:
            args = (f"● {clock(time.time() - s['started'])}", True, True)
        elif s["transcribing"]:
            args = ("◌ Notes…", False, False)
        else:
            args = (None, False, False)
        if args != last and not QUITTING.is_set():
            last = args
            AppHelper.callAfter(apply, *args)
        time.sleep(1)


def run_app():
    import webview
    apply_settings()
    ensure_dirs()
    migrate_legacy()
    import_existing()
    recover_orphans()
    rec = Recorder()
    cal = Calendar()
    if SYS == "system":
        threading.Thread(target=build_tap, daemon=True).start()
    api = Api(rec, cal)

    main = webview.create_window("Meet", html=MAIN_HTML, js_api=api, width=1120, height=740,
                                 min_size=(780, 520), background_color="#05060a", text_select=True)
    x, y = 900, 40
    try:
        x = webview.screens[0].width - 380
    except Exception:
        pass
    pill = webview.create_window("Meet recording", html=PILL_HTML, js_api=api, width=360, height=54,
                                 x=x, y=y, frameless=True, on_top=True, easy_drag=True,
                                 transparent=True, hidden=True, resizable=False)
    api._main = main
    shown = {"v": False}

    def sync_pill():
        if QUITTING.is_set():
            return
        s = rec.state()
        want = s["recording"] or bool(s["transcribing"]) or cal.now_event() is not None
        if want != shown["v"]:
            shown["v"] = want
            (pill.show if want else pill.hide)()

    rec.on_change = sync_pill

    def quit_app():
        QUITTING.set()
        for w in list(webview.windows):
            try:
                w.destroy()
            except Exception:
                pass
        threading.Timer(2.0, lambda: os._exit(0)).start()

    api._quit = quit_app
    threading.Thread(target=api._upd.loop, daemon=True).start()
    threading.Thread(target=cal.loop, args=(sync_pill,), daemon=True).start()

    def on_closed():
        QUITTING.set()
        if rec.state()["recording"]:
            rec.stop(transcribe_after=False)  # keep the audio; transcribe it next time
        try:
            pill.destroy()
        except Exception:
            pass
        # Exit hard: letting Python shut down normally while background threads still call into
        # AppKit/WebKit is what crashed Meet on quit ("Meet quit unexpectedly").
        threading.Timer(1.5, lambda: os._exit(0)).start()

    main.events.closed += on_closed
    webview.start(menubar, (rec, api))
    QUITTING.set()
    if rec.state()["recording"]:
        rec.stop(transcribe_after=False)
    os._exit(0)


def run_cli(path):
    apply_settings()
    audio = Path(path).expanduser()
    print(f"Transcribing {audio.name} with {MODEL}...")
    md = audio.with_suffix(".md")
    md.write_text(transcribe(audio), encoding="utf-8")
    print(f"Notes: {md}")
    subprocess.run(["open", str(md)])


def run_setup():
    """Used by the installer: load dependencies and build the audio helper ahead of time."""
    apply_settings()
    import webview, markdown, httpx, icalendar, recurring_ical_events  # noqa: F401
    from google import genai  # noqa: F401  (forces uv to install everything now)
    print("Render check:", "ok" if "<li" in render_md("- a") else "failed")
    print("Meet version:", APP_VERSION)
    print("Call audio:", build_tap()["status"])


if __name__ == "__main__":
    if sys.argv[1:] == ["--setup"]:
        run_setup()
    elif len(sys.argv) > 1:
        run_cli(sys.argv[1])
    else:
        # Crash log: Python errors and hard crashes go to ~/Library/Logs/Meet/meet.log (send it when Meet crashes).
        try:
            import faulthandler, logging
            logdir = Path.home() / "Library/Logs/Meet"
            logdir.mkdir(parents=True, exist_ok=True)
            lf = logdir / "meet.log"
            if lf.exists() and lf.stat().st_size > 2_000_000:
                lf.replace(logdir / "meet.old.log")
            _log = open(lf, "a", buffering=1, encoding="utf-8")
            _log.write(f"\n--- Meet {APP_VERSION} started {datetime.now().isoformat(timespec='seconds')} ---\n")
            faulthandler.enable(file=_log, all_threads=True)
            sys.stdout = sys.stderr = _log
            def _hook(args):
                import traceback
                _log.write("Thread error:\n" + "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))
            threading.excepthook = _hook
        except Exception:
            pass
        run_app()
