#!/usr/bin/env python3
"""Find duplicate data between /arr/torrents and /arr/media.

Runs inside the qbittorrent container (it has /arr, python3 and the local API):

  docker exec -i qbittorrent python3 - < scripts/media_links.py                    # dry-run
  docker exec -i qbittorrent python3 - --apply relink < scripts/media_links.py
  docker exec -i qbittorrent python3 - --apply delete < scripts/media_links.py
  docker exec -i qbittorrent python3 - --apply exe < scripts/media_links.py

The dry-run compares samples of each file to stay fast; relink compares every byte.

relink  replaces byte-identical copies with hardlinks. No content is lost.
delete  PERMANENTLY removes torrent videos that qBittorrent does not know about,
        only when the library has the same episode/movie.
exe     PERMANENTLY removes executables, with their torrent in qBittorrent.
        Torrents that also hold a video are skipped.
All other torrents in qBittorrent are only reported, never touched.
"""
import argparse
import collections
import filecmp
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

API = "http://localhost:8080/api/v2"
EXECUTABLE = (".exe", ".scr", ".msi", ".bat", ".cmd", ".lnk", ".com", ".vbs", ".ps1")
VIDEO = (".mkv", ".mp4", ".avi", ".m2ts", ".ts")
MIN_AGE = 86400  # ignore files changed in the last day: may still be importing
OK_RATIO, OK_DAYS = 1.0, 30  # rule of thumb only; tracker rules win

File = collections.namedtuple("File", "path dev ino nlink size mtime")
nfc = lambda s: unicodedata.normalize("NFC", s)
is_video = lambda p: p.lower().endswith(VIDEO)
gb = lambda n: f"{n / 1e9:,.1f} GB"


def scan(root):
    def fail(err):
        raise err  # a partial scan must never lead to a delete

    out = []
    for base, _, names in os.walk(root, onerror=fail):
        for name in names:
            path = os.path.join(base, name)
            if os.path.islink(path):
                continue
            s = os.stat(path)
            out.append(File(path, s.st_dev, s.st_ino, s.st_nlink, s.st_size, s.st_mtime))
    return out


def api(path):
    with urllib.request.urlopen(f"{API}/{path}", timeout=30) as r:
        return json.load(r)


def load_torrents():
    torrents = api("torrents/info")
    if not torrents:
        sys.exit("qBittorrent returned no torrents: refusing to continue")
    for t in torrents:
        files = api("torrents/files?hash=" + urllib.parse.quote(t["hash"]))
        t["paths"] = {nfc(os.path.join(t["save_path"], f["name"])) for f in files}
    return torrents


def norm(title):
    title = re.sub(r"['’꞉]", "", title.lower().replace("&", " and "))
    return " ".join(re.findall(r"\w+", title.replace("_", " ")))


def identify(name):
    """Release or library name -> (title, year, episode); None when unsure."""
    name = re.sub(r"^\s*\[[^\]]*\]\s*", "", name)
    ep = re.search(r"\bS(\d{1,2})[ .]?E(\d{1,4})(?!\d)(-?E?\d+)?", name, re.I)
    if ep:
        if ep[3]:
            return None  # multi-episode file: do not guess
        title, episode = name[:ep.start()], (int(ep[1]), int(ep[2]))
    else:
        title, episode = name, None
    years = list(re.finditer(r"(?<!\d)(?:19|20)\d\d(?!\d)", title))
    years = [y for y in years if y.start() > 0]
    year = int(years[-1][0]) if years else None
    if years:
        title = title[:years[-1].start()]
    elif episode is None:
        return None
    title = norm(title)
    return (title, year, episode) if title else None


def build_library(media):
    lib = collections.defaultdict(list)
    for f in media:
        if is_video(f.path):
            key = identify(os.path.basename(f.path))
            if key:
                lib[key[0], key[2]].append((key[1], f))
    return lib


def library_match(path, lib):
    """Library file for the same episode/movie, or None when missing or ambiguous."""
    key = identify(os.path.basename(path)) or identify(os.path.basename(os.path.dirname(path)))
    if not key:
        return None
    title, year, episode = key
    hits = [(y, f) for y, f in lib.get((title, episode), []) if year is None or y is None or y == year]
    return hits[0][1] if len({y for y, _ in hits}) == 1 else None


def same_content(a, b, full):
    if full:
        return filecmp.cmp(a.path, b.path, shallow=False)
    with open(a.path, "rb") as x, open(b.path, "rb") as y:
        for i in range(33):  # evenly spaced, first and last block included
            offset = max(0, a.size - (1 << 18)) * i // 32
            x.seek(offset)
            y.seek(offset)
            if x.read(1 << 18) != y.read(1 << 18):
                return False
    return True


def find_identical(files, busy, full):
    """[(kept file, [duplicates])] for identical videos on different inodes."""
    by_size = collections.defaultdict(list)
    for f in files:
        if is_video(f.path) and f.size >= 1 << 20 and nfc(f.path) not in busy:
            by_size[f.dev, f.size].append(f)
    out = []
    for group in by_size.values():
        # Keep the torrent's inode: qBittorrent has verified those bytes.
        group.sort(key=lambda f: ("/torrents/" not in f.path, -f.nlink, f.path))
        while group:
            keep, rest = group[0], group[1:]
            others = [f for f in rest if f.ino != keep.ino]
            same_ino = {}
            for f in others:
                if f.ino not in same_ino:
                    same_ino[f.ino] = same_content(keep, f, full)
            dupes = [f for f in others if same_ino[f.ino]]
            if dupes:
                out.append((keep, dupes))
            group = [f for f in others if not same_ino[f.ino]]
    return out


def unchanged(f):
    s = os.stat(f.path)
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime) == (f.dev, f.ino, f.size, f.mtime)


def relink(keep, dupe):
    if not (unchanged(keep) and unchanged(dupe)):
        print(f"  SKIP changed since scan: {dupe.path}")
        return
    tmp = dupe.path + ".relink-tmp"
    os.link(keep.path, tmp)
    try:
        os.replace(tmp, dupe.path)  # atomic: the path always exists
    except OSError:
        os.unlink(tmp)
        raise
    print(f"  LINKED {dupe.path}")


def find_orphans(files, torrents):
    owned = set().union(*(t["paths"] for t in torrents))
    # Also protect everything below a torrent's own folder.
    roots = {nfc(t[k]) for t in torrents for k in ("root_path", "content_path") if t.get(k)}
    roots -= {nfc(t["save_path"]).rstrip("/") for t in torrents}
    out = []
    for f in files:
        p = nfc(f.path)
        parents = p.split("/")
        if p in owned or any("/".join(parents[:i]) in roots for i in range(2, len(parents) + 1)):
            continue
        if p.endswith((".parts", ".!qB")) or time.time() - f.mtime < MIN_AGE:
            continue
        out.append(f)
    return out


def find_executables(files, torrents):
    """[(file, its torrent or None, safe to delete)]"""
    in_qbit = {p: t for t in torrents for p in t["paths"]}
    out = []
    for f in files:
        if f.path.lower().endswith(EXECUTABLE):
            t = in_qbit.get(nfc(f.path))
            out.append((f, t, not (t and any(is_video(p) for p in t["paths"]))))
    return out


def report_executables(found, apply):
    print(f"\n== 6. EXECUTABLES, likely malware, never open: {len(found)} files, {gb(unique_bytes(f for f, _, _ in found))}")
    for f, t, safe in found:
        note = "" if safe else "  SKIP: torrent also holds video, check by hand"
        print(f"  {gb(f.size)}  {'qBittorrent: ' + t['state'] if t else 'not in qBittorrent'}  {f.path}{note}")
    if not apply:
        return
    hashes = {t["hash"] for _, t, safe in found if t and safe}
    if hashes:
        data = urllib.parse.urlencode({"hashes": "|".join(hashes), "deleteFiles": "true"}).encode()
        urllib.request.urlopen(f"{API}/torrents/delete", data=data, timeout=30).close()
        for _ in range(20):  # qBittorrent deletes in the background
            if not any(os.path.exists(f.path) for f, t, safe in found if t and safe):
                break
            time.sleep(0.5)
    for f, t, safe in found:
        if safe and not t and unchanged(f):
            os.unlink(f.path)
        if safe:
            print(f"  {'STILL ON DISK' if os.path.exists(f.path) else 'DELETED'}  {f.path}")


def unique_bytes(files):
    return sum({(f.dev, f.ino): f.size for f in files}.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", choices=("relink", "delete", "exe"))
    ap.add_argument("--root", default="/arr")
    args = ap.parse_args()

    torrents = load_torrents()
    tfiles, media = scan(f"{args.root}/torrents"), scan(f"{args.root}/media")
    if not media:
        sys.exit("library is empty: refusing to continue")
    lib = build_library(media)
    by_path = {nfc(f.path): f for f in tfiles}
    media_inos = {f.ino for f in media}
    print(f"MODE: {'APPLY ' + args.apply if args.apply else 'DRY-RUN, nothing is changed'}\n")

    if args.apply == "exe":
        report_executables(find_executables(tfiles + media, torrents), apply=True)
        return

    if args.apply != "delete":
        busy = set().union(*(t["paths"] for t in torrents if t["progress"] < 1))
        identical = find_identical(tfiles + media, busy, full=args.apply == "relink")
        print(f"== 1. IDENTICAL COPIES, worth relinking: {gb(sum(unique_bytes(d) for _, d in identical))}")
        for keep, dupes in identical:
            print(f"  keep {keep.path}")
            for d in dupes:
                if args.apply:
                    relink(keep, d)
                else:
                    print(f"    -> {d.path}")

    if args.apply == "relink":
        return

    orphans = find_orphans(tfiles, torrents)
    unlinked = [f for f in orphans if is_video(f.path) and f.nlink == 1]
    pairs = [(f, library_match(f.path, lib)) for f in unlinked]
    deletable = [(f, m) for f, m in pairs if m]
    print(f"\n== 2. NOT IN QBITTORRENT, library has it, worth deleting: {gb(unique_bytes(f for f, _ in deletable))}")
    for f, m in deletable:
        print(f"  {gb(f.size)}  {f.path}\n      library: {m.path} ({gb(m.size)})")
        if args.apply:
            if unchanged(f) and os.path.exists(m.path):
                os.unlink(f.path)
                print("      DELETED")
            else:
                print("      SKIP changed since scan")
    if args.apply:
        return

    review = [f for f, m in pairs if not m]
    print(f"\n== 3. NOT IN QBITTORRENT, no library match, maybe the only copy, check by hand: {gb(unique_bytes(review))}")
    for f in review:
        print(f"  {gb(f.size)}  {f.path}")

    rows = []
    for t in torrents:
        files = [by_path[p] for p in t["paths"] if p in by_path]
        links = collections.Counter(f.ino for f in files)
        # Bytes freed by removing this torrent: every link is inside it.
        freed = unique_bytes(f for f in files if links[f.ino] == f.nlink)
        alone = [f for f in files if is_video(f.path) and f.ino not in media_inos and f.size > 50e6]
        if alone and t["progress"] == 1:
            rows.append((freed, sum(bool(library_match(f.path, lib)) for f in alone), len(alone), t))
    rows.sort(key=lambda r: -r[0])
    print(f"\n== 4. IN QBITTORRENT, not linked to the library: {gb(sum(r[0] for r in rows))} in {len(rows)} torrents")
    print("  Report only. Remove in qBittorrent if you no longer want to seed.")
    totals = collections.Counter()
    for freed, found, count, t in rows:
        seeded = t["seeding_time"] / 86400
        verdict = ("CHECK-BY-HAND" if found < count else
                   "CANDIDATE" if t["ratio"] >= OK_RATIO and seeded >= OK_DAYS else "KEEP-SEEDING")
        totals[verdict] += freed
        print(f"  {verdict:<13} {gb(freed):>10}  ratio {t['ratio']:6.2f}  {seeded:4.0f}d  "
              f"{'private' if t.get('private') else 'public ':7}  lib {found}/{count}  {t['name']}")
    for verdict, size in totals.items():
        print(f"  total {verdict}: {gb(size)}")

    missing = sum(p not in by_path for t in torrents if t["progress"] == 1 for p in t["paths"])
    dupes = {k: v for k, v in lib.items() if len({f.ino for _, f in v}) > 1 and len({y for y, _ in v}) == 1}
    print(f"\n== 5. SAME EPISODE/MOVIE TWICE IN THE LIBRARY: {len(dupes)}")
    for files in dupes.values():
        for _, f in files:
            print(f"  {gb(f.size)}  {f.path}")
    report_executables(find_executables(tfiles + media, torrents), apply=False)
    print(f"\nTorrent files listed by qBittorrent but absent on disk: {missing}")


if __name__ == "__main__":
    main()
