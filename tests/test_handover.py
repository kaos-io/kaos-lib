"""A run with a run disk: the output a step uploaded stays in the dataset cache, so the next step downloads nothing.

Every folder is under ``tmp_path``: the disk, the cache and what stands for the machine's working folder."""
import errno
import json
import os
import pathlib
import shutil
import stat
import sys

import pytest
import yaml

from conftest import write_dataset
from fake_lakefs import FakeLakeFS
from kaos_lib import datasets, handover, layouts, lock, rundisk, step, writer
from kaos_lib.layouts import local

FIXTURES = pathlib.Path(__file__).with_name("contract_fixtures")
DATASET, OUTPUTS = "dataset-hera-demo-embeddings", "outputs-hera-demo"
FILES = {"a/1.bin": b"one", "b/2.bin": b"second"}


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
    folder = tmp_path / "disk"
    folder.mkdir()
    monkeypatch.setenv("KAOS_RUN_DISK", str(folder))
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(folder / "cache"))
    return folder


def seed(lake, template=None):
    labels = {"kaos.kind": "dataset", **({"kaos.template": template} if template else {})}
    lake.add_repo(DATASET, ns="gs://bucket/proj/embeddings", metadata=labels)
    lake.add_repo(OUTPUTS, ns="gs://bucket/proj/outputs", metadata={"kaos.kind": "outputs", "kaos.app": "hera-demo"})
    return lake


@pytest.fixture
def lake(fake):
    return seed(fake)


def begin(monkeypatch, lake, name, produces=(), upstream=None, matrix=None):
    step.stop()                                       # the next step of the run is another process
    lock.reset()
    data = json.loads((FIXTURES / "context-no-upstream.json").read_text())
    data.update(step=name, upstream=upstream or {}, produces=[
        {"name": n, "type": t, "repo": DATASET if t == "dataset" else OUTPUTS} for n, t in produces])
    data["ledger"]["reads"] = []
    if matrix:
        data["matrix"] = matrix
    monkeypatch.setenv(step.ENV, lock.wire(data))
    monkeypatch.setattr(step, "_connect", lambda: lake.client())
    return step.start()


def write(folder, files):
    for path, content in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(content)


def produce(monkeypatch, lake, kind="dataset", files=FILES, fill=None):
    """Step ``prep`` writes the output ``out`` and ends; returns its result."""
    begin(monkeypatch, lake, "prep", [("out", kind)])
    folder = step.output("out")
    write(folder, files)
    if fill:
        fill(folder)
    step.result()
    return json.loads(pathlib.Path(step.RESULT_FILE).read_text())


def consume(monkeypatch, lake, result):
    """The input ``out`` of the step ``train`` that needs ``prep``."""
    begin(monkeypatch, lake, "train", upstream={"prep": result})
    return step.input("out")


def downloads(lake):
    return [path for method, path in lake.calls if method == "GET" and path.endswith("/objects")]


def held(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def cached(disk):
    """Everything in the cache below the folders of the repositories."""
    return sorted(p.name for p in (disk / "cache").glob("*/*"))


def out_folder(disk):
    return disk / "steps" / "prep" / "outputs" / "out"


def warnings(capsys):
    return [line for line in capsys.readouterr().err.splitlines() if line.startswith("WARNING")]


# ---------------------------------------------------------------------------------------------- the next step hits
@pytest.mark.parametrize("kind", ["dataset", "artifact", "model"])
def test_next_step_downloads_nothing(disk, monkeypatch, lake, capsys, kind):
    result = produce(monkeypatch, lake, kind)
    data = consume(monkeypatch, lake, result)
    assert data.is_relative_to(disk / "cache") and held(data) == FILES
    assert downloads(lake) == [] and warnings(capsys) == []
    if kind != "dataset":                                   # the merge commit, not the sealed one
        commit = result["writes"][0]["commit"]
        assert lake.commit_meta(OUTPUTS, commit)[1][writer.PROMOTED] not in ("", commit)
    for path in FILES:                                      # one file with two names: nothing is there twice
        assert os.path.samefile(data / path, out_folder(disk) / path)


@pytest.mark.parametrize("kind", ["dataset", "artifact"])
def test_unchanged_content_is_handed_over_at_the_head(disk, monkeypatch, lake, kind):
    first = produce(monkeypatch, lake, kind)
    if kind == "dataset":                                   # the platform promoted it
        lake.client().merge(DATASET, first["writes"][0]["commit"], "main", "promote", {})
    step.stop()
    shutil.rmtree(disk / "cache")
    head = lake.head(DATASET if kind == "dataset" else OUTPUTS)
    result = produce(monkeypatch, lake, kind)
    assert result["writes"][0]["commit"] == head
    assert held(consume(monkeypatch, lake, result)) == FILES and downloads(lake) == []


def test_an_item_of_a_matrix_step_is_handed_over_under_its_own_prefix(disk, monkeypatch, lake):
    matrix = json.loads((FIXTURES / "context-matrix-item.json").read_text())["matrix"]
    begin(monkeypatch, lake, "prep", [("out", "model")], matrix=matrix)
    write(step.output("out"), FILES)
    step.result()
    [write_] = json.loads(pathlib.Path(step.RESULT_FILE).read_text())["writes"]
    prefix = f"out/baseline/hera-demo-x7k2p/{matrix['index']}/"
    target = local.cache_dir(OUTPUTS, write_["commit"], prefix)
    assert local.marker_matches(target, OUTPUTS, write_["commit"], prefix) and held(target) == FILES


def test_a_yolo_dataset_is_handed_over_as_the_yolo_layout_downloads_it(disk, monkeypatch, fake, capsys):
    lake = seed(fake, "yolo")

    def fill(folder):
        write_dataset(folder)
        write(folder, {"notes/ignored.txt": b"not training data"})

    result = produce(monkeypatch, lake, files={}, fill=fill)
    produced = (out_folder(disk) / "data.yaml").read_text()
    data = consume(monkeypatch, lake, result)
    assert downloads(lake) == [] and warnings(capsys) == []
    assert yaml.safe_load((data / "data.yaml").read_text())["path"] == str(data.resolve())
    assert (data / "images/train/a.jpg").read_bytes() == b"img-a" and not (data / "notes").exists()
    assert (out_folder(disk) / "data.yaml").read_text() == produced      # the entry file is a new file, not the link
    assert consume(monkeypatch, lake, result) == data and downloads(lake) == []


@pytest.mark.parametrize("kind, template", [("dataset", None), ("dataset", "yolo"), ("artifact", None)])
def test_the_record_is_the_one_a_download_writes(disk, tmp_path, monkeypatch, fake, kind, template):
    lake = seed(fake, template)
    result = produce(monkeypatch, lake, kind, files={}, fill=write_dataset)
    commit = result["writes"][0]["commit"]
    [folder] = [p for p in (disk / "cache").glob("*/*") if p.is_dir()]
    mine, files = json.loads(local.marker_file(folder).read_text()), set(held(folder))
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(disk / "other"))
    data = consume(monkeypatch, lake, result)
    assert downloads(lake) and data.name == folder.name and commit in data.name
    theirs = json.loads(local.marker_file(data).read_text())
    assert mine.keys() == theirs.keys() and files == set(held(data))
    for key in ("repo", "commit", "prefix", "owner", "include", "files"):
        assert mine.get(key) == theirs.get(key)


def test_what_is_handed_over_is_open_to_the_group(disk, monkeypatch, lake):
    old = os.umask(0o077)
    try:
        produce(monkeypatch, lake)
    finally:
        os.umask(old)
    for path in [disk / "cache", *(disk / "cache").rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) & 0o777 == (0o775 if path.is_dir() else 0o664), path


# --------------------------------------------------------------------------------------------- only what was uploaded
def test_extra_local_files_are_not_handed_over(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake, files={**FILES, ".DS_Store": b"x", "a/Thumbs.db": b"x", ".git/config": b"x"})
    assert (out_folder(disk) / ".DS_Store").is_file()
    data = consume(monkeypatch, lake, result)
    assert held(data) == FILES and downloads(lake) == []


def after_upload(monkeypatch, change):
    """``change(folder)`` runs when the output is saved and not yet handed over."""
    real = writer.report

    def report(sealed, commit):
        real(sealed, commit)
        change(sealed.folder)

    monkeypatch.setattr(writer, "report", report)


@pytest.mark.parametrize("change", [lambda f: (f / "a/1.bin").write_bytes(b"longer than it was"),
                                    lambda f: (f / "b/2.bin").unlink()], ids=["another size", "missing"])
def test_changed_file_means_no_record(disk, monkeypatch, lake, capsys, change):
    after_upload(monkeypatch, change)
    result = produce(monkeypatch, lake)
    assert cached(disk) == [] and len(warnings(capsys)) == 1
    assert held(consume(monkeypatch, lake, result)) == FILES and len(downloads(lake)) == len(FILES)


@pytest.mark.parametrize("moment", ["linking", "opening", "publishing"])
def test_a_file_that_grows_while_it_is_recorded_is_not_a_hit(disk, monkeypatch, lake, capsys, moment):
    """A process of the step still appends to a file that was linked already."""
    def grow():
        with (out_folder(disk) / "a/1.bin").open("ab") as fh:
            fh.write(b" MORE")

    module, name = {"linking": (os, "link"), "opening": (rundisk, "open_to_group"),
                    "publishing": (os, "replace")}[moment]
    real, seen = getattr(module, name), []

    def then_grow(*args, **kwargs):
        done = real(*args, **kwargs)
        if "cache" in str(args[-1]) and (out_folder(disk) / "a/1.bin").exists():
            seen.append(args)
            if len(seen) == (1 if moment == "publishing" else 2):      # the second file, the walk over all files
                grow()
        return done

    with monkeypatch.context() as patch:
        patch.setattr(module, name, then_grow)
        result = produce(patch, lake)
    assert result["status"] == "ok" and seen
    if moment != "publishing":                               # seen before the copy was published
        assert cached(disk) == [] and len(warnings(capsys)) == 1
    assert held(consume(monkeypatch, lake, result)) == FILES and len(downloads(lake)) == len(FILES)


def test_a_killed_hand_over_leaves_no_marker_of_a_wrong_folder(disk, lake, monkeypatch):
    """The old marker of a folder that is gone does not outlive the moment the new folder is put in its place."""
    args = sealed(disk, lake, "c1")
    target = local.cache_dir(DATASET, "c1")
    target.parent.mkdir(parents=True)
    local.marker_file(target).write_text("{}")
    there, real = [], os.replace

    def replace(*paths):
        there.append(local.marker_file(target).exists())
        return real(*paths)

    monkeypatch.setattr(os, "replace", replace)
    assert handover.record(*args) is True and there == [False]


@pytest.mark.parametrize("before, after", [(0o755, 0o775), (0o600, 0o664), (0o664, 0o664)])
def test_a_linked_file_keeps_the_mode_bits_it_had(disk, monkeypatch, lake, before, after):
    result = produce(monkeypatch, lake, fill=lambda f: (f / "a/1.bin").chmod(before))
    data = consume(monkeypatch, lake, result)
    for folder in (data, out_folder(disk)):
        assert stat.S_IMODE((folder / "a/1.bin").stat().st_mode) == after


def test_a_file_changed_after_the_record_is_downloaded_again(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    (out_folder(disk) / "a/1.bin").write_bytes(b"new")                     # same size, in place: the link shows it
    assert held(consume(monkeypatch, lake, result)) == FILES and downloads(lake)


def test_a_file_that_is_a_link_is_handed_over_as_a_file(disk, tmp_path, monkeypatch, lake):
    (tmp_path / "elsewhere.bin").write_bytes(b"linked")
    result = produce(monkeypatch, lake, fill=lambda f: (f / "c.bin").symlink_to(tmp_path / "elsewhere.bin"))
    data = consume(monkeypatch, lake, result)
    assert held(data) == {**FILES, "c.bin": b"linked"} and not (data / "c.bin").is_symlink()
    assert downloads(lake) == []


def test_producer_retry_keeps_the_cache(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    begin(monkeypatch, lake, "prep", [("out", "dataset")])
    assert held(step.output("out")) == {}
    assert held(consume(monkeypatch, lake, result)) == FILES and downloads(lake) == []


# ------------------------------------------------------------------------------------------------------ no hand-over
def test_gate_off_writes_nothing(tmp_path, monkeypatch):
    def run(record):
        lake = seed(FakeLakeFS())
        with monkeypatch.context() as patch:
            if not record:
                patch.setattr(handover, "record", lambda *args: False)       # the library before the hand-over
            produce(patch, lake)
            produce(patch, lake, "artifact")
        return lake.calls

    assert run(record=True) == run(record=False)
    assert not (tmp_path / "cache").exists()


def test_a_cache_or_an_output_that_is_not_on_the_disk_gets_nothing(disk, tmp_path, monkeypatch, lake, capsys):
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(tmp_path / "cache"))
    produce(monkeypatch, lake)
    assert not (tmp_path / "cache").exists()
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(disk / "cache"))
    monkeypatch.setattr(rundisk, "step_root", lambda name: tmp_path / "own")
    produce(monkeypatch, lake)
    assert cached(disk) == [] and warnings(capsys) == []


def test_a_layout_that_is_not_known_here_is_not_handed_over(disk, monkeypatch, fake, capsys):
    lake = seed(fake, "only-in-the-next-image")
    result = produce(monkeypatch, lake)
    [line] = warnings(capsys)
    assert cached(disk) == [] and "only-in-the-next-image" in line
    assert held(consume(monkeypatch, lake, result)) == FILES


def test_a_layout_with_another_include_in_the_next_step_downloads(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    spec = {**layouts.load("raw").spec, "materialize": {"include": ["a/**"]}}
    monkeypatch.setattr(layouts, "load", lambda *args: layouts.Layout(spec, layouts.INSTALLED))
    assert held(consume(monkeypatch, lake, result)) == {"a/1.bin": b"one"} and downloads(lake)


def failing(code):
    def link(*args, **kwargs):
        raise OSError(code, os.strerror(code))
    return link


def test_record_failure_does_not_fail_the_step(disk, monkeypatch, lake, capsys):
    monkeypatch.setattr(os, "link", failing(errno.EIO))
    result = produce(monkeypatch, lake)
    assert result["status"] == "ok" and cached(disk) == []
    [line] = warnings(capsys)
    assert "output 'out'" in line and "download" in line


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM])
def test_files_that_cannot_be_linked_are_copied(disk, monkeypatch, lake, code):
    monkeypatch.setattr(os, "link", failing(code))
    result = produce(monkeypatch, lake)
    data = consume(monkeypatch, lake, result)
    assert held(data) == FILES and downloads(lake) == []
    assert not os.path.samefile(data / "a/1.bin", out_folder(disk) / "a/1.bin")


def test_a_marker_that_cannot_be_written_leaves_nothing(disk, monkeypatch, lake, capsys):
    def full(target, *args, **kwargs):
        local.marker_file(target).write_text("{")
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(local, "write_marker", full)
        result = produce(patch, lake)
    assert cached(disk) == [] and len(warnings(capsys)) == 1
    assert held(consume(monkeypatch, lake, result)) == FILES


# ------------------------------------------------------------------------------------------------- it is there already
def sealed(disk, lake, commit):
    folder = disk / "steps" / "prep" / "outputs" / "out"
    write(folder, FILES)
    files = {path: (len(content), "") for path, content in FILES.items()}
    return (writer.Sealed(lake.client(), DATASET, "out", folder, "", "b", "k-", "m", {}, commit=commit, files=files),
            step.Produce("out", "dataset", DATASET), commit)


def test_a_finished_copy_that_is_there_is_kept(disk, lake):
    args = sealed(disk, lake, "c1")
    assert handover.record(*args) is True
    target = local.cache_dir(DATASET, "c1")
    before = target.stat().st_ino, local.marker_file(target).stat().st_mtime_ns
    assert handover.record(*args) is True
    assert before == (target.stat().st_ino, local.marker_file(target).stat().st_mtime_ns)


def test_another_folder_in_its_place_is_never_removed(disk, lake, capsys):
    target = local.cache_dir(DATASET, "c1")
    write(target, {"mine.txt": b"keep"})
    assert handover.record(*sealed(disk, lake, "c1")) is False
    assert held(target) == {"mine.txt": b"keep"} and cached(disk) == ["c1"] and len(warnings(capsys)) == 1


# ------------------------------------------------------------------------------- the step says where an input came from
TAKEN = "input 'out': taken from the run disk, nothing downloaded."
DOWNLOADED = "input 'out': downloaded to the run disk."


def said(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("input '")]


def test_an_input_found_on_the_run_disk_is_said_so(disk, monkeypatch, lake, capsys):
    result = produce(monkeypatch, lake)
    capsys.readouterr()
    consume(monkeypatch, lake, result)
    assert said(capsys) == [TAKEN] and downloads(lake) == []


def test_an_input_downloaded_to_the_run_disk_is_said_so(disk, monkeypatch, lake, capsys):
    result = produce(monkeypatch, lake)
    shutil.rmtree(disk / "cache")
    capsys.readouterr()
    consume(monkeypatch, lake, result)
    assert said(capsys) == [DOWNLOADED] and len(downloads(lake)) == len(FILES)


def test_without_a_run_disk_nothing_is_said_of_an_input(monkeypatch, lake, capsys):
    result = produce(monkeypatch, lake)
    capsys.readouterr()
    consume(monkeypatch, lake, result)                                   # downloaded
    consume(monkeypatch, lake, result)                                   # found in the cache
    assert capsys.readouterr().out == ""


def test_nothing_is_said_of_a_cache_that_is_not_on_the_run_disk(disk, tmp_path, monkeypatch, lake, capsys):
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(tmp_path / "cache"))
    result = produce(monkeypatch, lake)
    capsys.readouterr()
    consume(monkeypatch, lake, result)
    consume(monkeypatch, lake, result)
    assert said(capsys) == []


@pytest.mark.parametrize("record", [{}, {"layout": "raw"}], ids=["no layout", "layout"])
def test_nothing_is_said_of_a_staged_copy(disk, tmp_path, monkeypatch, lake, capsys, record):
    result = produce(monkeypatch, lake)
    staged = tmp_path / "staged" / "out"
    write(staged, FILES)
    local.staged_marker(staged).write_text(json.dumps(
        {"repo": DATASET, "commit": result["writes"][0]["commit"], "full": True, **record}))
    monkeypatch.setenv("KAOS_STAGED_ROOT", str(tmp_path / "staged"))
    capsys.readouterr()
    assert consume(monkeypatch, lake, result) == staged and said(capsys) == []


# ------------------------------------------------------------------- the result says where each input came from
SIZE = sum(len(content) for content in FILES.values())


def ended(**values):
    """The step ends; its result as the platform reads it."""
    step.result(**values)
    return json.loads(pathlib.Path(step.RESULT_FILE).read_text())


@pytest.mark.parametrize("kind", ["dataset", "artifact", "model"])
def test_the_result_names_an_input_taken_from_the_run_disk(disk, monkeypatch, lake, kind):
    result = produce(monkeypatch, lake, kind)
    consume(monkeypatch, lake, result)
    assert ended()["inputs"] == {"out": {"source": "run-disk", "bytes": SIZE}} and downloads(lake) == []


@pytest.mark.parametrize("kind", ["dataset", "artifact", "model"])
def test_the_result_names_an_input_downloaded_to_the_run_disk(disk, monkeypatch, lake, kind):
    result = produce(monkeypatch, lake, kind)
    shutil.rmtree(disk / "cache")
    consume(monkeypatch, lake, result)
    assert ended()["inputs"] == {"out": {"source": "download", "to": "run-disk", "bytes": SIZE}}


@pytest.mark.parametrize("kind", ["dataset", "artifact"])
def test_without_a_run_disk_the_result_is_what_it_always_was(monkeypatch, lake, kind):
    result = produce(monkeypatch, lake, kind)
    assert set(result) == {"version", "status", "values", "reads", "writes"}
    consume(monkeypatch, lake, result)                                   # downloaded
    assert set(ended()) == {"version", "status", "values", "reads", "writes"}
    consume(monkeypatch, lake, result)                                   # found in the cache
    assert set(ended()) == {"version", "status", "values", "reads", "writes"}


def test_a_step_that_asked_for_no_input_has_the_result_it_always_had(disk, monkeypatch, lake):
    assert "inputs" not in produce(monkeypatch, lake)


def test_a_download_to_the_machine_s_own_disk_is_said_so(disk, tmp_path, monkeypatch, lake):
    monkeypatch.setenv("KUBECORE_CACHE_DIR", str(tmp_path / "cache"))
    result = produce(monkeypatch, lake)
    consume(monkeypatch, lake, result)
    assert ended()["inputs"] == {"out": {"source": "download", "to": "machine", "bytes": SIZE}}
    consume(monkeypatch, lake, result)                                   # found on the machine's own disk: neither
    assert "inputs" not in ended()


def test_every_input_has_its_own_source(disk, monkeypatch, lake):
    begin(monkeypatch, lake, "prep", [("out", "dataset"), ("weights", "artifact")])
    write(step.output("out"), FILES)
    write(step.output("weights"), {"best.pt": b"12345"})
    result = ended()
    shutil.rmtree(disk / "cache" / OUTPUTS)
    begin(monkeypatch, lake, "train", upstream={"prep": result})
    step.input("out"), step.input("weights")
    assert ended()["inputs"] == {"out": {"source": "run-disk", "bytes": SIZE},
                                 "weights": {"source": "download", "to": "run-disk", "bytes": 5}}


def test_an_input_asked_for_twice_keeps_its_first_source(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    shutil.rmtree(disk / "cache")
    consume(monkeypatch, lake, result)
    step.input("out")                                                    # there now, because of the first time
    assert ended()["inputs"] == {"out": {"source": "download", "to": "run-disk", "bytes": SIZE}}


def test_an_item_of_a_matrix_step_is_named_with_its_index(disk, monkeypatch, lake):
    begin(monkeypatch, lake, "prep", [("out", "artifact")], matrix={"index": 1, "of": 2, "values": {"lr": 0.1}})
    write(step.output("out"), FILES)
    item = ended()
    upstream = {"prep": {"version": 1, "status": "matrix",
                         "items": [{"index": 0, "values": {"lr": 0.2}, "status": "failed"},
                                   {"index": 1, "values": {"lr": 0.1}, "status": "ok", "result": item}]}}
    begin(monkeypatch, lake, "train", upstream=upstream)
    step.input("out", item=1)
    assert ended()["inputs"] == {"out.1": {"source": "run-disk", "bytes": SIZE}}


def test_the_result_says_nothing_of_a_staged_copy(disk, tmp_path, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    staged = tmp_path / "staged" / "out"
    write(staged, FILES)
    local.staged_marker(staged).write_text(json.dumps(
        {"repo": DATASET, "commit": result["writes"][0]["commit"], "full": True}))
    monkeypatch.setenv("KAOS_STAGED_ROOT", str(tmp_path / "staged"))
    assert consume(monkeypatch, lake, result) == staged and "inputs" not in ended()


def test_bytes_are_left_out_when_the_copy_s_marker_does_not_say(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake, "artifact")
    for marker in (disk / "cache").rglob("*" + local.MARKER):
        record = json.loads(marker.read_text())
        del record["bytes"]
        marker.write_text(json.dumps(record))
    consume(monkeypatch, lake, result)
    assert ended()["inputs"] == {"out": {"source": "run-disk"}}


def test_a_skipped_step_still_says_where_its_inputs_came_from(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    consume(monkeypatch, lake, result)
    with pytest.raises(SystemExit):
        step.skip("not good enough")
    assert json.loads(pathlib.Path(step.RESULT_FILE).read_text()) == {
        "version": 1, "status": "skipped", "reason": "not good enough",
        "inputs": {"out": {"source": "run-disk", "bytes": SIZE}}}


def test_a_step_that_fails_writes_no_result_so_nothing_is_said(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    pathlib.Path(step.RESULT_FILE).unlink()
    consume(monkeypatch, lake, result)
    with pytest.raises(step.StepError):
        step.input("not-an-input")
    assert not pathlib.Path(step.RESULT_FILE).exists()


def test_a_result_at_its_limit_leaves_the_sources_out_and_the_step_succeeds(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    consume(monkeypatch, lake, result)
    monkeypatch.setattr(step, "INPUTS_CAP", lock.cost(lock.wire(step._result({}, lock.current().writes))))
    assert set(ended()) == {"version", "status", "values", "reads", "writes"}


def test_the_sources_leave_room_in_the_result(disk, monkeypatch, lake):
    assert step.INPUTS_CAP == 6 * 1024 < step.RESULT_CAP
    result = produce(monkeypatch, lake)
    consume(monkeypatch, lake, result)
    without = lock.cost(lock.wire(step._result({"pad": ""}, lock.current().writes)))
    told = ended(pad="x" * (step.INPUTS_CAP - without))            # the result alone is at 6 KiB: still a result
    assert "inputs" not in told and len(told["values"]["pad"]) == step.INPUTS_CAP - without


def test_the_record_of_the_run_is_kept_without_the_sources(disk, monkeypatch, lake):
    from kaos_lib import record
    result = produce(monkeypatch, lake)
    consume(monkeypatch, lake, result)
    told = ended()
    kept = record.read(lake.client(), "hera-demo", "hera-demo-x7k2p", "train")["result"]
    assert "inputs" in told and "inputs" not in kept
    assert kept == {k: v for k, v in told.items() if k != "inputs"}     # a step that reuses it reports no source
    begin(monkeypatch, lake, "evaluate", upstream={"train": kept})
    assert "inputs" not in ended()


def test_the_record_of_a_skipped_step_is_kept_without_the_sources(disk, monkeypatch, lake):
    from kaos_lib import record
    result = produce(monkeypatch, lake)
    consume(monkeypatch, lake, result)
    with pytest.raises(SystemExit):
        step.skip("not good enough")
    assert record.read(lake.client(), "hera-demo", "hera-demo-x7k2p", "train")["result"] == {
        "version": 1, "status": "skipped", "reason": "not good enough"}


def test_a_marker_that_cannot_be_read_never_fails_the_step(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake, "artifact")
    consume(monkeypatch, lake, result)
    run = step._need()
    run.sources.clear()
    copy = next((disk / "cache").rglob("*" + local.MARKER))
    folder = copy.with_name(copy.name[:-len(local.MARKER)])
    for text in ("{not json", "[1, 2]", '"text"', '{"bytes": true}', '{"bytes": -1}', '{"bytes": "9"}'):
        copy.write_text(text)
        run.sources.clear()
        step._came_from(run, "out", folder, False)
        assert run.sources == {"out": {"source": "run-disk"}}
    assert "inputs" in ended()


def test_a_path_that_cannot_be_resolved_never_fails_the_step(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    shutil.rmtree(disk / "cache")

    def broken(path):
        raise OSError(errno.ELOOP, "too many levels of symbolic links")
    real = rundisk.on_disk
    monkeypatch.setattr(rundisk, "on_disk", lambda path: (broken if sys._getframe(1).f_code.co_name == "_came_from"
                                                          else real)(path))         # only where the source is noted
    assert held(consume(monkeypatch, lake, result)) == FILES
    assert "inputs" not in ended()


@pytest.mark.parametrize("env", ["KAOS_STAGED_ROOT", "SLURM_JOB_ID"])
def test_an_hpc_job_never_writes_the_sources(disk, tmp_path, monkeypatch, lake, env):
    result = produce(monkeypatch, lake)
    (tmp_path / "staged").mkdir()
    monkeypatch.setenv(env, str(tmp_path / "staged") if env == "KAOS_STAGED_ROOT" else "4711")
    consume(monkeypatch, lake, result)
    assert set(ended()) == {"version", "status", "values", "reads", "writes"}    # the HPC runner refuses any other field


def test_an_older_kaos_lib_reads_a_result_with_sources(disk, monkeypatch, lake):
    result = produce(monkeypatch, lake)
    consume(monkeypatch, lake, result)
    told = ended()
    assert "inputs" in told
    begin(monkeypatch, lake, "evaluate", upstream={"train": told})        # the reader takes what it knows
    assert step.upstream("train").values == {} and [r.name for r in step.upstream("train").reads] == ["out"]
