import datetime as dt
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sd_mover as m  # noqa: E402


def make(path, data=b"x", when=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if when:
        ts = dt.datetime(*when).timestamp()
        os.utime(path, (ts, ts))
    return path


def opts(src, dest, **kw):
    return m.TransferOptions(src_root=src, dest_root=dest, **kw)


def test_parse_extensions():
    assert m.parse_extensions(" HIF, .braw;mp4\nR3D  x ") == {".hif", ".braw", ".mp4", ".r3d", ".x"}
    assert m.parse_extensions("") == set()


def test_category_and_scan_skips_hidden_and_system(tmp_path):
    src = tmp_path / "card"
    make(src / "DCIM" / "100CANON" / "IMG_0001.CR3")
    make(src / "DCIM" / "100CANON" / "IMG_0001.JPG")
    make(src / "DCIM" / "100CANON" / "._IMG_0001.JPG")
    make(src / "PRIVATE" / "M4ROOT" / "C0001.MP4")
    make(src / "System Volume Information" / "IndexerVolumeGuid")
    make(src / ".Spotlight-V100" / "store.db")
    o = opts(src, tmp_path / "lib", include=frozenset({"raw", "image", "video", "other"}))
    names = sorted(p.name for p in m.scan_source(o))
    assert names == ["C0001.MP4", "IMG_0001.CR3", "IMG_0001.JPG"]
    o2 = opts(src, tmp_path / "lib", include=frozenset({"raw"}))
    assert [p.name for p in m.scan_source(o2)] == ["IMG_0001.CR3"]


def test_copy_sorts_into_date_folders(tmp_path):
    src, dest = tmp_path / "card", tmp_path / "lib"
    f = make(src / "DCIM" / "A.ARW", b"raw", when=(2026, 3, 7, 10, 0))
    o = opts(src, dest, mode="copy")
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert (s.processed, s.skipped, s.errors) == (1, 0, 0)
    assert (dest / "2026.03.x" / "2026.03.07" / "A.ARW").read_bytes() == b"raw"
    assert f.exists()


def test_move_removes_source_and_leaves_no_partials(tmp_path):
    src, dest = tmp_path / "card", tmp_path / "lib"
    f = make(src / "B.JPG", b"jpg")
    o = opts(src, dest, mode="move", organize=False)
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert s.processed == 1 and not f.exists()
    assert sorted(p.name for p in dest.iterdir()) == ["B.JPG"]


def test_duplicates_skipped_and_conflicts_renamed(tmp_path):
    src, dest = tmp_path / "card", tmp_path / "lib"
    make(src / "same.jpg", b"identical")
    make(src / "clash.jpg", b"new content")
    make(dest / "same.jpg", b"identical")
    make(dest / "clash.jpg", b"old content")
    o = opts(src, dest, mode="copy", organize=False)
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert (s.processed, s.skipped) == (1, 1)
    assert (dest / "clash.jpg").read_bytes() == b"old content"
    assert (dest / "clash (1).jpg").read_bytes() == b"new content"
    # Running again finds the renamed copy and skips both.
    s2 = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert (s2.processed, s2.skipped) == (0, 2)


def test_fingerprint_detects_change_in_tail(tmp_path):
    big = 3 * 1024 * 1024
    a = make(tmp_path / "a.mp4", b"\0" * big)
    b = make(tmp_path / "b.mp4", b"\0" * (big - 1) + b"\1")
    assert not m.files_identical(a, b)
    c = make(tmp_path / "c.mp4", b"\0" * big)
    assert m.files_identical(a, c)


def test_cancel_stops_early(tmp_path):
    src, dest = tmp_path / "card", tmp_path / "lib"
    for i in range(5):
        make(src / f"{i}.jpg", str(i).encode())
    o = opts(src, dest, organize=False)
    ev = threading.Event()
    ev.set()
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None, cancel_event=ev)
    assert s.cancelled and s.processed == 0


def test_validate_paths(tmp_path):
    assert m.validate_paths(tmp_path, tmp_path)
    assert m.validate_paths(tmp_path, tmp_path / "sub")
    assert m.validate_paths(tmp_path / "sub", tmp_path)
    assert m.validate_paths(tmp_path / "a", tmp_path / "b") is None


def test_list_volumes_does_not_crash():
    vols = m.list_volumes()
    assert all(v.path and v.display for v in vols)


def test_move_clears_camera_protect_flag(tmp_path):
    import stat
    src, dest = tmp_path / "card", tmp_path / "lib"
    f = make(src / "PROTECTED.CR3", b"keep me")
    os.chmod(f, stat.S_IREAD)  # what a camera's "Protect image" does
    o = opts(src, dest, mode="move", organize=False)
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert (s.processed, s.errors) == (1, 0)
    assert not f.exists() and (dest / "PROTECTED.CR3").read_bytes() == b"keep me"


def test_check_writable_and_error_text(tmp_path):
    ok, err = m.check_writable(tmp_path)
    assert ok and err is None and not list(tmp_path.iterdir())
    e = OSError(30, "Read-only file system")
    e.errno = 30
    assert m.is_write_protect_error(e)
    assert "LOCK" in m.describe_os_error(e)


def test_pause_waits_then_resumes(tmp_path):
    import time
    src, dest = tmp_path / "card", tmp_path / "lib"
    for i in range(3):
        make(src / f"{i}.jpg", str(i).encode())
    o = opts(src, dest, organize=False)
    pause = threading.Event()
    pause.set()
    result = {}
    t = threading.Thread(target=lambda: result.update(s=m.run_transfer(
        o, m.scan_source(o), log=lambda *_: None, pause_event=pause)))
    t.start()
    time.sleep(0.4)
    assert t.is_alive() and not dest.exists()  # nothing copied while paused
    pause.clear()
    t.join(5)
    assert result["s"].processed == 3


def test_stop_while_paused(tmp_path):
    src, dest = tmp_path / "card", tmp_path / "lib"
    make(src / "a.jpg", b"a")
    o = opts(src, dest, organize=False)
    pause, cancel = threading.Event(), threading.Event()
    pause.set()
    t = threading.Timer(0.3, cancel.set)
    t.start()
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None, cancel_event=cancel, pause_event=pause)
    assert s.cancelled and s.processed == 0


def test_move_deletes_duplicates_only_when_enabled(tmp_path):
    src, dest = tmp_path / "card", tmp_path / "lib"
    dup = make(src / "dup.cr3", b"same bytes")
    make(dest / "dup.cr3", b"same bytes")
    o = opts(src, dest, mode="move", organize=False)
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert dup.exists() and s.duplicates_deleted == 0  # off by default
    o.delete_duplicates = True
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert not dup.exists() and s.duplicates_deleted == 1
    assert (dest / "dup.cr3").read_bytes() == b"same bytes"


def test_delete_duplicates_never_in_copy_mode(tmp_path):
    src, dest = tmp_path / "card", tmp_path / "lib"
    dup = make(src / "dup.cr3", b"same")
    make(dest / "dup.cr3", b"same")
    o = opts(src, dest, mode="copy", organize=False, delete_duplicates=True)
    m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert dup.exists()


def test_duplicate_kept_if_full_compare_differs(tmp_path, monkeypatch):
    src, dest = tmp_path / "card", tmp_path / "lib"
    f = make(src / "x.cr3", b"AAAA")
    make(dest / "x.cr3", b"AAAA")
    monkeypatch.setattr(m, "files_equal_full", lambda a, b: False)
    o = opts(src, dest, mode="move", organize=False, delete_duplicates=True)
    s = m.run_transfer(o, m.scan_source(o), log=lambda *_: None)
    assert f.exists() and s.duplicates_deleted == 0


def test_write_protected_card_switches_to_copy(tmp_path, monkeypatch):
    src, dest = tmp_path / "card", tmp_path / "lib"
    for i in range(4):
        make(src / f"{i}.jpg", str(i).encode())
    calls = []

    def locked(path):
        calls.append(path)
        e = OSError(13, "The media is write protected")
        e.errno = errno.EROFS
        raise e

    import errno

    def no_rename(*a):  # card and library are different drives in real life
        raise OSError("cross-device")
    monkeypatch.setattr(m.os, "rename", no_rename)
    monkeypatch.setattr(m, "remove_source", locked)
    logs = []
    o = opts(src, dest, mode="move", organize=False)
    s = m.run_transfer(o, m.scan_source(o), log=logs.append)
    assert (s.processed, s.errors, s.left_on_card) == (4, 0, 1)
    assert s.write_protected and len(calls) == 1  # stopped trying to delete after the first refusal
    assert len(list(dest.iterdir())) == 4 and len(list(src.iterdir())) == 4
    assert sum("write-protected" in l for l in logs) == 1
