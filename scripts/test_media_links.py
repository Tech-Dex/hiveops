"""Run: python3 scripts/test_media_links.py"""
import os
import tempfile

import media_links as m


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    os.utime(path, (1, 1))


with tempfile.TemporaryDirectory() as root:
    a, b = b"a" * (1 << 20), b"b" * (1 << 20)
    tor, med = f"{root}/torrents/tv", f"{root}/media/tv/Show (2020)"
    write(f"{tor}/Show.S01E01.mkv", a)
    write(f"{med}/Show (2020) - S01E01.mkv", a)
    write(f"{med}/Show (2020) - S01E02.mkv", b)  # same size, other content
    write(f"{tor}/Show.S01E02.mkv", a[:-1])
    write(f"{tor}/Other.S01E01.mkv", b"c")
    write(f"{tor}/Pack/extra.mkv", b"d")  # below a torrent's folder
    files = m.scan(root)

    assert not m.find_identical(files, {f"{tor}/Show.S01E01.mkv"}, True)  # still downloading
    assert m.find_identical(files, set(), False) == m.find_identical(files, set(), True)
    [(keep, [dupe])] = m.find_identical(files, set(), True)
    assert "/torrents/" in keep.path and dupe.path.endswith("S01E01.mkv")
    m.relink(keep, dupe)
    assert os.path.samefile(keep.path, dupe.path)
    assert not m.find_identical(m.scan(root), set(), True)

    torrent = {"paths": {f"{tor}/Show.S01E01.mkv"}, "save_path": tor, "root_path": f"{tor}/Pack",
               "content_path": f"{tor}/Pack"}
    orphans = {os.path.basename(f.path) for f in m.find_orphans(m.scan(f"{root}/torrents"), [torrent])}
    assert orphans == {"Show.S01E02.mkv", "Other.S01E01.mkv"}

    lib = m.build_library(m.scan(f"{root}/media"))
    assert m.library_match("/x/Show.S01E02.1080p.mkv", lib)
    assert m.library_match("/x/Show.2020.S01E02.mkv", lib)
    assert not m.library_match("/x/Show.2005.S01E02.mkv", lib)  # other year
    assert not m.library_match("/x/Show.S01E03.mkv", lib)
    assert not m.library_match("/x/Show.US.S01E02.mkv", lib)
    assert not m.library_match("/x/Show.S01E01E02.mkv", lib)

exe = [m.File(f"/t/{n}.exe", 1, i, 1, 1, 1) for i, n in enumerate(("alone", "mixed", "loose"))]
owners = [{"paths": {"/t/alone.exe"}}, {"paths": {"/t/mixed.exe", "/t/real.mkv"}}]
assert [(bool(t), safe) for _, t, safe in m.find_executables(exe, owners)] == [(True, True), (True, False), (False, True)]
assert m.identify("Blade.Runner.2049.2017.1080p.mkv") == ("blade runner 2049", 2017, None)
print("ok")
