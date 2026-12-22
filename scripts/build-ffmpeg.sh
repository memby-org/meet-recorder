#!/bin/bash
# Builds a small, self-contained ffmpeg (only what Meet needs, no Homebrew libraries)
# so it can ship inside Meet.app. Output: build/ffmpeg
set -euo pipefail
VER=7.1
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$ROOT/build" && cd "$ROOT/build"
curl -fsSL "https://ffmpeg.org/releases/ffmpeg-$VER.tar.xz" | tar xJ
cd "ffmpeg-$VER"
./configure \
  --disable-everything --disable-autodetect --disable-doc --disable-ffplay --disable-ffprobe --disable-network \
  --enable-avfoundation \
  --enable-indev=avfoundation \
  --enable-encoder=aac,pcm_s16le \
  --enable-decoder=aac,pcm_f32le,pcm_s16le \
  --enable-demuxer=pcm_f32le,mov,aac \
  --enable-muxer=ipod,mp4,null \
  --enable-parser=aac \
  --enable-bsf=aac_adtstoasc \
  --enable-protocol=file,pipe \
  --enable-filter=abuffer,abuffersink,aformat,amerge,aresample,anull,pan,volumedetect,apad,atrim
make -j"$(sysctl -n hw.ncpu)"
cp ffmpeg "$ROOT/build/ffmpeg"
echo "Linked libraries:"; otool -L "$ROOT/build/ffmpeg"
