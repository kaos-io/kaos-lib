"""A step that logs, registers or loads a model through MLflow names it in its result (PRD kaos#2777 AC-26):
``writes`` gets the model, ``reads`` gets the registered model it loaded. Entries are only added."""
import importlib
import json
import sys

import pathlib

import pytest

from kaos_lib import frameworks, lock, step

FIXTURES = pathlib.Path(__file__).with_name("contract_fixtures")

FAKE_MLFLOW = {
    "mlflow/__init__.py": "",
    "mlflow/tracking/__init__.py": "",
    "mlflow/tracking/_model_registry/__init__.py": "",
    "mlflow/tracking/_model_registry/fluent.py": '''
class ModelVersion:
    def __init__(self, name, version): self.name, self.version = name, version
def _register_model(model_uri, name, await_registration_for=300, *, tags=None):
    if name == "bad":
        raise RuntimeError("registry down")
    return ModelVersion(name, 3)
def register_model(model_uri, name):
    return _register_model(model_uri, name)
''',
    "mlflow/tracking/artifact_utils.py": '''
def _download_artifact_from_uri(artifact_uri, output_path=None):
    return "/tmp/" + artifact_uri.replace("/", "_").replace(":", "_")
''',
    "mlflow/models/__init__.py": "",
    "mlflow/models/model.py": '''
import mlflow.tracking._model_registry.fluent as registry
class ModelInfo:
    def __init__(self, uri, run_id, version=None):
        self.model_uri, self.run_id, self.registered_model_version = uri, run_id, version
class Model:
    @classmethod
    def log(cls, artifact_path, registered_model_name=None, run_id="run-1"):
        version = None
        if registered_model_name is not None:
            version = registry._register_model("models:/m-1", registered_model_name).version
        return ModelInfo("models:/m-%s" % run_id, run_id, version)   # MLflow 3: a logged model is models:/m-<id>
''',
    "mlflow/flavor.py": '''
from mlflow.tracking.artifact_utils import _download_artifact_from_uri
from mlflow.models.model import Model
def log_model(artifact_path, **kwargs):
    return Model.log(artifact_path, **kwargs)
def load_model(model_uri):
    return _download_artifact_from_uri(model_uri)
''',
}


@pytest.fixture
def mlflow(tmp_path, monkeypatch):
    for rel, body in FAKE_MLFLOW.items():
        f = tmp_path / "fw" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path / "fw"))
    for name in [m for m in sys.modules if m == "mlflow" or m.startswith("mlflow.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(frameworks, "_patched", {})
    lock.reset()
    frameworks.install()
    yield importlib.import_module("mlflow.flavor")
    lock.reset()
    if frameworks._finder in sys.meta_path:
        sys.meta_path.remove(frameworks._finder)
    for name in [m for m in sys.modules if m == "mlflow" or m.startswith("mlflow.")]:
        del sys.modules[name]


def writes():
    return [w.as_dict() for w in lock.current().writes]


def reads():
    return [r.as_dict() for r in lock.current().reads]


def test_a_logged_model_is_written_under_its_uri(mlflow):
    info = mlflow.log_model("model")
    assert info.model_uri == "models:/m-run-1"                        # what MLflow returns is untouched
    assert writes() == [{"name": "models:/m-run-1", "type": "model", "repo": "mlflow", "commit": "run-1"}]
    assert reads() == []


def test_a_registered_model_is_written_as_models_name_version_once(mlflow):
    info = mlflow.log_model("model", registered_model_name="churn")
    assert info.registered_model_version == 3
    mlflow.log_model("model", registered_model_name="churn")           # the same entry twice is one
    assert writes() == [{"name": "models:/churn/3", "type": "model", "repo": "mlflow", "commit": "3"}]


def test_a_failed_registration_adds_nothing_and_still_raises(mlflow):
    with pytest.raises(RuntimeError, match="registry down"):
        mlflow.log_model("model", registered_model_name="bad")
    assert writes() == []


def test_register_model_called_directly_is_written(mlflow):
    importlib.import_module("mlflow.tracking._model_registry.fluent").register_model("runs:/r/m", "fraud")
    assert [w["name"] for w in writes()] == ["models:/fraud/3"]


def test_loading_a_registered_model_is_a_read(mlflow):
    path = mlflow.load_model("models:/churn/3")                     
    assert path.endswith("models__churn_3")
    assert reads() == [{"name": "models:/churn/3", "repo": "mlflow", "owner": None, "ref": "models:/churn/3",
                        "commit": "3"}]
    assert writes() == []
    assert lock.current().tags() == {}                                 # a model is not a dataset tag


def test_loading_something_else_is_no_read(mlflow):
    mlflow.load_model("runs:/run-1/model")
    assert reads() == []


def test_latest_records_latest_not_a_version(mlflow):
    mlflow.load_model("models:/churn/latest")
    assert reads()[0]["name"] == "models:/churn/latest" and reads()[0]["commit"] == "latest"


def test_a_model_loaded_through_an_alias_keeps_the_uri_it_was_asked_by(mlflow):
    mlflow.load_model("models:/churn@champion")
    assert reads()[0]["name"] == "models:/churn@champion" and reads()[0]["commit"] == "models:/churn@champion"


def test_flavors_imported_before_kaos_lib_are_hooked_too(mlflow, tmp_path):
    if frameworks._finder in sys.meta_path:
        sys.meta_path.remove(frameworks._finder)
    for name in [m for m in sys.modules if m == "mlflow" or m.startswith("mlflow.")]:
        del sys.modules[name]
    frameworks._patched.clear()
    flavor = importlib.import_module("mlflow.flavor")                  # bound the plain function
    frameworks.install()
    flavor.load_model("models:/late/1")
    assert [r["name"] for r in reads()] == ["models:/late/1"]


def test_a_failing_load_is_no_read_and_still_raises(mlflow):
    utils = sys.modules["mlflow.tracking.artifact_utils"]

    def boom(*args, **kwargs):
        raise RuntimeError("no such model")
    utils._download_artifact_from_uri = boom
    frameworks._patch_mlflow_download(utils)                           # hook a function that fails
    with pytest.raises(RuntimeError):
        utils._download_artifact_from_uri("models:/gone/1")
    assert reads() == []


@pytest.fixture
def started(tmp_path, monkeypatch):
    work = tmp_path / "work"
    monkeypatch.setattr(step, "WORK", str(work))
    monkeypatch.setattr(step, "RESULT_FILE", str(work / "output" / "kaos-result.json"))
    monkeypatch.setattr(sys, "exit", sys.exit)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(frameworks, "_ended_runs", [])
    monkeypatch.setattr(frameworks, "_mlflow_run_id", lambda: None)
    monkeypatch.setenv(step.ENV, (FIXTURES / "context-escapes.wire").read_text())     # a step that produces nothing
    yield work
    step.stop()


def result_of(work):
    return json.loads((work / "output" / "kaos-result.json").read_text())


def test_the_step_result_names_the_models_it_read_and_wrote(mlflow, started):
    step.start()
    mlflow.load_model("models:/base/7")
    mlflow.log_model("model", registered_model_name="churn")
    step.result(auc=0.9)
    body = result_of(started)
    assert [r["name"] for r in body["reads"]] == ["models:/base/7"]
    assert [w["name"] for w in body["writes"]] == ["models:/churn/3"]
    assert body["values"] == {"auc": 0.9}


def test_a_step_without_mlflow_has_the_result_it_always_had(started):
    step.start()
    step.result(n=1)
    assert result_of(started) == {"version": 1, "status": "ok", "values": {"n": 1}, "reads": [], "writes": []}
