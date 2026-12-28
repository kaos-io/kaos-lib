"""lakeFS writes on a commit of a local run stay on this machine.

Why: `kaosctl step run` keeps a step's outputs on disk, and their commit is a hash of the content. A step that then tags
that commit in lakeFS (a registration step links its model version to the training outputs) got "repository not
found" from the real lakeFS. Now such a tag is kept in `.kaos/local/lakefs-tags.json`, and reading the tag back
answers from there, so the step's code runs unchanged. Writes on a real commit, and all reads, go to lakeFS as before.
"""
import json

import pytest

from kaos_lib import localrun, testing
from kaos_lib.errors import KaosLibError, NotFoundError
from kaos_lib.lakefs import LakeFS
from kaos_lib.layouts import local


@pytest.fixture
def local_run(tmp_path, monkeypatch):
    """A local run's environment, and a commit a local run kept: the output `weights` of a training step."""
    staged = tmp_path / ".kaos/local/staged"
    (staged / "weights").mkdir(parents=True)
    (staged / "weights/best.pt").write_bytes(b"model")
    monkeypatch.setenv("KAOS_LOCAL_WORK", str(tmp_path / ".kaos/local/work/register"))
    monkeypatch.setenv("KAOS_STAGED_ROOT", str(staged))
    return testing.mark(staged / "weights", "outputs-myapp")["commit"]


def test_a_commit_a_local_run_kept_is_known_as_local(local_run, monkeypatch):
    assert localrun.local_commit(local_run)
    assert not localrun.local_commit("f" * 64) and not localrun.local_commit("") and not localrun.local_commit(None)
    monkeypatch.delenv("KAOS_LOCAL_WORK")                       # outside a local run nothing is local
    assert not localrun.local_commit(local_run)


def test_a_platform_record_without_a_stamp_is_not_a_local_commit(tmp_path, monkeypatch):
    """On an HPC site the platform stages real commits under $KAOS_STAGED_ROOT; its records carry no stamp."""
    staged = tmp_path / "staged"
    (staged / "data").mkdir(parents=True)
    local.staged_marker(staged / "data").write_text(json.dumps({"repo": "r", "commit": "c" * 64, "full": True}))
    monkeypatch.setenv("KAOS_LOCAL_WORK", str(tmp_path / "work"))
    monkeypatch.setenv("KAOS_STAGED_ROOT", str(staged))
    assert not localrun.local_commit("c" * 64)


def test_a_tag_on_a_local_commit_is_kept_here_and_sends_nothing(local_run, fake, client, tmp_path, capsys):
    with pytest.raises(NotFoundError):
        client.tag_commit("outputs-myapp", "model-digits-v1")
    before = len(fake.calls)
    client.create_tag("outputs-myapp", "model-digits-v1", local_run)
    assert len(fake.calls) == before                              # no request at all
    assert client.tag_commit("outputs-myapp", "model-digits-v1") == local_run
    assert len(fake.calls) == before
    kept = json.loads((tmp_path / ".kaos/local/lakefs-tags.json").read_text())
    assert kept == {"outputs-myapp": {"model-digits-v1": local_run}}
    assert capsys.readouterr().err.count(
        f"local run: lakeFS tag model-digits-v1 on outputs-myapp@{local_run} kept on this machine") == 1
    assert "model-digits-v1" not in fake.repos["outputs-myapp"]["tags"]


def test_a_kept_tag_is_never_moved(local_run, client, tmp_path):
    client.create_tag("outputs-myapp", "t", local_run)
    other = tmp_path / ".kaos/local/staged/other"
    other.mkdir()
    (other / "x").write_text("x")
    second = testing.mark(other, "outputs-myapp")["commit"]
    with pytest.raises(KaosLibError, match="already") as err:
        client.create_tag("outputs-myapp", "t", second)
    assert getattr(err.value, "status", None) == 409
    assert client.tag_commit("outputs-myapp", "t") == local_run


def test_a_tag_on_a_real_commit_still_goes_to_lakefs(local_run, fake, client):
    head = client.branch_commit("outputs-myapp", "main")
    client.create_tag("outputs-myapp", "real", head)
    assert fake.repos["outputs-myapp"]["tags"]["real"] == head
    assert client.tag_commit_in_lakefs("outputs-myapp", "real") == head


def test_without_the_local_mlflow_store_a_real_tag_is_read_from_lakefs(local_run, fake, client):
    """Plain `kaosctl step run`: a tag kept here is answered first, any other tag by lakeFS, as before."""
    head = client.branch_commit("dataset-default", "main")
    fake.repos["dataset-default"]["tags"]["v3"] = head
    assert client.tag_commit("dataset-default", "v3") == head
    client.create_tag("outputs-myapp", "model-digits-v1", local_run)
    calls = len(fake.calls)
    assert client.tag_commit("outputs-myapp", "model-digits-v1") == local_run and len(fake.calls) == calls


def test_with_the_local_mlflow_store_a_platform_tag_of_the_same_name_is_never_taken_for_its_own(
        local_run, fake, client, monkeypatch, tmp_path):
    """The registration case with --mlflow-local: the local registry starts again at version 1, and `model-x-v1` may
    already be a tag a platform run made. The step's check `tag_commit` must not find it, or it would refuse to tag its
    local output. So with the local store only the tags kept here are read."""
    monkeypatch.setenv("KAOS_MLFLOW_LOCAL", str(tmp_path / ".kaos/local/mlflow"))
    head = client.branch_commit("outputs-myapp", "main")
    fake.repos["outputs-myapp"]["tags"]["model-digits-v1"] = head
    with pytest.raises(NotFoundError, match="local run"):
        client.tag_commit("outputs-myapp", "model-digits-v1")
    client.create_tag("outputs-myapp", "model-digits-v1", local_run)
    assert client.tag_commit("outputs-myapp", "model-digits-v1") == local_run
    assert fake.repos["outputs-myapp"]["tags"]["model-digits-v1"] == head     # the platform's tag is untouched


def test_dataset_versions_are_still_read_from_lakefs_in_a_local_run(local_run, fake, client):
    from kaos_lib import datasets
    head = client.branch_commit("dataset-default", "main")
    client.create_tag("dataset-default", "v1", head)
    assert datasets._resolve_live(datasets.DatasetRef.parse("dataset-default@v1"), client) == head


def test_outside_a_local_run_every_tag_goes_to_lakefs(fake, client):
    head = client.branch_commit("outputs-myapp", "main")
    client.create_tag("outputs-myapp", "v1", head)
    assert client.tag_commit("outputs-myapp", "v1") == head


@pytest.mark.parametrize("write", [
    lambda c, commit: c.create_branch("outputs-myapp", "b", commit),
    lambda c, commit: c.copy_object("outputs-myapp", "main", "x", "best.pt", commit),
    lambda c, commit: c.merge("outputs-myapp", commit, "main", "m"),
])
def test_other_writes_on_a_local_commit_say_why_they_cannot_be_done_and_send_nothing(local_run, fake, client, write):
    before = len(fake.calls)
    with pytest.raises(KaosLibError, match="only on this machine"):
        write(client, local_run)
    assert len(fake.calls) == before


def test_connect_in_a_local_run_needs_no_login_for_the_local_tags(local_run, monkeypatch, tmp_path):
    """No `kaosctl login`, no lakeFS address: the local-only operations still work; a request names what is missing."""
    monkeypatch.chdir(tmp_path)
    lake = LakeFS.connect()
    with pytest.raises(NotFoundError, match="kaosctl login|lakeFS URL"):
        lake.tag_commit("outputs-myapp", "model-digits-v1")
    lake.create_tag("outputs-myapp", "model-digits-v1", local_run)
    assert lake.tag_commit("outputs-myapp", "model-digits-v1") == local_run
    with pytest.raises(KaosLibError, match="lakeFS URL|kaosctl login"):
        lake.repositories()


def test_forgetting_the_kept_tags_empties_the_record(local_run, client, tmp_path):
    client.create_tag("outputs-myapp", "model-digits-v1", local_run)
    localrun.forget_tags(tmp_path / ".kaos/local")
    assert not (tmp_path / ".kaos/local/lakefs-tags.json").exists()
    with pytest.raises(NotFoundError):
        client.tag_commit("outputs-myapp", "model-digits-v1")
    localrun.forget_tags(tmp_path / ".kaos/local")                 # nothing to forget is fine


def test_connect_outside_a_local_run_still_fails_at_once(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(KaosLibError, match="lakeFS URL"):
        LakeFS.connect()
