#!/bin/bash
# Checks the bundled ffmpeg is self-contained and can run Meet's exact audio pipeline.
set -euo pipefail
FF=build/ffmpeg
if otool -L "$FF" | tail -n +2 | grep -v -e '/System/Library/' -e '/usr/lib/'; then
  echo "ffmpeg links non-system libraries (would break on other Macs)"; exit 1
fi
python3 - <<'PY'
import math, struct
with open("build/tone.raw", "wb") as f:
    f.write(b"".join(struct.pack("<ff", s, s) for s in (0.3*math.sin(2*math.pi*440*i/48000) for i in range(48000*3))))
PY
"$FF" -hide_banner -loglevel error -y \
  -f f32le -ar 48000 -ac 2 -i build/tone.raw -f f32le -ar 48000 -ac 2 -i build/tone.raw \
  -filter_complex "[0:a]aformat=sample_rates=48000:channel_layouts=mono[m];[1:a]aformat=sample_rates=48000:channel_layouts=mono[s];[m][s]amerge=inputs=2[a]" \
  -map "[a]" -ar 16000 -c:a aac -b:a 64k build/test.m4a
"$FF" -hide_banner -i build/test.m4a -af volumedetect -f null - 2>&1 | grep max_volume
echo "ffmpeg pipeline OK"
