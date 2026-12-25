"""A run with a run disk ($KAOS_RUN_DISK): step folders, the shared dataset cache and the full-disk message.

Every folder is under ``tmp_path``: the disk, the cache and what stands for the machine's working folder."""
import errno
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import time

import pytest

import kaos_lib
from kaos_lib import checkpoint, datasets, lock, rundisk, step
from kaos_lib.errors import RunDiskFull, StepError
from kaos_lib.layouts import local

FIXTURES = pathlib.Path(__file__).with_name("contract_fixtures")
FULL = "run disk full: %s (600Gi) has no space left. Start the run again with a larger run disk."


@pytest.fixture(autouse=True)
def one_step_per_test(tmp_path, monkeypatch):
    monkeypatch.setattr(step, "WORK", str(tmp_path / "work"))
    monkeypatch.setattr(step, "RESULT_FILE", str(tmp_path / "work" / "output" / "kaos-result.json"))
    monkeypatch.setattr(sys, "exit", sys.exit)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    yield
    step.stop()


@pytest.fixture
def disk(tmp_path, monkeypatch):
    """The gate is on, and the cache is on the disk, as the engine sets it."""
    folder = tmp_path / "disk"
    folder.mkdir()
    monkeypatch.setenv("KAOS_RUN_DISK", str(folder))
    monkeypatch.setenv("KAOS_RUN_DISK_SIZE", "600Gi")
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(folder / "cache"))
    return folder


@pytest.fixture
def umask():
    """The usual umask of a container: without the library's own modes a folder is 0755 and a file 0644."""
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture
def raw(fake):
    return fake.add_repo("dataset-raw-images", metadata={"kaos.kind": "dataset"},
                         files={"a/1.bin": b"one", "b/2.bin": b"two"})


def context(name="prepare", commit="1" * 64, produces=("images",)):
    data = json.loads((FIXTURES / "context-no-upstream.json").read_text())
    data["step"] = name
    data["ledger"]["reads"][0]["commit"] = commit
    data["produces"] = [{"name": p, "type": "artifact", "repo": "outputs-hera-demo"} for p in produces]
    return data


def begin(monkeypatch, client=None, **changes):
    step.stop()                                       # the next step of the run is another process
    monkeypatch.setenv(step.ENV, lock.wire(context(**changes)))
    monkeypatch.setattr(step, "_connect", lambda: client)
    return step.start()


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def opened(root):
    """Every folder and file at and below ``root`` has the modes of the run disk. The kernel drops the set-group-id
    bit when the folder's group is not one of the user's, so only the other bits are compared here."""
    found = [root, *root.rglob("*")]
    return all(mode(p) & 0o777 == (0o775 if p.is_dir() else 0o664) for p in found)


# ----------------------------------------------------------------------------------------------------- the gate
@pytest.mark.parametrize("value", [None, "", "missing"])
def test_without_a_run_disk_the_step_folders_are_where_they_were(tmp_path, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("KAOS_RUN_DISK", value and str(tmp_path / value))
    assert rundisk.run_disk() is None and rundisk.step_root("prepare") is None
    assert not rundisk.on_disk(tmp_path)
    begin(monkeypatch)
    assert step.output("images") == tmp_path / "work" / "kaos" / "outputs" / "images"
    assert step.workdir() == tmp_path / "work" / "kaos" / "scratch"
    assert not (tmp_path / "missing").exists()


def test_without_a_run_disk_a_step_starts_where_no_cache_folder_can_be_found(monkeypatch):
    """A container user with no home: only a step that downloads needs the cache."""
    def home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("KUBECORE_CACHE_DIR")
    monkeypatch.setattr(pathlib.Path, "home", home)
    assert begin(monkeypatch).step == "prepare"


def test_a_file_is_not_a_run_disk(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "file"))
    assert rundisk.run_disk() is None


def test_the_size_is_empty_when_it_is_not_known(disk, monkeypatch):
    assert rundisk.size_label() == "600Gi"
    monkeypatch.delenv("KAOS_RUN_DISK_SIZE")
    assert rundisk.size_label() == ""


def test_on_disk_is_decided_by_where_the_path_really_is(disk, tmp_path):
    assert rundisk.on_disk(disk) and rundisk.on_disk(disk / "cache" / "not-there-yet")
    assert not rundisk.on_disk(tmp_path / "disk-2") and not rundisk.on_disk(disk / ".." / "work")
    (tmp_path / "away").mkdir()
    (disk / "link").symlink_to(tmp_path / "away")
    assert not rundisk.on_disk(disk / "link" / "x")


# ------------------------------------------------------------------------------------------------- step folders
def test_the_step_folders_are_on_the_disk_under_the_steps_name(disk, monkeypatch, tmp_path, umask):
    begin(monkeypatch)
    assert step.output("images") == disk / "steps" / "prepare" / "outputs" / "images"
    assert step.workdir() == disk / "steps" / "prepare" / "scratch"
    assert opened(disk / "steps")
    assert not (tmp_path / "work").exists()


def test_two_steps_do_not_share_an_output_folder_and_neither_empties_the_others(disk, monkeypatch):
    begin(monkeypatch, name="a")
    first = step.output("images")
    (first / "1.bin").write_bytes(b"one")
    begin(monkeypatch, name="b")
    second = step.output("images")
    step.workdir()
    assert first != second and not list(second.iterdir())
    assert (first / "1.bin").read_bytes() == b"one"


def test_a_second_attempt_of_a_step_starts_with_an_empty_folder(disk, monkeypatch):
    begin(monkeypatch)
    (step.output("images") / "old.bin").write_bytes(b"old")
    begin(monkeypatch)
    assert not list(step.output("images").iterdir())


def test_a_writable_input_is_copied_to_the_steps_folder_on_the_disk(disk, monkeypatch, fake, raw, umask):
    begin(monkeypatch, fake.client(), commit=raw)
    copy = step.input("raw", writable=True)
    assert copy == disk / "steps" / "prepare" / "inputs" / "raw"
    (copy / "a" / "1.bin").write_bytes(b"changed")
    assert (step.input("raw") / "a" / "1.bin").read_bytes() == b"one"
    assert opened(disk / "steps")


def test_a_local_run_keeps_its_own_work_folder(disk, monkeypatch, tmp_path):
    monkeypatch.setenv(step.LOCAL_WORK_ENV, str(tmp_path / "local"))
    begin(monkeypatch)
    assert step.output("images") == tmp_path / "local" / "kaos" / "outputs" / "images"
    assert step.workdir() == tmp_path / "local" / "kaos" / "scratch"


@pytest.mark.parametrize("name", ["", ".", "..", "../other", "a/b"])
def test_a_step_name_that_is_not_one_folder_is_refused(disk, name):
    with pytest.raises(StepError, match="is not a folder name"):
        rundisk.step_root(name)


def test_a_step_folder_that_is_a_link_is_refused_and_nothing_is_emptied(disk, monkeypatch):
    kept = disk / "steps" / "a" / "outputs" / "images"
    kept.mkdir(parents=True)
    (kept / "1.bin").write_bytes(b"one")
    (disk / "steps" / "b").symlink_to(disk / "steps" / "a")
    begin(monkeypatch, name="b")
    with pytest.raises(StepError, match="is a link"):
        step.output("images")
    assert (kept / "1.bin").read_bytes() == b"one"


@pytest.mark.parametrize("kind", ["outputs", "scratch", "inputs"])
def test_a_link_out_of_the_steps_folder_is_refused_and_nothing_is_emptied(disk, monkeypatch, fake, raw, kind):
    kept = disk / "steps" / "a" / kind / {"outputs": "images", "inputs": "raw", "scratch": ""}[kind] / "1.bin"
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"one")
    (disk / "steps" / "b").mkdir()
    (disk / "steps" / "b" / kind).symlink_to(disk / "steps" / "a" / kind)
    begin(monkeypatch, fake.client(), name="b", commit=raw)
    with pytest.raises(StepError, match="outside the step's own folder"):
        {"outputs": lambda: step.output("images"), "scratch": step.workdir,
         "inputs": lambda: step.input("raw", writable=True)}[kind]()
    assert kept.read_bytes() == b"one"


@pytest.mark.parametrize("gate", [False, True])
def test_the_result_file_and_the_output_dir_do_not_move(tmp_path, monkeypatch, gate):
    out = tmp_path / "machine-output"
    monkeypatch.setenv("KAOS_OUTPUT_DIR", str(out))
    if gate:
        (tmp_path / "disk").mkdir()
        monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "disk"))
    begin(monkeypatch, produces=())
    assert checkpoint.output_dir() == out
    step.result()
    assert (tmp_path / "work" / "output" / "kaos-result.json").is_file()


# ---------------------------------------------------------------------------------------------------- the cache
def another_device(folder):
    marker = local.marker_file(folder)
    record = json.loads(marker.read_text())
    marker.write_text(json.dumps({**record, "device": record["device"] + 1}))


@pytest.mark.parametrize("listed", [True, False])      # False: a record without the list of files (an old kaos-lib)
def test_a_cached_copy_is_found_when_the_disk_has_another_device_number(disk, fake, raw, listed):
    ref = datasets.DatasetRef("dataset-raw-images", "latest")
    folder = datasets.materialize(ref, layout="raw", client=fake.client())
    another_device(folder)
    if not listed:
        record = json.loads(local.marker_file(folder).read_text())
        del record["manifest"]
        local.marker_file(folder).write_text(json.dumps(record))
    assert local.marker_matches(folder, "dataset-raw-images", raw)
    (folder / "a" / "1.bin").write_bytes(b"longer than it was")          # sizes and times still count
    assert not local.marker_matches(folder, "dataset-raw-images", raw)


def test_another_inode_is_another_folder_on_the_disk_too(disk, fake, raw):
    folder = datasets.materialize(datasets.DatasetRef("dataset-raw-images", "latest"), layout="raw",
                                  client=fake.client())
    record = json.loads(local.marker_file(folder).read_text())
    local.marker_file(folder).write_text(json.dumps({**record, "inode": record["inode"] + 1}))
    assert not local.marker_matches(folder, "dataset-raw-images", raw)


@pytest.mark.parametrize("gate", [False, True])
def test_outside_the_disk_another_device_number_is_another_folder(tmp_path, monkeypatch, fake, raw, gate):
    if gate:
        (tmp_path / "disk").mkdir()
        monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "disk"))
    folder = datasets.materialize(datasets.DatasetRef("dataset-raw-images", "latest"), layout="raw",
                                  client=fake.client())
    assert local.marker_matches(folder, "dataset-raw-images", raw)
    another_device(folder)
    assert not local.marker_matches(folder, "dataset-raw-images", raw)


def test_a_copy_on_the_disk_is_open_to_the_group_with_its_marker_and_its_parents(disk, fake, raw, umask):
    datasets.materialize(datasets.DatasetRef("dataset-raw-images", "latest"), layout="raw", client=fake.client())
    assert (disk / "cache" / "dataset-raw-images" / raw / "a" / "1.bin").is_file()
    assert opened(disk / "cache")


def test_the_file_a_layout_writes_into_the_copy_is_open_to_the_group_too(disk, fake, dataset_dir, umask):
    files = {p.relative_to(dataset_dir).as_posix(): p.read_bytes() for p in dataset_dir.rglob("*") if p.is_file()}
    fake.add_repo("dataset-y", metadata={"kaos.kind": "dataset", "kaos.template": "yolo"}, files=files)
    ref = datasets.DatasetRef("dataset-y", "latest")
    entry = datasets.materialize(ref, layout="yolo", client=fake.client())
    assert entry.name == "data.yaml" and opened(disk / "cache")
    entry.write_text("path: elsewhere\n")                                 # the hook writes it again on a reused copy
    local.restamp(entry.parent, entry=entry)
    datasets.materialize(ref, layout="yolo", client=fake.client())
    assert opened(disk / "cache")


def test_a_reused_copy_is_not_opened_again(disk, fake, raw, monkeypatch):
    """The copy may belong to another user, who alone may change a mode: a step that reuses it changes none."""
    ref = datasets.DatasetRef("dataset-raw-images", "latest")
    folder = datasets.materialize(ref, layout="raw", client=fake.client())
    (folder / "added.cache").write_bytes(b"x")
    (folder / "added.cache").chmod(0o600)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: pytest.fail("changed a mode"))
    assert datasets.materialize(ref, layout="raw", client=fake.client()) == folder


def test_outside_the_disk_the_modes_are_what_they_were(tmp_path, monkeypatch, fake, raw, umask):
    folder = datasets.materialize(datasets.DatasetRef("dataset-raw-images", "latest"), layout="raw",
                                  client=fake.client())
    assert mode(folder) == 0o700 and mode(folder / "a") == 0o755 and mode(folder / "a" / "1.bin") == 0o644
    assert mode(folder.parent) == 0o755 and mode(local.marker_file(folder)) == 0o644


def test_opening_a_tree_leaves_what_a_link_points_to(disk, tmp_path):
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x")
    outside.chmod(0o600)
    tree = disk / "tree"
    tree.mkdir()
    (tree / "link").symlink_to(outside)
    rundisk.open_to_group(tree)
    rundisk.open_to_group(outside)                                        # not on the disk: left as it is
    assert mode(outside) == 0o600 and mode(tree) & 0o777 == 0o775


# ---------------------------------------------------------------------------------------------------- the sweep
def aged(tree, seconds):
    """Everything in ``tree`` was last changed ``seconds`` ago."""
    then = time.time() - seconds
    for path in [*tree.rglob("*"), tree]:
        os.utime(path, (then, then))


def half_written(cache, age=660):
    """The two depths a download can be cut at: a dataset of the project, and one another project shares."""
    parts = [cache / "dataset-raw-images" / "c1.part-abc", cache / "team" / "dataset-x" / "c2.part-def"]
    for part in parts:
        rundisk.make_dirs(part / "a")                                    # as the download makes them
        (part / "a" / "1.bin").write_bytes(b"half")
        aged(part, age)
    return parts


def test_a_half_written_copy_is_removed_when_a_step_starts_and_a_finished_one_stays(disk, monkeypatch, fake, raw):
    folder = datasets.materialize(datasets.DatasetRef("dataset-raw-images", "latest"), layout="raw",
                                  client=fake.client())
    own = folder / "mine.part-1"                                          # a folder inside a finished copy
    own.mkdir()
    aged(folder.parent, 660)
    record = json.loads(local.marker_file(folder).read_text())            # the aging changed the files' times
    local.marker_file(folder).write_text(json.dumps({**record, **local.stamp(folder)}))
    parts = half_written(disk / "cache")
    begin(monkeypatch, fake.client())
    assert not any(p.exists() for p in parts)
    assert own.is_dir() and local.marker_matches(folder, "dataset-raw-images", raw)


@pytest.mark.parametrize("newest", ["a/deep/1.bin", "a/deep", "."])
def test_a_download_that_is_still_running_is_kept(disk, newest):
    """Another process of the step, or another step's pod, may be writing it: anything in it changed just now."""
    part = disk / "cache" / "dataset-raw-images" / "c1.part-abc"
    (part / "a" / "deep").mkdir(parents=True)
    (part / "a" / "deep" / "1.bin").write_bytes(b"half")
    now = time.time()
    aged(part, 3600)
    os.utime(part / newest, (now, now))
    rundisk.sweep_parts(disk / "cache", now=now + rundisk.STALE_PART_SECONDS - 1)
    assert (part / "a" / "deep" / "1.bin").is_file()
    rundisk.sweep_parts(disk / "cache", now=now + 660)
    assert not part.exists() and part.parent.is_dir()


@pytest.mark.parametrize("gate", [True, False])
def test_a_running_download_on_the_disk_can_be_removed_by_the_group(tmp_path, monkeypatch, fake, umask, gate):
    """A step killed in the middle leaves its half copy as it is then: the next step, another user, removes it only
    when every folder in it is group-writable already."""
    fake.add_repo("dataset-deep", metadata={"kaos.kind": "dataset"},
                  files={"a/b/c/1.bin": b"one", "a/b/2.bin": b"two", "d/3.bin": b"three"})
    (tmp_path / "disk").mkdir()
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(tmp_path / "disk" / "cache"))
    if gate:
        monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "disk"))
    real, seen = local.download_prefixes, {}

    def download(client, repo, commit, prefixes, dest, *args):
        seen["empty"] = mode(dest) & 0o777
        count = real(client, repo, commit, prefixes, dest, *args)
        seen["below"] = {mode(p) & 0o777 for p in dest.rglob("*") if p.is_dir()}
        return count

    monkeypatch.setattr(local, "download_prefixes", download)
    datasets.materialize(datasets.DatasetRef("dataset-deep", "latest"), layout="raw", client=fake.client())
    assert seen == ({"empty": 0o775, "below": {0o775}} if gate else {"empty": 0o700, "below": {0o755}})


@pytest.mark.skipif(os.geteuid() == 0, reason="root can remove everything")
@pytest.mark.parametrize("closed", [0o000, 0o500])      # cannot be read; can be read and not emptied
def test_a_half_copy_that_cannot_be_removed_is_skipped_and_the_step_starts(disk, monkeypatch, closed):
    stuck, other = half_written(disk / "cache")
    (stuck / "a").chmod(closed)
    try:
        begin(monkeypatch)
        assert stuck.is_dir() and not other.exists()
    finally:
        (stuck / "a").chmod(0o700)


def test_a_download_that_ends_while_it_is_looked_at_is_kept(disk, monkeypatch):
    part = half_written(disk / "cache")[0]
    real = os.lstat

    def gone(path, *args, **kwargs):
        if str(path).endswith("1.bin"):
            raise FileNotFoundError(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", gone)
    rundisk.sweep_parts(disk / "cache")
    monkeypatch.undo()
    assert part.is_dir()


def test_the_sweep_does_not_follow_a_link(disk, tmp_path, monkeypatch):
    part = tmp_path / "away" / "c1.part-abc"
    part.mkdir(parents=True)
    aged(part, 660)
    (disk / "cache").mkdir()
    (disk / "cache" / "repo").symlink_to(tmp_path / "away")
    begin(monkeypatch)
    assert part.is_dir()


@pytest.mark.parametrize("gate", [False, True])
def test_a_cache_that_is_not_on_a_run_disk_is_never_swept(tmp_path, monkeypatch, gate):
    if gate:                                   # another process of this machine may be downloading into it
        (tmp_path / "disk").mkdir()
        monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "disk"))
    parts = half_written(tmp_path / "cache")
    begin(monkeypatch)
    assert all((p / "a" / "1.bin").is_file() for p in parts)


# ----------------------------------------------------------------------------------------------- the disk is full
def no_space(*names):
    exc = OSError(errno.ENOSPC, "No space left on device", *map(str, names[:1]))
    if len(names) > 1:
        exc.filename2 = str(names[1])
    return exc


@pytest.fixture
def free(monkeypatch):
    """Sets how much space the run disk has left."""
    def left(count):
        monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(10 ** 12, 10 ** 12 - count, count))
    left(10 ** 11)
    return left


def test_no_space_left_on_the_run_disk_is_the_full_disk_error(disk, monkeypatch, free):
    exc = no_space(disk / "steps" / "prepare" / "x.bin")
    found = rundisk.full_disk_error(exc)
    assert isinstance(found, RunDiskFull) and isinstance(found, StepError) and str(found) == FULL % disk
    assert rundisk.full_disk_error(OSError(errno.EACCES, "Permission denied", str(disk / "x"))) is None
    monkeypatch.delenv("KAOS_RUN_DISK_SIZE")
    assert str(rundisk.full_disk_error(exc)) == (f"run disk full: {disk} has no space left. Start the run again with a "
                                                 "larger run disk.")
    monkeypatch.delenv("KAOS_RUN_DISK")
    assert rundisk.full_disk_error(exc) is None


def test_no_space_left_on_another_disk_is_not_the_full_disk_error(disk, tmp_path, free):
    free(0)                                                       # the path decides, whatever the run disk has left
    assert rundisk.full_disk_error(no_space(tmp_path / "work" / "output" / "x")) is None


def test_of_two_paths_the_one_that_was_written_decides(disk, tmp_path, free):
    assert rundisk.full_disk_error(no_space(tmp_path / "x", disk / "x")) is not None
    assert rundisk.full_disk_error(no_space(disk / "x", tmp_path / "x")) is None      # copied off the run disk


def test_without_a_path_the_space_left_on_the_run_disk_decides(disk, free):
    limit = 64 * 1024 * 1024
    free(limit)
    assert rundisk.full_disk_error(no_space()) is None
    free(limit - 1)
    assert str(rundisk.full_disk_error(no_space())) == FULL % disk
    assert rundisk.full_disk_error(OSError(errno.ENOSPC, "No space left on device", 7)) is not None   # an open file's number


ODD = [[("a", "b")], ["ab", None, 7], [("a", 7, "[Errno 28] x")], [("a", "b\0", "[Errno 28] x")]]


def test_with_the_run_disk_off_an_uncaught_error_reaches_pythons_own_hook(monkeypatch):
    """The errors of a copy are looked into on a run disk only; one of another shape is Python's to report."""
    seen, exc = [], shutil.Error([("a", "b")])
    monkeypatch.setattr(sys, "excepthook", lambda *args: seen.append(args))
    monkeypatch.setattr(rundisk, "_no_space_for", lambda exc: pytest.fail("looked into with the run disk off"))
    begin(monkeypatch)
    sys.excepthook(shutil.Error, exc, None)
    assert seen == [(shutil.Error, exc, None)]
    rundisk.name_no_space(exc, pathlib.Path("x"))


@pytest.mark.parametrize("entries", ODD, ids=["two parts", "no parts", "a number for a path", "a path that cannot be"])
def test_a_copy_error_of_another_shape_is_not_the_full_disk_error(disk, free, entries):
    free(0)
    assert rundisk.full_disk_error(shutil.Error(entries)) is None


def test_an_odd_entry_does_not_hide_the_one_that_says_the_disk_is_full(disk, free):
    told = ("a", str(disk / "b"), "[Errno 28] No space left on device")
    assert str(rundisk.full_disk_error(shutil.Error([("a", "b"), told]))) == FULL % disk


def test_no_space_left_while_a_tree_is_copied_is_judged_by_where_it_was_copied_to(disk, tmp_path, free):
    def copy(src, dst):
        raise no_space()

    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "1.bin").write_bytes(b"one")
    for target, full in ((disk / "copy", True), (tmp_path / "copy", False)):
        with pytest.raises(shutil.Error) as failed:               # what copying a writable input raises: no errno
            shutil.copytree(tmp_path / "tree", target, copy_function=copy)
        assert (rundisk.full_disk_error(failed.value) is not None) is full
    assert rundisk.full_disk_error(shutil.Error([("a", str(disk / "b"), "[Errno 13] Permission denied")])) is None
    assert rundisk.full_disk_error(shutil.Error("Destination path already exists")) is None


@pytest.mark.parametrize("gate", [True, False])
def test_a_download_that_fills_the_disk_is_told_after_its_half_copy_is_removed(tmp_path, monkeypatch, fake, raw, free,
                                                                               gate):
    """A failed write names no file, and removing the half copy frees the space again before the step ends."""
    (tmp_path / "disk").mkdir()
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(tmp_path / "disk" / "cache"))
    if gate:
        monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "disk"))

    def download(*args):
        raise no_space()

    monkeypatch.setattr(local, "download_prefixes", download)
    with pytest.raises(OSError) as failed:
        datasets.materialize(datasets.DatasetRef("dataset-raw-images", "latest"), layout="raw", client=fake.client())
    assert not list((tmp_path / "disk").rglob("*.part-*"))
    assert (rundisk.full_disk_error(failed.value) is not None) is gate
    assert gate or failed.value.filename is None                  # without a run disk the error is as it was


def result_file(tmp_path):
    return tmp_path / "work" / "output" / "kaos-result.json"


def run_full(tmp_path, file, before=""):
    """A step in its own process that finds no space for ``file``, after the lines ``before``: exit code and stderr."""
    script = tmp_path / "entry.py"
    script.write_text("import errno, os\nfrom kaos_lib import step\nstep.WORK = %r\nstep.RESULT_FILE = %r\nstep.start()\n%s"
                      "raise OSError(errno.ENOSPC, 'No space left on device', %r)\n"
                      % (str(tmp_path / "work"), str(result_file(tmp_path)), before, str(file)))
    env = {**os.environ, "PYTHONPATH": str(pathlib.Path(kaos_lib.__file__).parent.parent),
           step.ENV: lock.wire(context())}
    done = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=120)
    return done.returncode, done.stderr


def test_a_full_run_disk_ends_the_step_with_one_line(disk, tmp_path):
    assert run_full(tmp_path, disk / "x.bin") == (1, "ERROR: " + FULL % disk + "\n")


FAILED = '{"version":1,"status":"failed","failure":{"code":"run_disk_full"}}'


def test_a_step_that_failed_on_a_full_run_disk_says_so_in_its_result(disk, tmp_path):
    """The platform reads the cause from the result; the step fails as it did."""
    assert run_full(tmp_path, disk / "x.bin")[0] == 1
    assert result_file(tmp_path).read_text() == FAILED
    assert [p.name for p in result_file(tmp_path).parent.iterdir()] == ["kaos-result.json"]    # no .part left


def full_in_this_process(disk):
    sys.excepthook(OSError, no_space(disk / "x.bin"), None)


def test_the_result_of_a_full_run_disk_has_where_the_inputs_came_from_and_no_record(disk, tmp_path, monkeypatch, capsys):
    begin(monkeypatch)
    monkeypatch.setattr(step, "_record", lambda *args: pytest.fail("a failed step is not reusable"))
    step._running.sources["raw"] = {"source": "run-disk", "bytes": 6}
    full_in_this_process(disk)
    assert json.loads(result_file(tmp_path).read_text()) == {**json.loads(FAILED),
                                                             "inputs": {"raw": {"source": "run-disk", "bytes": 6}}}
    assert capsys.readouterr().err == "ERROR: " + FULL % disk + "\n"
    assert not step._running.done


@pytest.mark.parametrize("error", ["OSError(errno.EACCES, 'Permission denied', 'x')", "step.StepError('no')"])
def test_a_step_that_failed_for_another_reason_writes_no_result(disk, tmp_path, error):
    assert run_full(tmp_path, disk / "x.bin", before=f"raise {error}\n")[0] == 1
    assert not result_file(tmp_path).exists()


@pytest.mark.parametrize("gate", [False, True])
def test_a_full_disk_that_is_not_the_run_disk_writes_no_result(tmp_path, monkeypatch, gate):
    if gate:
        (tmp_path / "disk").mkdir()
        monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "disk"))
    assert run_full(tmp_path, tmp_path / "work" / "x.bin")[0] == 1
    assert not result_file(tmp_path).exists()


def test_a_result_already_handed_on_stays_when_the_run_disk_is_full_after_it(disk, tmp_path, monkeypatch):
    begin(monkeypatch, produces=())
    monkeypatch.setattr(step, "_record", lambda *args: None)
    step.result(rows=1)
    before = result_file(tmp_path).read_text()
    full_in_this_process(disk)
    assert result_file(tmp_path).read_text() == before and json.loads(before)["status"] == "ok"


def test_a_result_that_cannot_be_written_changes_nothing_of_the_failure(disk, tmp_path):
    (tmp_path / "work").write_text("a file where the folder should be")
    assert run_full(tmp_path, disk / "x.bin") == (1, "ERROR: " + FULL % disk + "\n")


def test_a_forked_child_that_fails_does_not_write_the_result_of_the_step(disk, tmp_path):
    """The child has the hook too, and the step may go on without it."""
    child = "pid = os.fork()\nif pid:\n    os.waitpid(pid, 0)\n    os._exit(7)\n"
    code, err = run_full(tmp_path, disk / "x.bin", before=child)
    assert (code, err) == (7, "ERROR: " + FULL % disk + "\n")
    assert not result_file(tmp_path).exists()


@pytest.mark.parametrize("gate", [False, True])
def test_a_full_disk_that_is_not_the_run_disk_is_the_error_it_was(tmp_path, monkeypatch, gate):
    if gate:
        (tmp_path / "disk").mkdir()
        monkeypatch.setenv("KAOS_RUN_DISK", str(tmp_path / "disk"))
    code, err = run_full(tmp_path, tmp_path / "work" / "x.bin")
    assert code == 1 and "Traceback" in err and "No space left on device" in err and "run disk full" not in err


OK = '{"version":1,"status":"ok","values":{},"reads":[],"writes":[]}'


def test_a_result_another_process_of_the_step_handed_on_stays_as_it_is(disk, tmp_path):
    result_file(tmp_path).parent.mkdir(parents=True)
    result_file(tmp_path).write_text(OK)
    assert run_full(tmp_path, disk / "x.bin") == (1, "ERROR: " + FULL % disk + "\n")
    assert result_file(tmp_path).read_text() == OK
    assert [p.name for p in result_file(tmp_path).parent.iterdir()] == ["kaos-result.json"]


def test_a_result_handed_on_while_the_failure_is_being_written_stays(disk, tmp_path, monkeypatch):
    """It comes after the look for a result and before the file gets its name."""
    begin(monkeypatch)
    real = os.link

    def link(src, dst):
        pathlib.Path(dst).write_text(OK)
        real(src, dst)

    monkeypatch.setattr(os, "link", link)
    full_in_this_process(disk)
    assert result_file(tmp_path).read_text() == OK
    assert [p.name for p in result_file(tmp_path).parent.iterdir()] == ["kaos-result.json"]


@pytest.mark.parametrize("there", [False, True])
def test_where_a_file_cannot_be_linked_the_failure_is_written_unless_a_result_is_there(disk, tmp_path, monkeypatch, there):
    begin(monkeypatch)

    def link(src, dst):
        if there:
            pathlib.Path(dst).write_text(OK)
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", link)
    full_in_this_process(disk)
    assert result_file(tmp_path).read_text() == (OK if there else FAILED)
    assert [p.name for p in result_file(tmp_path).parent.iterdir()] == ["kaos-result.json"]


def test_a_write_that_fails_leaves_no_half_written_file(disk, tmp_path, monkeypatch):
    begin(monkeypatch, produces=())

    def half(path, text, **kwargs):
        path.write_bytes(b"{")
        raise no_space(path)

    monkeypatch.setattr(pathlib.Path, "write_text", half)
    full_in_this_process(disk)
    assert list(result_file(tmp_path).parent.iterdir()) == []
    with pytest.raises(OSError, match="No space left"):
        step.result()
    assert list(result_file(tmp_path).parent.iterdir()) == []


WRAPPED = {"from": "raise RuntimeError('not saved') from exc", "context": "raise RuntimeError('not saved')",
           "two deep": "try:\n        raise ValueError('x') from exc\n    except ValueError:\n"
                       "        raise RuntimeError('not saved')"}


def run_wrapped(tmp_path, file, raising):
    return run_full(tmp_path, file, before="try:\n    raise OSError(errno.ENOSPC, 'No space left on device', %r)\n"
                                           "except OSError as exc:\n    %s\n" % (str(file), raising))


@pytest.mark.parametrize("raising", WRAPPED.values(), ids=WRAPPED)
def test_an_error_that_wraps_the_full_run_disk_is_shown_whole_and_then_its_cause(disk, tmp_path, raising):
    code, err = run_wrapped(tmp_path, disk / "x.bin", raising)
    assert code == 1 and err.startswith("Traceback")
    assert err.endswith("RuntimeError: not saved\nERROR: " + FULL % disk + "\n") and err.count("run disk full") == 1
    assert result_file(tmp_path).read_text() == FAILED


def test_an_error_of_kaos_lib_that_wraps_the_full_run_disk_keeps_its_line(disk, tmp_path):
    code, err = run_wrapped(tmp_path, disk / "x.bin", "raise step.StepError('not saved') from exc")
    assert code == 1 and err.startswith("ERROR: not saved\n  at ") and "Traceback" not in err
    assert err.endswith("\nERROR: " + FULL % disk + "\n")
    assert result_file(tmp_path).read_text() == FAILED


@pytest.mark.parametrize("where, raising", [("disk", "raise RuntimeError('not saved') from None"),
                                            ("work", WRAPPED["from"])], ids=["from None", "another disk"])
def test_a_wrapped_error_that_does_not_say_the_run_disk_is_full_is_the_error_it_was(disk, tmp_path, where, raising):
    code, err = run_wrapped(tmp_path, tmp_path / where / "x.bin", raising)
    assert code == 1 and err.endswith("RuntimeError: not saved\n") and "run disk full" not in err
    assert not result_file(tmp_path).exists()


def test_the_chain_of_an_error_is_followed_ten_deep_and_never_in_a_circle(disk, free):
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert rundisk.chained_full_disk_error(a) is None
    exc = no_space(disk / "x.bin")
    for _ in range(10):
        top = RuntimeError("wrapped")
        top.__cause__, exc = exc, top
    assert str(rundisk.chained_full_disk_error(exc)) == FULL % disk
    top = RuntimeError("one more")
    top.__cause__ = exc
    assert rundisk.chained_full_disk_error(top) is None
