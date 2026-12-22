# PyInstaller spec for Meet.app (built by .github/workflows/build.yml)
from PyInstaller.utils.hooks import collect_submodules

a = Analysis(
    ["meet.py"],
    binaries=[("build/ffmpeg", "bin"), ("build/meet-audiotap", "bin")],
    hiddenimports=["webview.platforms.cocoa", "markdown.extensions.sane_lists", "markdown.extensions.nl2br"]
    + collect_submodules("recurring_ical_events") + collect_submodules("icalendar"),
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Meet", console=False, target_arch="arm64")
coll = COLLECT(exe, a.binaries, a.datas, name="Meet")
app = BUNDLE(
    coll,
    name="Meet.app",
    icon="build/Meet.icns",
    bundle_identifier="org.memby.meet",
    info_plist={
        "CFBundleName": "Meet",
        "CFBundleDisplayName": "Meet",
        "CFBundleShortVersionString": "1.0.0",
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
        "NSMicrophoneUsageDescription": "Meet records your voice in meetings.",
        "NSAudioCaptureUsageDescription": "Meet records the call audio of your meetings.",
    },
)
