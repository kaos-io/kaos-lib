"""A sibling marker counts only for the folder it was written for: a folder the engineer deleted and re-created is
neither overwritten nor read as a copy."""
import json
import os
import shutil
import time

import pytest

from kaos_lib import datasets
from kaos_lib.errors import DatasetError
from kaos_lib.layouts import local


@pytest.fixture
def lake(fake):
    fake.add_repo("dataset-m1", metadata={"kaos.kind": "dataset"}, files={"a.txt": b"A"})
    fake.add_repo("dataset-m2", metadata={"kaos.kind": "dataset"}, files={"b.txt": b"B"})
    return fake


def _materialize(client, repo, dest):
    return datasets.materialize(datasets.DatasetRef(repo, "latest"), dest, layout="raw", client=client)


def test_stale_marker_next_to_recreated_folder_is_overwritten(lake, client, tmp_path):
    dest = tmp_path / "mine"
    _materialize(client, "dataset-m1", dest)
    shutil.rmtree(dest)
    dest.mkdir()
    (dest / "my_precious.txt").write_text("engineer's own file")
    with pytest.raises(DatasetError, match="not a kaos-lib dataset copy"):
        _materialize(client, "dataset-m2", dest)
    assert (dest / "my_precious.txt").read_text() == "engineer's own file" and not (dest / "b.txt").exists()


def test_a_recreated_folder_is_not_read_as_a_copy(lake, client, tmp_path):
    dest = tmp_path / "mine"
    _materialize(client, "dataset-m1", dest)
    ref = datasets.DatasetRef("dataset-m1", "latest")
    commit = datasets.resolve(ref, client, None)
    assert local.marker_matches(dest, "dataset-m1", commit)
    time.sleep(0.05)       # re-created later: Linux file times move in clock ticks (up to 10 ms), and Linux often
    shutil.rmtree(dest)    # hands the new folder and file the old inodes, so only the time tells them apart
    dest.mkdir()
    (dest / "a.txt").write_bytes(b"A")                  # even with a file of the same name and size
    (dest / "other.txt").write_bytes(b"x")
    assert not local.marker_matches(dest, "dataset-m1", commit)
    with pytest.raises(DatasetError):
        _materialize(client, "dataset-m1", dest)


def test_a_copy_in_a_folder_of_yours_with_a_file_you_added_is_never_replaced(lake, client, tmp_path):
    dest = tmp_path / "mine"
    _materialize(client, "dataset-m1", dest)
    (dest / "extra.txt").write_text("added later")
    assert not local._marker_belongs(dest)
    with pytest.raises(DatasetError, match="not a kaos-lib dataset copy"):
        _materialize(client, "dataset-m2", dest)
    assert (dest / "extra.txt").read_text() == "added later"


def test_reading_a_copy_again_never_takes_a_file_you_added_into_its_record(lake, client, tmp_path):
    dest = tmp_path / "mine"
    _materialize(client, "dataset-m1", dest)
    (dest / "my-notes.txt").write_text("user work")
    _materialize(client, "dataset-m1", dest)                # the same version: reused, and its record written again
    assert "my-notes.txt" not in json.loads(local.marker_file(dest).read_text())["manifest"]
    with pytest.raises(DatasetError, match="not a kaos-lib dataset copy"):
        _materialize(client, "dataset-m2", dest)
    assert (dest / "my-notes.txt").read_text() == "user work"


def test_a_cache_file_added_to_a_cached_copy_may_change_without_a_new_download(lake, client):
    ref = datasets.DatasetRef("dataset-m1", "latest")
    first = datasets.materialize(ref, layout="raw", client=client)
    (first / "train.cache").write_bytes(b"c")
    assert datasets.materialize(ref, layout="raw", client=client) == first    # reused, record written again
    (first / "train.cache").write_bytes(b"a longer cache")
    commit = datasets.resolve(ref, client, None)
    assert local.marker_matches(first, "dataset-m1", commit)
    assert "train.cache" not in json.loads(local.marker_file(first).read_text())["manifest"]


def test_a_marker_next_to_a_folder_that_changed_is_not_a_marker(lake, client, tmp_path):
    dest = tmp_path / "mine"
    _materialize(client, "dataset-m1", dest)
    (dest / "a.txt").write_text("rewritten, longer")
    assert not local._marker_belongs(dest)


def test_a_downloaded_copy_with_an_added_file_is_still_the_copy(lake, client, tmp_path):
    dest = tmp_path / "mine"
    _materialize(client, "dataset-m1", dest)
    commit = datasets.resolve(datasets.DatasetRef("dataset-m1", "latest"), client, None)
    (dest / "extra.cache").write_text("added later")
    assert local.marker_matches(dest, "dataset-m1", commit)              # read again: the copy, no new download
    assert not local._marker_belongs(dest)                               # but never replaced with the file in it
    assert "extra.cache" not in json.loads(local.marker_file(dest).read_text())["manifest"]
    assert local.marker_file(dest).name not in json.loads(local.marker_file(dest).read_text())["manifest"]


def test_the_stamp_lists_every_file_by_its_path_with_its_size(tmp_path):
    folder = tmp_path / "f"
    (folder / "labels" / "val").mkdir(parents=True)
    (folder / "data.yaml").write_bytes(b"abc")
    (folder / "labels" / "val" / "a.txt").write_bytes(b"12345")
    s = local.stamp(folder)
    times = {p: os.lstat(folder / p).st_mtime_ns for p in ("data.yaml", "labels/val/a.txt")}
    assert s["manifest"] == {"data.yaml": [3, times["data.yaml"]], "labels/val/a.txt": [5, times["labels/val/a.txt"]]}
    assert (s["files"], s["bytes"]) == (2, 8) and {"inode", "device"} <= set(s)


def _kept(tmp_path, monkeypatch, record_extra=None, manifest=True):
    root = tmp_path / "staged"
    folder = root / "prepared"
    (folder / "labels" / "val").mkdir(parents=True)
    (folder / "data.yaml").write_bytes(b"abc")
    (folder / "labels" / "val" / "a.txt").write_bytes(b"12345")
    monkeypatch.setenv(local.STAGED_ENV, str(root))
    record = {"repo": "dataset-x", "commit": "c1", "full": True, "layout": "raw", **local.stamp(folder)}
    if not manifest:
        record.pop("manifest")                            # written by kaos-lib 0.5.0rc34 or earlier
    local.staged_marker(folder).write_text(json.dumps({**record, **(record_extra or {})}))
    return folder


def test_a_kept_folder_with_added_files_is_still_found(tmp_path, monkeypatch):
    folder = _kept(tmp_path, monkeypatch)
    (folder / "labels" / "train.cache").write_bytes(b"c")
    (folder / "labels" / "val.cache").write_bytes(b"cc")
    assert local.staged_dir("c1", repo="dataset-x") == folder
    assert local.staged_changed("c1", repo="dataset-x") is None


@pytest.mark.parametrize("change,what", [
    (lambda f: (f / "labels" / "val" / "a.txt").unlink(), "labels/val/a.txt is missing"),
    (lambda f: (f / "data.yaml").write_bytes(b"abcd"), "data.yaml changed"),
])
def test_a_kept_folder_that_lost_or_changed_a_file_is_not_found_and_says_what_changed(tmp_path, monkeypatch,
                                                                                       change, what):
    folder = _kept(tmp_path, monkeypatch)
    change(folder)
    assert local.staged_dir("c1", repo="dataset-x") is None
    assert local.staged_changed("c1", repo="dataset-x") == (folder, what)
    assert local.staged_changed("c2", repo="dataset-x") is None              # another commit: none of its business
    assert local.staged_changed("c1", repo="dataset-y") is None
    assert local.staged_changed("c1", repo="dataset-x", owner="a") is None


def test_an_old_record_without_a_list_of_files_is_judged_exactly_as_before(tmp_path, monkeypatch):
    folder = _kept(tmp_path, monkeypatch, manifest=False)
    assert local.staged_dir("c1", repo="dataset-x") == folder
    (folder / "labels" / "train.cache").write_bytes(b"c")
    assert local.staged_dir("c1", repo="dataset-x") is None


def test_a_kept_folder_deleted_and_made_again_with_the_same_files_is_not_found(tmp_path, monkeypatch):
    folder = _kept(tmp_path, monkeypatch)
    holder = tmp_path / "holder"                          # keeps the old inode taken, so the new folder gets another
    folder.rename(holder)
    shutil.copytree(holder, folder)
    assert local.staged_dir("c1", repo="dataset-x") is None
    assert local.staged_changed("c1", repo="dataset-x") == (folder, "the folder was deleted and made again")


def test_a_kept_folder_that_is_gone_while_its_record_stays_is_said_to_be_gone(tmp_path, monkeypatch):
    folder = _kept(tmp_path, monkeypatch)
    shutil.rmtree(folder)
    assert local.staged_marker(folder).is_file()
    assert local.staged_dir("c1", repo="dataset-x") is None
    assert local.staged_changed("c1", repo="dataset-x") == (folder, "the folder is gone")
    assert local.staged_changed("c2", repo="dataset-x") is None


@pytest.mark.parametrize("bad", ["../outside.txt", "/etc/hosts"])
def test_a_record_listing_a_path_outside_its_folder_is_not_read(tmp_path, monkeypatch, bad):
    folder = _kept(tmp_path, monkeypatch)
    record = json.loads(local.staged_marker(folder).read_text())
    record["manifest"][bad] = [1, 0]
    local.staged_marker(folder).write_text(json.dumps(record))
    assert local.staged_dir("c1", repo="dataset-x") is None
    assert local.staged_changed("c1", repo="dataset-x") == (folder, "its record could not be read")


def test_a_folder_made_again_with_the_same_inode_is_told_apart_by_the_times_of_its_files(tmp_path, monkeypatch):
    """Linux often gives a re-created folder the inode of the deleted one: same inode, device, names and sizes."""
    folder = _kept(tmp_path, monkeypatch)
    record = json.loads(local.staged_marker(folder).read_text())
    record["manifest"] = {p: [size, mtime - 1_000_000] for p, (size, mtime) in record["manifest"].items()}
    local.staged_marker(folder).write_text(json.dumps(record))      # as if written for the folder deleted before
    assert local.staged_dir("c1", repo="dataset-x") is None
    assert local.staged_changed("c1", repo="dataset-x") == (folder, "data.yaml changed")


def test_a_file_rewritten_with_the_same_size_is_a_change(tmp_path, monkeypatch):
    folder = _kept(tmp_path, monkeypatch)
    before = os.lstat(folder / "data.yaml").st_mtime_ns
    (folder / "data.yaml").write_bytes(b"xyz")
    os.utime(folder / "data.yaml", ns=(before + 5_000_000, before + 5_000_000))
    assert local.staged_dir("c1", repo="dataset-x") is None
    assert local.staged_changed("c1", repo="dataset-x") == (folder, "data.yaml changed")


def test_a_record_with_sizes_only_is_judged_like_one_without_a_list(tmp_path, monkeypatch):
    folder = _kept(tmp_path, monkeypatch)
    record = json.loads(local.staged_marker(folder).read_text())
    record["manifest"] = {p: size for p, (size, _) in record["manifest"].items()}   # never released (sizes only)
    local.staged_marker(folder).write_text(json.dumps(record))
    assert local.staged_dir("c1", repo="dataset-x") == folder
    (folder / "labels" / "train.cache").write_bytes(b"c")
    assert local.staged_dir("c1", repo="dataset-x") is None
    assert local.staged_changed("c1", repo="dataset-x") == (folder, "its files changed")


def test_a_reused_copy_takes_in_only_the_entry_file_its_hook_rewrote(tmp_path):
    folder = tmp_path / "copy"
    folder.mkdir()
    (folder / "data.yaml").write_text("path: x\n")
    (folder / "a.txt").write_text("a")
    local.marker_file(folder).write_text(json.dumps({"repo": "r", "commit": "c", **local.stamp(folder)}))
    later = os.lstat(folder / "a.txt").st_mtime_ns + 7_000_000
    (folder / "data.yaml").write_text("path: /abs/copy\n")             # the hook's rewrite
    os.utime(folder / "data.yaml", ns=(later, later))
    os.utime(folder / "a.txt", ns=(later, later))                       # anything else that changed
    (folder / "user.txt").write_text("u")
    local.restamp(folder, entry=folder / "data.yaml")
    listed = json.loads(local.marker_file(folder).read_text())["manifest"]
    assert set(listed) == {"data.yaml", "a.txt"}
    assert listed["data.yaml"] == [os.lstat(folder / "data.yaml").st_size, later]
    assert listed["a.txt"][1] != later and not local.marker_matches(folder, "r", "c")


def test_a_platform_record_is_never_said_to_have_changed(tmp_path, monkeypatch):
    folder = _kept(tmp_path, monkeypatch)
    local.staged_marker(folder).write_text(json.dumps({"repo": "dataset-x", "commit": "c1", "full": True}))
    (folder / "data.yaml").unlink()
    assert local.staged_changed("c1", repo="dataset-x") is None


def test_staged_marker_of_kaos_lib_is_bound_to_its_folder_but_the_platform_s_is_not(tmp_path, monkeypatch):
    root = tmp_path / "staged"
    mine = root / "clean"
    mine.mkdir(parents=True)
    (mine / "f").write_bytes(b"1")
    monkeypatch.setenv(local.STAGED_ENV, str(root))
    record = {"repo": "dataset-x", "commit": "c1", "full": True}
    local.staged_marker(mine).write_text(json.dumps({**record, **local.stamp(mine)}))      # a local run's
    assert local.staged_dir("c1", repo="dataset-x") == mine
    shutil.rmtree(mine)
    mine.mkdir()
    (mine / "g").write_bytes(b"22")                       # re-created by the engineer
    assert local.staged_dir("c1", repo="dataset-x") is None
    local.staged_marker(mine).write_text(json.dumps(record))                              # the platform's: no stamp
    assert local.staged_dir("c1", repo="dataset-x") == mine
