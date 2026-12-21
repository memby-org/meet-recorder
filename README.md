# Meet

Records your meetings (your voice + the call) and turns them into notes with Gemini:
summary, decisions, tasks, open questions and a full transcript. Works with Google Meet,
Slack huddles, Zoom — anything that plays on your Mac.

Requirements: Apple Silicon Mac (M1 or newer), macOS 14.2+, a Gemini API key.

## Install (no Terminal)

1. Download **Meet.zip** (from Slack or the Releases page) and double-click it.
2. Drag **Meet** into your **Applications** folder.
3. Open Meet. macOS says it can't verify the app → click **Done**.
4. Open **System Settings → Privacy & Security**, scroll down, click **Open Anyway** next to "Meet", confirm with your password.
5. In Meet, open **Settings** (bottom left), paste your Gemini API key, click **Save**.
6. Press **Record**. Allow the **microphone** and **system audio recording** prompts.

Steps 3–4 repeat once for each new version (the app is not signed with a paid Apple Developer account).

## Before recording

Tell everyone in the meeting it is being recorded. The audio goes to Google Gemini.
Meet records everything your Mac plays while recording (call, videos, notification sounds).

## Where things are

- Notes and recordings: `~/Desktop/MeetingNotes` (change in Settings)
- Gemini key: macOS Keychain
- Settings: `~/.config/meet/config.json`

## Releasing a new version (maintainer)

```
git tag v1.0.1 && git push origin v1.0.1
```
GitHub Actions builds `Meet.zip` and attaches it to a release. Or run the workflow manually
(Actions → Build Meet.app → Run workflow) and download the artifact.
