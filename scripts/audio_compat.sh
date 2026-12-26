#!/usr/bin/env bash
# Add a TV-friendly audio track to .mkv files whose main audio is DTS or TrueHD.
# Replaces the old Tdarr flow. Use it through: make media-audio
#
#   audio_compat.sh TARGET [AUDIO] [OUTPUT]
#
# TARGET  an .mkv file or a folder (searched recursively)
# AUDIO   eac3 (default), ac3 or aac
# OUTPUT  empty    only show what would be done
#         replace  swap the original file; this breaks its hardlink to the torrent
#         a folder write new files there, originals stay untouched
#
# The new track comes first and is the default. All original tracks are kept.
# 5.1 and above becomes 5.1; stereo stays stereo.
set -uo pipefail
PATH="/usr/lib/jellyfin-ffmpeg:$PATH"

die() { echo "ERROR: $*" >&2; exit 2; }
to_arr() { realpath -m -- "${1/#\/mnt\/media_pool\/arr/\/arr}"; }
size_gb() { awk -v b="$1" 'BEGIN { printf "%.1f GB", b / 1e9 }'; }
probe() { ffprobe -v error "${@:2}" -show_streams -show_format -of json "$1" </dev/null; }

[ -n "${1:-}" ] || die "TARGET is missing"
target=$(to_arr "$1")
audio=${2:-eac3}
output=${3:-}
[ -e "$target" ] || die "not found: $target"
case "$audio" in
  eac3 | ac3) surround=640k stereo=224k ;;
  aac) surround=384k stereo=192k ;;
  *) die "AUDIO must be eac3, ac3 or aac" ;;
esac
if [ "$output" = replace ]; then
  case "$target/" in /arr/ | /arr/torrents/*) die "replacing files in torrents would break seeding" ;; esac
elif [ -n "$output" ]; then
  output=$(to_arr "$output")
  case "$output/" in /arr/torrents/*) die "OUTPUT must not be inside torrents" ;; esac
  [ ! -e "$output" ] || [ -d "$output" ] || die "OUTPUT must be a folder or: replace"
fi

tmp="" pid=""
trap '[ -z "$pid" ] || { kill "$pid"; wait "$pid"; } 2>/dev/null; [ -z "$tmp" ] || rm -f -- "$tmp"; exit 130' INT TERM HUP

# Prints "index channels language" of the main lossless track, or why to skip.
choose() {
  jq -r --arg codec "$audio" '
    [.streams[] | select(.codec_type == "audio")
      | . + {lang: ((.tags.language // .tags.LANGUAGE // "und") | ascii_downcase),
             extra: (((.tags.title // .tags.TITLE // "") | test("commentary"; "i")) or .disposition.comment == 1)}] as $all
    | [$all[] | select(.codec_name == "dts" or .codec_name == "truehd")] as $lossless
    | (([$lossless[] | select(.extra | not)] + $lossless)[0]) as $main
    | if $main == null then "skip no DTS or TrueHD audio"
      else ([$main.channels, 6] | min) as $ch
      | if any($all[]; .codec_name == $codec and .lang == $main.lang and .channels >= $ch and (.extra | not))
        then "skip already has \($codec) \($main.lang)"
        else "\($main.index) \($ch) \($main.lang)" end
      end'
}

convert() { # source destination index channels language
  local src=$1 dest=$2 index=$3 channels=$4 lang=$5 dir need free before rate=$stereo
  dir=$(dirname -- "$dest")
  mkdir -p -- "$dir" || return 1
  need=$(($(stat -c %s -- "$src") * 105 / 100))
  free=$(df -PB1 -- "$dir" | awk 'NR == 2 { print $4 }')
  [ "$free" -gt "$need" ] || { echo "  FAILED not enough free space in $dir"; return 1; }
  [ "$channels" -le 2 ] || rate=$surround
  before=$(stat -c '%i %s %Y' -- "$src")
  tmp="$dir/.$(basename -- "$dest" .mkv | cut -c1-60).$$.audio-tmp" # not .mkv: hidden from Jellyfin

  ffmpeg -nostdin -v error -stats -y -i "$src" \
    -map 0:v -map "0:$index" -map 0:a -map '0:s?' -map '0:t?' -c copy \
    -c:a:0 "$audio" -ac:a:0 "$channels" -b:a:0 "$rate" \
    "${clear_stats[@]}" -metadata:s:a:0 language="$lang" -metadata:s:a:0 title="${audio^^}-Compat" \
    -disposition:a -default -disposition:a:0 default \
    -max_muxing_queue_size 9999 -f matroska "$tmp" </dev/null &
  pid=$!
  wait "$pid"
  local status=$?
  pid=""

  if [ $status -ne 0 ]; then
    echo "  FAILED ffmpeg exit $status"
  elif ! jq -en --arg codec "$audio" --argjson a "$(probe "$src")" --argjson b "$(probe "$tmp")" '
      def tracks($type): [.streams[] | select(.codec_type == $type)
        | [.codec_name, (.tags.language // "und"), .tags.title]];
      ($b.streams | length) == ($a.streams | length) + 1
      and ($a | tracks("audio")) == ($b | tracks("audio")[1:])
      and all("video", "subtitle"; . as $t | ($a | tracks($t)) == ($b | tracks($t)))
      and ([$b.streams[] | select(.codec_type == "audio")][0].codec_name == $codec)
      and ((($a.format.duration | tonumber) - ($b.format.duration | tonumber)) | fabs) < 2' >/dev/null; then
    echo "  FAILED new file does not match the original"
  elif [ "$before" != "$(stat -c '%i %s %Y' -- "$src")" ]; then
    echo "  FAILED original changed meanwhile"
  elif chmod --reference="$src" -- "$tmp" && mv -f -- "$tmp" "$dest"; then
    tmp=""
    echo "  DONE $dest"
    return 0
  fi
  rm -f -- "$tmp"
  tmp=""
  return 1
}

# The new track must not inherit the size statistics of the lossless one.
clear_stats=()
for tag in BPS DURATION NUMBER_OF_FRAMES NUMBER_OF_BYTES _STATISTICS_TAGS _STATISTICS_WRITING_APP _STATISTICS_WRITING_DATE_UTC; do
  clear_stats+=(-metadata:s:a:0 "$tag=" -metadata:s:a:0 "$tag-eng=")
done

# The file header is enough for a scan; convert always starts from a full probe.
scan_one() { printf '%s\t%s\0' "$1" "$(probe "$1" -probesize 100000 -analyzeduration 0 2>/dev/null | choose 2>/dev/null)"; }
export -f probe choose scan_one
export audio

todo=0 done=0 skipped=0 failed=0 bytes=0 linked=0
while IFS= read -r -d '' record; do
  src=${record%$'\t'*} choice=${record##*$'\t'}
  # A long run may reach this file hours after the scan: look again.
  [ -z "$output" ] || [ "${choice%% *}" = skip ] || choice=$(probe "$src" | choose)
  [ -n "$choice" ] || { echo "FAILED cannot read $src"; failed=$((failed + 1)); continue; }
  if [ "${choice%% *}" = skip ]; then
    skipped=$((skipped + 1))
    [ -d "$target" ] || echo "SKIP ${choice#skip }: $src"
    continue
  fi
  read -r index channels lang <<<"$choice"
  if [ "$output" = replace ] || [ -z "$output" ]; then
    dest=$src
  elif [ -d "$target" ]; then
    dest="$output/${src#"${target%/}"/}"
  else
    dest="$output/$(basename -- "$src")"
  fi
  if [ -n "$output" ] && [ "$output" != replace ] && [ -e "$dest" ]; then
    echo "SKIP output exists: $dest"
    skipped=$((skipped + 1))
    continue
  fi

  size=$(stat -c %s -- "$src")
  note=""
  if [ "$(stat -c %h -- "$src")" -gt 1 ]; then
    linked=$((linked + size))
    note=", hardlinked"
  fi
  todo=$((todo + 1)) bytes=$((bytes + size))
  echo "$audio ${channels}ch $lang ($(size_gb "$size")$note): $src"
  [ -z "$output" ] || { convert "$src" "$dest" "$index" "$channels" "$lang" && done=$((done + 1)); } || failed=$((failed + 1))
done < <(find "$target" -type f -iname '*.mkv' -print0 |
  xargs -0 -r -n 1 -P 8 bash -c 'scan_one "$1"' _ | sort -z)

echo
if [ -z "$output" ]; then
  echo "DRY-RUN: $todo to convert ($(size_gb "$bytes")), $skipped skipped, $failed unreadable"
  echo "OUTPUT=replace would use about $(size_gb "$linked") extra: hardlinked files become second copies"
else
  echo "$done converted, $skipped skipped, $failed failed"
fi
[ "$failed" -eq 0 ]
