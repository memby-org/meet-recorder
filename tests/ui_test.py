"""End-to-end UI tests: the real page HTML/JS driven in Chromium, talking to the real Python Api.

The bridge mimics pywebview exactly where it matters: API functions are created with
`new Function` (like pywebview's api.js), under the page's own Content-Security-Policy.
Only the Mac-specific edges are replaced: microphone (test tone), call-audio helper
(fake tone writer), Gemini (canned notes), Keychain, pbcopy/open.

Run:  python3 tests/ui_test.py      (needs: ffmpeg, playwright + chromium)
"""
import json, os, shutil, sys, tempfile, time, types
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="meet-ui-"))
BIN = TMP / "bin"
BIN.mkdir()
(BIN / "pbcopy").write_text(f"#!/bin/sh\ncat > {TMP}/clipboard\n")
(BIN / "open").write_text("#!/bin/sh\nexit 0\n")
for f in BIN.iterdir():
    f.chmod(0o755)
os.environ["PATH"] = f"{BIN}:{os.environ['PATH']}"
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright"))  # before HOME changes
os.environ["HOME"] = str(TMP / "home")
(TMP / "home").mkdir()

# ---- load the app module ----
m = types.ModuleType("meet")
m.__file__ = str(ROOT / "meet.py")
exec(compile((ROOT / "meet.py").read_text(), "meet.py", "exec"), m.__dict__)
m.CONFIG = TMP / "config.json"
m.save_config(folder=str(TMP / "notes"), me="Paulius", ics_url="https://calendar.google.com/calendar/ical/x/private-abc/basic.ics")
m.apply_settings()
m.mic_input = lambda: ["-re", "-f", "lavfi", "-i", "sine=f=300:sample_rate=48000"]
fake_tap = TMP / "fake_tap.py"
fake_tap.write_text('''#!/usr/bin/env python3
import sys, math, struct, time, signal
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
print("FORMAT 48000 2", flush=True)
f = open(sys.argv[1], "wb"); t = 0
while True:
    f.write(b"".join(struct.pack("<ff", s, s) for s in (0.3*math.sin(2*math.pi*600*(t+i)/48000) for i in range(4800))))
    f.flush(); t += 4800; time.sleep(0.1)
''')
fake_tap.chmod(0o755)
m.TAP.update(status="ready", path=str(fake_tap))
NOTES_MD = """# CRM migracija
## Summary
* Aptarta CRM migracija.
## Decisions
* Perkelti dokumentus.
## Tasks
- [ ] Įjungti korteles — Paulius — ?
## Key discussion points
* Kortelės
## Open questions
* Pavadinimas?
## Transcript
[00:01] Paulius: Labas.
[00:04] Speaker B: Sveiki, <img src=x onerror=alert(1)>.
"""
m.transcribe = lambda audio: NOTES_MD
m.get_key = lambda: "AIzaTESTKEYTESTKEYTESTKEY1234"
m.ensure_dirs()
# a meeting made by the old script (notes only)
(m.NOTES / "2026-12-01_1000_old-meeting.md").write_text("# Old meeting\n## Summary\n* old\n")
m.import_existing()

rec, cal = m.Recorder(), m.Calendar()
from datetime import datetime as _dt, timedelta as _td
_n = _dt.now()
_f = lambda d: d.isoformat(timespec="minutes")
cal.events = [
    {"uid": "p1", "title": "Morning sync", "start": _f(_n.replace(hour=0, minute=5)), "end": _f(_n.replace(hour=0, minute=20))},
    {"uid": "l1", "title": "Live 1on1", "start": _f(_n - _td(minutes=10)), "end": _f(_n + _td(minutes=20))},
    {"uid": "u1", "title": "Daily", "start": _f(_n + _td(days=1)), "end": _f(_n + _td(days=1, minutes=15))},
]
api = m.Api(rec, cal)
api.models = lambda: ["gemini-3.8-flash", "gemini-3.8-pro"]
API_NAMES = [n for n in dir(api) if not n.startswith("_") and callable(getattr(api, n))]

SHIM = """
window.pywebview = {api: {}};
for (const n of %s) {
  // same technique as pywebview's api.js: functions built with new Function (needs CSP unsafe-eval)
  window.pywebview.api[n] = new Function('...args',
    'return window.__py(' + JSON.stringify(n) + ', JSON.stringify(args)).then(r => JSON.parse(r))');
}
window.addEventListener('load', () => setTimeout(() => window.dispatchEvent(new Event('pywebviewready')), 0));
""" % json.dumps(API_NAMES)

failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def bridge(source, name, args_json):
    res = getattr(api, name)(*json.loads(args_json))
    return json.dumps(res, default=str)


def open_page(browser, html, problems):
    page = browser.new_page(viewport={"width": 1200, "height": 800})
    page.on("pageerror", lambda e: problems.append(f"page error: {e}"))
    page.on("console", lambda msg: msg.type == "error" and problems.append(f"console: {msg.text}"))
    page.on("dialog", lambda d: (problems.append(f"dialog opened: {d.message}"), d.dismiss()))
    page.expose_binding("__py", bridge)
    # The bridge goes inside the page, after the CSP meta tag, so the page's security policy
    # applies to it exactly as it does to pywebview's injected api.js in the real app.
    html = html.replace("</head>", "<script>" + SHIM + "</script></head>", 1)
    # serve the page from a URL (init scripts run on navigation, as in the real app window)
    page.route("http://127.0.0.1:1/", lambda route: route.fulfill(status=200, content_type="text/html", body=html))
    page.goto("http://127.0.0.1:1/", wait_until="load")
    return page


with sync_playwright() as p:
    # Chromium's Local Network Access check treats the test page as "public" and blocks the
    # 127.0.0.1 audio feed; the app's WebKit window has no such check, so turn it off here.
    browser = p.chromium.launch(args=["--disable-features=LocalNetworkAccessChecks,PrivateNetworkAccessSendPreflights,BlockInsecurePrivateNetworkRequests"])
    problems = []
    page = open_page(browser, m.MAIN_HTML, problems)

    print("Home")
    try:
        page.wait_for_selector(".hello", timeout=5000)
    except Exception:
        print("  page problems:", problems); raise
    check("Paulius" in page.inner_text(".hello"), "greeting shows the user's name")
    check(page.is_visible(".newbtn"), "+ button visible next to search")
    check("old meeting" in page.inner_text("#list").lower(), "meetings from the old script are listed")
    ag = page.inner_text(".agenda")
    check("Daily" in ag and "tomorrow" in ag.lower(), "agenda shows tomorrow's meeting under Tomorrow")
    check(page.query_selector(".ev.live") is not None and "Now" in page.inner_text(".ev.live"), "meeting happening now is marked live")
    check("Not recorded" in page.inner_text(".ev.past") if _n.hour or _n.minute > 20 else True, "past meeting today shows Not recorded")

    print("Record")
    page.click(".newbtn")
    page.fill("#name", "CRM migracija")
    page.click("#go")
    page.wait_for_selector(".orb.rec", timeout=8000)
    check(page.is_visible("#t"), "recording view with timer")
    check(page.is_visible(".livebtn"), "sidebar shows live recording timer")
    time.sleep(3)
    t0 = time.time()
    page.click(".stopb")
    page.wait_for_selector(".working, .body h2", timeout=5000)
    check(time.time() - t0 < 2.5, f"one Stop click responds immediately ({time.time() - t0:.1f}s)")
    page.wait_for_selector(".body h2", timeout=30000)
    check("Aptarta CRM migracija" in page.inner_text(".body"), "notes appear after stop")
    check(page.is_visible("#pl"), "audio player shown")
    try:
        page.wait_for_function("document.getElementById('au') && document.getElementById('au').duration > 1", timeout=10000)
    except Exception:
        print("  audio debug:", page.evaluate("(()=>{const a=document.getElementById('au');return {src:a.src,err:a.error&&a.error.code,msg:a.error&&a.error.message,ns:a.networkState,rs:a.readyState}})()"), problems)
        raise
    page.click(".ts >> nth=1")
    page.wait_for_function("document.getElementById('au').currentTime >= 3.5", timeout=5000)
    check(True, "clicking a timestamp seeks the player")
    page.evaluate("document.getElementById('au').pause()")
    check(page.query_selector(".body img") is None, "transcript HTML is not executed (no <img> element)")
    mid = page.get_attribute(".item.sel", "data-id")
    meta = m.load_meta(mid)
    check(meta["audio_seconds"]["mic"] > 2 and meta["audio_seconds"]["call"] > 2, "both mic and call audio recorded")

    print("Re-transcribe")
    page.click("text=Re-transcribe")
    check(page.is_visible("text=Replace notes? Click again"), "Re-transcribe asks to click again first")
    page.click("text=Replace notes? Click again")
    page.wait_for_selector("text=Copy summary", timeout=30000)
    time.sleep(1.5)
    page.wait_for_selector("text=Copy summary", timeout=30000)
    check((m.LOGS / f"{mid}.previous.md").exists(), "Re-transcribe keeps the previous notes")
    check(m.load_meta(mid)["status"] == "done", "Re-transcribe makes new notes")

    print("Copy")
    page.click("text=Copy summary")
    time.sleep(0.5)
    clip = (TMP / "clipboard").read_text()
    check("Tasks" in clip and "Transcript" not in clip, "Copy summary & tasks copies only summary/decisions/tasks")
    check("Įjungti" in clip, "copied text keeps Lithuanian letters (UTF-8)")
    page.click(".cbtn")
    page.wait_for_selector(".cmenu input", timeout=5000)
    for box in page.query_selector_all(".cmenu input"):
        if box.get_attribute("value") in ("tasks", "transcript"):
            box.check()
        else:
            box.uncheck()
    page.click("#cpsel")
    time.sleep(0.5)
    clip = (TMP / "clipboard").read_text()
    check("Tasks" in clip and "Transcript" in clip and "Summary" not in clip, "Copy ▾ copies exactly the chosen sections")

    print("Folders")
    page.click(".newf")
    page.fill(".fold input", "Eimantas 1on1")
    page.keyboard.press("Enter")
    page.wait_for_selector(".fold >> text=Eimantas 1on1", timeout=5000)
    check(True, "create a folder from the sidebar")
    page.click(".fbtn")
    page.click(".fmenu >> text=Eimantas 1on1")
    page.wait_for_function("document.querySelector('.fbtn') && document.querySelector('.fbtn').textContent.includes('Eimantas')", timeout=5000)
    fid = m.load_meta(mid).get("folder")
    check(bool(fid), "move a meeting into a folder from its page")
    check(page.query_selector(f".fold[data-fid='{fid}'] + .fitems .item[data-id='{mid}']") is not None, "meeting shows under its folder in the sidebar")
    r = rec.start("crm  MIGRACIJA!")  # same name, different case/punctuation
    time.sleep(2)
    rec.stop(transcribe_after=False)
    check(m.load_meta(r["id"]).get("folder") == fid, "new meeting with the same name is auto-filed into that folder")
    api.delete(r["id"], "all")
    page.hover(f".fold[data-fid='{fid}']")
    page.click(f".fold[data-fid='{fid}'] [title='Delete folder']")
    page.click(f".fold[data-fid='{fid}'] .sure")
    page.wait_for_function(f"!document.querySelector(\".fold[data-fid='{fid}']\")", timeout=5000)
    check(not m.load_meta(mid).get("folder"), "deleting a folder moves its meetings back to Inbox")
    page.click(f".item[data-id='{mid}']")

    print("Update banner")
    api._upd.state, api._upd.latest = "available", "9.9.9"
    page.evaluate("updState='';renderUpd()")
    page.wait_for_selector("#updbar", timeout=5000)
    check("9.9.9" in page.inner_text("#updbar"), "new version shows a banner at the top")
    page.click("#updbar >> text=Later")
    check(page.query_selector("#updbar") is None, "Later hides the banner")
    api._upd.state = "current"

    print("Settings")
    page.click(".gear")
    page.wait_for_selector(".set h1", timeout=5000)
    txt = page.inner_text(".set")
    check(txt.count("Connected") >= 2, "key and calendar show Connected" + ("" if txt.count("Connected") >= 2 else f" (got: {txt[:400]!r})"))
    page.wait_for_function("document.getElementById('models').children.length > 0", timeout=5000)
    check(True, "model list loaded")
    page.click("text=Check now")
    page.wait_for_selector("text=checked", timeout=5000)
    check(True, "Check now gives feedback")

    print("Delete")
    page.click(f".item[data-id='{mid}']")
    page.wait_for_selector(".del", timeout=5000)
    page.click(".del")
    page.click("text=Recording and notes")
    page.wait_for_selector(".hello", timeout=5000)
    check(page.query_selector(f".item[data-id='{mid}']") is None, "deleted meeting leaves the list")
    check((TMP / "home" / ".Trash" / f"{mid}.md").exists(), "deleted files are in the Trash")

    print("Pill")
    pill_problems = []
    rec.start("Pill test")
    pill = open_page(browser, m.PILL_HTML, pill_problems)
    pill.wait_for_selector("text=REC", timeout=5000)
    check(True, "pill shows REC while recording")
    rec.stop(transcribe_after=False)
    problems += pill_problems

    print("Page health")
    check(not problems, "no page errors, console errors, CSP violations or dialogs" + (f": {problems}" if problems else ""))
    browser.close()

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{'ALL UI TESTS PASSED' if not failures else f'{len(failures)} FAILED'}")
sys.exit(1 if failures else 0)
