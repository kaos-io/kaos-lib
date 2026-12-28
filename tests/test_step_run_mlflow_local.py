"""`kaosctl step run --mlflow-local`: a local test of one step keeps every MLflow write on this machine.

Why: a local run of a registration step created a model version in the client's real MLflow that pointed at a lakeFS
commit that only existed on the laptop. With the flag, runs, metrics, artifacts and registered models go to
`.kaos/local/mlflow`; without it nothing changes but one NOTE when the step uses MLflow.
"""
import importlib.util
import json
import os
import pathlib

import pytest

from kaos_lib import cli
from kaos_lib import mlflow as kmlflow
from kaos_lib.studio import envallow, mlflowlocal, run

from test_studio_run import repo  # noqa: F401 - the app fixture of the step-run tests

HAS_SQL = all(importlib.util.find_spec(m) for m in ("sqlalchemy", "alembic"))   # in the test extras: CI runs SQLite

OWN_EXPERIMENT_ENTRY = '''import json, os
from kaos_lib import step
import mlflow
step.start()
mlflow.set_experiment("my-own-name.registration")       # not the experiment kaosctl prepared
with mlflow.start_run() as active:
    mlflow.log_text("hello", "notes.txt")
(step.output("summary") / "seen.json").write_text(json.dumps({"artifacts": active.info.artifact_uri,
                                                               "cwd": os.getcwd()}))
step.result()
'''

MLFLOW_ENTRY = '''import json
from kaos_lib import step
from kaos_lib import mlflow as tracking

ctx = step.start()
client = tracking.mlflow("https://mlflow.platform.example")     # a platform address: overridden here
import mlflow
mlflow.set_experiment(ctx.experiment)
with mlflow.start_run() as active:
    mlflow.log_metric("acc", 0.9)
    mlflow.log_text("hello", "notes.txt")
client.create_registered_model("digits")
version = client.create_model_version("digits", active.info.artifact_uri + "/notes.txt", active.info.run_id)
client.set_model_version_tag("digits", version.version, "dataset_commit", "abc")
(step.output("summary") / "seen.json").write_text(json.dumps({
    "tracking": mlflow.get_tracking_uri(), "registry": mlflow.get_registry_uri(), "run": active.info.run_id,
    "artifacts": active.info.artifact_uri}))
step.result(version=int(version.version))
'''


def _store(repo):
    return (repo / ".kaos/local/mlflow").resolve()


# ------------------------------------------------------------------ the flag and the environment
def test_the_flag_parses_and_is_off_by_default():
    parser = cli.build_parser()
    assert parser.parse_args(["step", "run", "train", "--mlflow-local"]).mlflow_local is True
    assert parser.parse_args(["step", "run", "train"]).mlflow_local is False


def test_the_help_says_where_the_mlflow_output_stays(capsys):
    with pytest.raises(SystemExit):
        cli.main(["step", "run", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--mlflow-local" in text and ".kaos/local/mlflow" in text and "registered models" in text


def test_without_the_flag_the_steps_environment_is_unchanged(tmp_path):
    context = {"run": "local-x", "experiment": "app"}
    env = run.child_env(tmp_path / "work", tmp_path / "staged", context)
    assert not {"MLFLOW_TRACKING_URI", "MLFLOW_REGISTRY_URI", mlflowlocal.MARKER_ENV} & set(env)
    assert run.child_env(tmp_path / "work", tmp_path / "staged", context, None) == env


def test_with_the_flag_the_step_gets_the_local_store_and_the_marker(tmp_path):
    store = mlflowlocal.LocalStore(tmp_path / "mlflow", "sqlite:///" + (tmp_path / "mlflow/mlflow.db").as_posix())
    env = run.child_env(tmp_path / "work", tmp_path / "staged", {"run": "local-x"}, store)
    assert env["MLFLOW_TRACKING_URI"] == env["MLFLOW_REGISTRY_URI"] == store.uri
    assert env[mlflowlocal.MARKER_ENV] == str(tmp_path / "mlflow")
    assert env["_MLFLOW_SERVER_ARTIFACT_ROOT"] == (tmp_path / "mlflow/artifacts").as_uri()
    assert "MLFLOW_TRACKING_TOKEN" not in env and "MLFLOW_TRACKING_AUTH" not in env


def test_the_store_is_sqlite_when_the_steps_python_can_hold_one_else_files(tmp_path, monkeypatch):
    """SQLite needs SQLAlchemy and Alembic (the full `mlflow` package); the `mlflow-skinny` client that kaos-lib brings
    has neither, and then the store is a folder, which the model registry works with too."""
    import sys
    store = mlflowlocal.prepare(tmp_path / ".kaos/local", pathlib.Path(sys.executable), "app")
    assert store.folder == (tmp_path / ".kaos/local/mlflow").resolve() and store.folder.is_dir()
    if HAS_SQL:
        assert store.uri == "sqlite:///" + (store.folder / "mlflow.db").as_posix()
    else:
        assert store.uri == (store.folder / "mlruns").as_uri() and store.env()["MLFLOW_ALLOW_FILE_STORE"] == "true"


# ------------------------------------------------------------------ a whole local run
def test_a_step_run_with_the_flag_keeps_runs_metrics_artifacts_and_models_on_this_machine(repo, capsys, monkeypatch):
    (repo / "steps/data_summary/app/entry.py").write_text(MLFLOW_ENTRY)
    assert cli.main(["step", "run", "data-summary", str(repo), "--mlflow-local"]) == 0
    out, err = capsys.readouterr()
    store = _store(repo)
    seen = json.loads((repo / ".kaos/local/staged/summary/seen.json").read_text())
    assert seen["tracking"] == seen["registry"] and str(store) in seen["tracking"]
    assert seen["artifacts"].startswith(store.as_uri())                       # artifacts in the store, not ./mlruns
    assert "NOTE: tracking_uri https://mlflow.platform.example is not used" in out + err
    assert "MLflow writes from this step go to the project's MLflow" not in out + err
    allow = "MLFLOW_ALLOW_FILE_STORE=true " if seen["tracking"].startswith("file:") else ""
    line = f"MLflow output kept in .kaos/local/mlflow. See it with: {allow}mlflow ui --backend-store-uri {seen['tracking']}"
    assert line in out and out.index("Result of data-summary") < out.index(line)
    assert not list((repo / "steps").rglob("mlruns")) and not list((repo / "steps").rglob("mlflow.db"))

    if seen["tracking"].startswith("file:"):
        monkeypatch.setenv("MLFLOW_ALLOW_FILE_STORE", "true")
    from mlflow.tracking import MlflowClient
    client = MlflowClient(tracking_uri=seen["tracking"], registry_uri=seen["tracking"])
    assert client.get_run(seen["run"]).data.metrics == {"acc": 0.9}
    version = client.get_model_version("digits", "1")
    assert version.tags == {"dataset_commit": "abc"} and version.run_id == seen["run"]
    assert (store / "artifacts").is_dir() or seen["tracking"].startswith("file:")
    assert [p.name for p in store.rglob("notes.txt")] == ["notes.txt"]


@pytest.mark.skipif(not HAS_SQL, reason="SQLite stores need the full mlflow package (SQLAlchemy, Alembic)")
def test_with_the_full_mlflow_the_store_is_sqlite_with_artifacts_beside_it(repo, capsys):
    (repo / "steps/data_summary/app/entry.py").write_text(MLFLOW_ENTRY)
    assert cli.main(["step", "run", "data-summary", str(repo), "--mlflow-local"]) == 0
    seen = json.loads((repo / ".kaos/local/staged/summary/seen.json").read_text())
    store = _store(repo)
    assert seen["tracking"] == "sqlite:///" + (store / "mlflow.db").as_posix()
    assert seen["artifacts"].startswith((store / "artifacts").as_uri())


@pytest.mark.skipif(not HAS_SQL, reason="SQLite stores need the full mlflow package (SQLAlchemy, Alembic)")
def test_an_experiment_the_step_names_itself_keeps_its_artifacts_in_the_store(repo, capsys):
    """Templates name their own experiments (yolo: names.experiment(...)); their artifacts land in the store too,
    never in an ./mlruns folder of the step's folder or of the folder the command runs in."""
    (repo / "steps/data_summary/app/entry.py").write_text(OWN_EXPERIMENT_ENTRY)
    assert cli.main(["step", "run", "data-summary", str(repo), "--mlflow-local"]) == 0
    seen = json.loads((repo / ".kaos/local/staged/summary/seen.json").read_text())
    artifacts = _store(repo) / "artifacts"
    assert seen["artifacts"].startswith(artifacts.as_uri() + "/")
    assert [p.relative_to(artifacts).parts[-1] for p in artifacts.rglob("notes.txt")] == ["notes.txt"]
    assert not list(repo.rglob("mlruns")) and not (pathlib.Path(seen["cwd"]) / "mlruns").exists()
    assert not pathlib.Path("mlruns").exists()


def test_a_store_made_from_scratch_forgets_the_local_lakefs_tags(tmp_path):
    """A new registry starts again at version 1: a tag kept for the version 1 of the store before must go too."""
    import sys
    local = tmp_path / ".kaos/local"
    (local / "staged").mkdir(parents=True)
    (local / "lakefs-tags.json").write_text('{"outputs-app": {"model-x-v1": "old"}}')
    store = mlflowlocal.prepare(local, pathlib.Path(sys.executable), "app")
    assert not (local / "lakefs-tags.json").exists()
    db = pathlib.Path(store.uri[len("sqlite:///"):]) if store.uri.startswith("sqlite:") else store.folder / "mlruns"
    assert db.exists()
    (local / "lakefs-tags.json").write_text('{"outputs-app": {"model-x-v1": "kept"}}')
    mlflowlocal.prepare(local, pathlib.Path(sys.executable), "app")      # the same store again: the tags stay
    assert (local / "lakefs-tags.json").exists()


def test_a_failed_preparation_falls_back_to_the_store_the_steps_python_can_open(tmp_path, monkeypatch, capsys):
    from kaos_lib.studio import proc
    real = proc.run

    def run_(argv, **kw):
        if str(argv[1]).endswith("mlflowstore.py"):
            return proc.Result(1, "", "Traceback ...\nBoom: no store")
        return real(argv, **kw)
    monkeypatch.setattr(proc, "run", run_)
    import sys
    store = mlflowlocal.prepare(tmp_path / "local", pathlib.Path(sys.executable), "app")
    expected = "sqlite:" if HAS_SQL else "file:"
    assert store.uri.startswith(expected) and "Boom: no store" in capsys.readouterr().err
    monkeypatch.setattr(mlflowlocal, "_has_sql", lambda py: False)
    assert mlflowlocal.prepare(tmp_path / "other", pathlib.Path(sys.executable), "app").uri.startswith("file:")


def test_the_local_store_is_under_the_ignored_local_folder(repo, capsys):
    assert cli.main(["step", "run", "data-summary", str(repo), "--mlflow-local"]) == 0
    assert (repo / ".kaos/local/.gitignore").read_text() == "*\n" and _store(repo).is_dir()


def test_the_platform_service_note_leaves_out_what_the_flag_sets(repo, capsys):
    (repo / "steps/data_summary/app/entry.py").write_text(
        'import os\nprint("uri:", os.environ.get("MLFLOW_TRACKING_URI", "unset"))\n')
    cli.main(["step", "run", "data-summary", str(repo), "--mlflow-local"])
    out = capsys.readouterr().out
    assert "which only the platform sets" not in out and ("uri: sqlite:" in out or "uri: file:" in out)


# ------------------------------------------------------------------ the NOTE without the flag
NOTE = "NOTE: MLflow writes from this step go to the project's MLflow. Add --mlflow-local to keep them on this machine."


@pytest.mark.parametrize("source", ["import mlflow\n", "from mlflow.tracking import MlflowClient\n",
                                    "from kaos_lib import mlflow as tracking\n", "import kaos_lib.mlflow\n",
                                    "from kaos_lib.mlflow import mlflow\n", "import os, mlflow.pyfunc\n"])
def test_a_step_that_uses_mlflow_is_found_by_its_source(tmp_path, source):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/helpers.py").write_text(source)
    assert mlflowlocal.uses_mlflow(tmp_path)


@pytest.mark.parametrize("source", ["import os\n", "x = 'import mlflow'\n", "from kaos_lib import step\n",
                                    "import mlflowish\n", "def broken(:\n"])
def test_a_step_without_mlflow_is_not_flagged(tmp_path, source):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/entry.py").write_text(source)
    (tmp_path / ".venv/lib").mkdir(parents=True)
    (tmp_path / ".venv/lib/mlflow_user.py").write_text("import mlflow\n")      # an environment is not the step's code
    assert not mlflowlocal.uses_mlflow(tmp_path)


def test_the_note_is_printed_once_when_the_step_uses_mlflow_and_the_flag_is_absent(repo, capsys):
    (repo / "steps/data_summary/app/helpers.py").write_text("import mlflow\n")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    out, err = capsys.readouterr()
    assert (out + err).count(NOTE) == 1 and (out + err).index(NOTE) < (out + err).index("Running data-summary")
    assert "MLflow output kept" not in out and not (repo / ".kaos/local/mlflow").exists()


def test_the_note_is_not_printed_with_the_flag_or_without_mlflow(repo, capsys):
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert NOTE not in "".join(capsys.readouterr())
    (repo / "steps/data_summary/app/helpers.py").write_text("import mlflow\n")
    assert cli.main(["step", "run", "data-summary", str(repo), "--mlflow-local"]) == 0
    assert NOTE not in "".join(capsys.readouterr())


# ------------------------------------------------------------------ kaos_lib.mlflow.mlflow() with the marker
@pytest.fixture
def marked(tmp_path, monkeypatch):
    """The environment `--mlflow-local` gives a step, and a credential chain that fails the test if it is asked."""
    store = tmp_path / "mlflow"
    uri = "sqlite:///" + (store / "mlflow.db").as_posix()
    monkeypatch.setenv(kmlflow.LOCAL_ENV, str(store))
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", uri)
    monkeypatch.setattr(kmlflow.TokenSource, "token", lambda self: pytest.fail("the credential chain was asked"))
    monkeypatch.setattr(kmlflow.trackertoken, "watch", lambda: pytest.fail("the token file was watched"))
    return uri


@pytest.fixture
def fake_mlflow(monkeypatch):
    import sys
    import types
    calls = {}

    class Client:
        def __init__(self, tracking_uri=None, registry_uri=None):
            self.tracking_uri, self.registry_uri = tracking_uri, registry_uri

    module = types.ModuleType("mlflow")
    module.set_tracking_uri = lambda uri: calls.setdefault("uri", uri)
    module.set_registry_uri = lambda uri: calls.setdefault("registry", uri)
    tracking = types.ModuleType("mlflow.tracking")
    tracking.MlflowClient = Client
    module.tracking = tracking
    monkeypatch.setitem(sys.modules, "mlflow", module)
    monkeypatch.setitem(sys.modules, "mlflow.tracking", tracking)
    return calls


def test_mlflow_with_the_marker_puts_the_local_address_in_the_environment_for_child_processes(
        marked, fake_mlflow, monkeypatch, tmp_path):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.internal")
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", "http://mlflow.internal")
    uri = kmlflow.mlflow().tracking_uri
    assert os.environ["MLFLOW_TRACKING_URI"] == os.environ["MLFLOW_REGISTRY_URI"] == uri
    assert uri.startswith("sqlite:///")


def test_mlflow_with_the_marker_uses_the_local_store_and_no_credential(marked, fake_mlflow, capsys):
    client = kmlflow.mlflow()
    assert client.tracking_uri == client.registry_uri == fake_mlflow["uri"] == fake_mlflow["registry"] == marked
    assert "MLFLOW_TRACKING_AUTH" not in os.environ
    assert capsys.readouterr().err == ""


def test_mlflow_with_the_marker_overrides_a_platform_address_with_one_note(marked, fake_mlflow, capsys):
    client = kmlflow.mlflow("https://mlflow.example", token="ignored")
    assert client.tracking_uri == marked
    err = capsys.readouterr().err
    assert err.count("NOTE:") == 1 and "https://mlflow.example is not used" in err and "--mlflow-local" in err


def test_mlflow_with_the_marker_takes_the_same_local_address_quietly(marked, fake_mlflow, capsys):
    assert kmlflow.mlflow(marked).tracking_uri == marked and capsys.readouterr().err == ""


def test_mlflow_with_the_marker_and_no_local_address_uses_sqlite_in_the_marked_folder(marked, fake_mlflow, monkeypatch,
                                                                                      tmp_path):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.internal")     # a stray platform value never wins
    assert kmlflow.mlflow().tracking_uri == "sqlite:///" + (tmp_path / "mlflow/mlflow.db").as_posix()


def test_the_credential_chain_refuses_in_a_local_store_run(tmp_path, monkeypatch):
    """Nothing in a `--mlflow-local` run may reach the platform: a request that asks for a bearer says why not."""
    monkeypatch.setenv(kmlflow.LOCAL_ENV, str(tmp_path))
    monkeypatch.setenv("MLFLOW_TRACKING_TOKEN", "would-be-sent")
    with pytest.raises(kmlflow.AuthError, match="--mlflow-local"):
        kmlflow.token()


REAL_SCRIPT = """import json, sys
from kaos_lib import mlflow as kmlflow
kmlflow.TokenSource.token = lambda self: sys.exit("the credential chain was asked")
import mlflow
from mlflow.tracking import MlflowClient
client = kmlflow.mlflow()
mlflow.set_experiment("local-e2e")
with mlflow.start_run() as active:
    mlflow.log_metric("loss", 0.5)
client.create_registered_model("m")
version = client.create_model_version("m", active.info.artifact_uri, active.info.run_id)
client.set_model_version_tag("m", version.version, "k", "v")
uri = mlflow.get_tracking_uri()
again = MlflowClient(tracking_uri=uri, registry_uri=uri)
print(json.dumps({"uri": uri, "metrics": again.get_run(active.info.run_id).data.metrics,
                  "tags": again.get_model_version("m", version.version).tags, "artifacts": active.info.artifact_uri}))
"""


def test_real_mlflow_with_the_marker_logs_and_registers_in_the_local_store(tmp_path):
    """With the environment `--mlflow-local` gives a step (its own process, as a step is): a run, a metric, a model
    version and its tag are written and read back from the local store, with no credential asked."""
    import subprocess
    import sys
    pytest.importorskip("mlflow")
    store = mlflowlocal.prepare(tmp_path / "local", pathlib.Path(sys.executable), "local-e2e")
    env = {**os.environ, **store.env()}
    for name in ("MLFLOW_TRACKING_TOKEN", "MLFLOW_TRACKING_AUTH", "MLFLOW_TRACKING_TOKEN_FILE"):
        env.pop(name, None)
    done = subprocess.run([sys.executable, "-c", REAL_SCRIPT], env=env, capture_output=True, text=True, cwd=tmp_path)
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert seen["uri"] == store.uri and seen["metrics"] == {"loss": 0.5} and seen["tags"] == {"k": "v"}
    assert seen["artifacts"].startswith(store.folder.as_uri())
    assert not (tmp_path / "mlruns").exists() and not (tmp_path / "mlflow.db").exists()


def test_the_end_line_and_the_note_are_one_line_each():
    store = mlflowlocal.LocalStore(pathlib.Path("/x/.kaos/local/mlflow"), "sqlite:////x/.kaos/local/mlflow/mlflow.db")
    assert mlflowlocal.kept_line(store) == ("MLflow output kept in .kaos/local/mlflow. See it with: mlflow ui "
                                            "--backend-store-uri sqlite:////x/.kaos/local/mlflow/mlflow.db")
    assert "\n" not in mlflowlocal.NOTE and envallow.leaked({}) == []
