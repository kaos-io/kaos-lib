"""Prepare the MLflow store of `kaosctl step run --mlflow-local`, with the step's own Python, before the step starts.

Why: the store must be one the step's MLflow can open, and what the step logs must land in it, not in an `./mlruns`
folder inside the step's folder (MLflow's default for artifacts when there is no server). So this script, run with the
step's Python, picks the kind of store that Python supports (SQLite when it has SQLAlchemy and Alembic, as the full
`mlflow` package brings; else a folder, which the `mlflow-skinny` client supports, model registry included) and creates
the experiment of the step context with its artifacts in the store. It prints one JSON line: `{"uri": ..., ...}`.

Usage: python mlflowstore.py <store folder> <experiment>
Standard library only, and MLflow when the step's Python has it.
"""
import importlib.util
import json
import os
import pathlib
import sys
import urllib.parse

ARTIFACT_ROOT_ENV = "_MLFLOW_SERVER_ARTIFACT_ROOT"   # MLflow's default artifact root for a database store (3.10+)


def _has(module):
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _installed(name):
    from importlib.metadata import PackageNotFoundError, version
    try:
        version(name)
        return True
    except PackageNotFoundError:
        return False


def main(folder, experiment):
    store = pathlib.Path(folder)
    artifacts = store / "artifacts"
    if _has("sqlalchemy") and _has("alembic"):
        uri = "sqlite:///" + (store / "mlflow.db").as_posix()
    else:
        uri = (store / "mlruns").as_uri()
    answer = {"uri": uri}
    try:
        from importlib.metadata import version
        answer["mlflow"] = next((version(name) for name in ("mlflow", "mlflow-skinny") if _installed(name)), None)
    except Exception:  # noqa: BLE001 - the version is only advice
        pass
    if experiment and _has("mlflow"):
        os.environ.update({"MLFLOW_TRACKING_URI": uri, "MLFLOW_REGISTRY_URI": uri, "MLFLOW_ALLOW_FILE_STORE": "true",
                           ARTIFACT_ROOT_ENV: artifacts.as_uri()})
        try:
            from mlflow.tracking import MlflowClient
            client = MlflowClient(tracking_uri=uri, registry_uri=uri)
            if client.get_experiment_by_name(experiment) is None:
                client.create_experiment(experiment, artifact_location=artifacts.as_uri() + "/"
                                         + urllib.parse.quote(experiment, safe=""))
            answer["experiment"] = experiment
        except Exception as exc:  # noqa: BLE001 - the step still runs; kaosctl prints why
            answer["error"] = f"{exc.__class__.__name__}: {exc}"[:500]
    print(json.dumps(answer))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
