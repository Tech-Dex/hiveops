#!/usr/bin/env bash
# Run with: make media-test (inside a throwaway container, on generated files)
set -euo pipefail
PATH="/usr/lib/jellyfin-ffmpeg:$PATH"
here=$(dirname "$(realpath "$0")")
run() { bash "$here/audio_compat.sh" "$@"; }
tracks() { ffprobe -v error -select_streams a -show_entries stream=codec_name,channels:stream_disposition=default:stream_tags=language,title -of csv=p=0 "$1"; }
fail() { echo "FAIL: $*"; exit 1; }
[ ! -e /arr ] || fail "needs a container without /arr"

lib="/arr/media/It's a \"Test\" [x] (2020)"
mkdir -p "$lib/sub" /arr/torrents
printf '1\n00:00:00,000 --> 00:00:01,000\nhi\n' > /tmp/s.srt
make_file() { # file codec layout
  ffmpeg -nostdin -v error -y -f lavfi -i testsrc=d=3:s=64x64 -f lavfi -i "anoisesrc=d=3:r=48000,aformat=channel_layouts=$3" \
    -i /tmp/s.srt -map 0 -map 1 -map 1 -map 2 -c:v mpeg4 -c:a "$2" -strict -2 -c:s srt \
    -metadata:s:a:0 title=Commentary -metadata:s:a:1 title=Main -metadata:s:a:0 language=eng -metadata:s:a:1 language=jpn \
    -disposition:a:1 default "$1"
}
make_file "$lib/dts.mkv" dca '5.1(side)'
make_file "$lib/sub/thd.mkv" truehd stereo
make_file "$lib/plain.mkv" ac3 stereo
ln "$lib/dts.mkv" /arr/torrents/dts.mkv
sum=$(sha256sum < /arr/torrents/dts.mkv)

run "$lib" | grep '2 to convert' >/dev/null || fail plan
[ "$(find /arr -type f | wc -l)" = 4 ] || fail "dry-run wrote files"
if run /arr/torrents eac3 replace || run "$lib" eac3 /arr/media/../torrents/x || run "$lib" mp3; then fail "unsafe input accepted"; fi

run "$lib" aac /arr/out
[ "$(tracks "/arr/out/dts.mkv" | head -1)" = 'aac,6,1,jpn,AAC-Compat' ] || fail "aac: $(tracks /arr/out/dts.mkv)"
[ "$(tracks "/arr/out/sub/thd.mkv" | head -1)" = 'aac,2,1,jpn,AAC-Compat' ] || fail "stereo: $(tracks /arr/out/sub/thd.mkv)"
[ ! -e /arr/out/plain.mkv ] || fail "converted a file without DTS/TrueHD"

run "$lib/dts.mkv" eac3 replace
[ "$(tracks "$lib/dts.mkv" | cut -d, -f1-3 | tr '\n' ' ')" = 'eac3,6,1 dts,6,0 dts,6,0 ' ] || fail "replace: $(tracks "$lib/dts.mkv")"
[ "$sum" = "$(sha256sum < /arr/torrents/dts.mkv)" ] || fail "torrent copy changed"
run "$lib/dts.mkv" eac3 replace | grep 'already has eac3' >/dev/null || fail "second run converted again"
[ "$(tracks "$lib/dts.mkv" | tail -2 | cut -d, -f1,4,5 | tr '\n' ' ')" = 'dts,eng,Commentary dts,jpn,Main ' ] || fail "original tags lost"

head -c 100000 /dev/urandom > "$lib/bad.mkv"
! run "$lib/bad.mkv" eac3 replace || fail "corrupt file accepted"
[ -z "$(find /arr -name '*.audio-tmp')" ] || fail "temp files left"
echo ok
