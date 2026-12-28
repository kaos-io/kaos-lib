"""`kaosctl step run --mlflow-local`: keep every MLflow write of a local step run on this machine.

Why: a local run is a test. Without the flag, what a step sends to MLflow (runs, metrics, artifacts, registered
models) goes to the project's real MLflow, where a model version of a test points at a lakeFS commit that exists only
on the laptop. With the flag the step gets a store in `.kaos/local/mlflow` (git-ignored, like all of `.kaos/local`)
through its environment: `MLFLOW_TRACKING_URI` and `MLFLOW_REGISTRY_URI` name the store, and `KAOS_MLFLOW_LOCAL` tells
`kaos_lib.mlflow.mlflow()` to use it and to ask for no credential. Plain `import mlflow` code gets it the same way.
Without the flag nothing changes but one NOTE when the step's code uses MLflow.
"""
from __future__ import annotations

import ast
import json
import os
import pathlib
import sys
from dataclasses import dataclass

from .. import localrun
from ..mlflow import LOCAL_ENV as MARKER_ENV
from . import envallow, proc
from .constants import LOCAL_DIR

STORE_DIR = "mlflow"                 # in .kaos/local
ARTIFACTS_DIR = "artifacts"
PREPARE = pathlib.Path(__file__).with_name("mlflowstore.py")
PREPARE_TIMEOUT_SECONDS = 300        # the first run creates the database tables
SCAN_MAX_FILES = 300
# MLflow takes the default artifact root of a SQLite store from `_MLFLOW_SERVER_ARTIFACT_ROOT` since 3.10; before, an
# experiment the step creates under another name than the prepared one keeps its artifacts in ./mlruns of the step's
# folder (a WARNING says so). MLflow offers no other way to set it without a server.
ARTIFACT_ROOT_SINCE = (3, 10)

NOTE = ("NOTE: MLflow writes from this step go to the project's MLflow. Add --mlflow-local to keep them on this "
        "machine.")


@dataclass(frozen=True)
class LocalStore:
    """The store of a run: its folder (absolute) and the address MLflow opens it with."""
    folder: pathlib.Path
    uri: str

    def env(self) -> dict:
        """What the step's environment gets so that every MLflow write of it lands in the store."""
        env = {"MLFLOW_TRACKING_URI": self.uri, "MLFLOW_REGISTRY_URI": self.uri, MARKER_ENV: str(self.folder),
               # where MLflow puts the artifacts of an experiment the step creates itself (a database store, MLflow 3.10+)
               "_MLFLOW_SERVER_ARTIFACT_ROOT": (self.folder / ARTIFACTS_DIR).as_uri()}
        if self.uri.startswith("file:"):
            env["MLFLOW_ALLOW_FILE_STORE"] = "true"      # MLflow 3 refuses a folder store unless asked
        return env


def _has_sql(py: pathlib.Path) -> bool:
    """Whether the step's Python can open a SQLite store (SQLAlchemy and Alembic, as the full `mlflow` brings)."""
    return proc.run([str(py), "-c", "import sqlalchemy, alembic"], timeout=60).ok


def _version(text: str) -> tuple:
    try:
        return tuple(int(part) for part in text.split(".")[:2])
    except ValueError:
        return ()


def prepare(local: pathlib.Path, py: pathlib.Path, experiment: str) -> LocalStore:
    """Make the store in `local/mlflow` and create the step context's experiment there, with the step's Python.
    A failure of that is one WARNING: the step still runs against the store."""
    folder = (pathlib.Path(local) / STORE_DIR).resolve()
    if not (folder / "mlflow.db").exists() and not (folder / "mlruns").exists():
        localrun.forget_tags(pathlib.Path(local))       # a new registry: its version 1 is not the one a kept tag names
    (folder / ARTIFACTS_DIR).mkdir(parents=True, exist_ok=True)
    done = proc.run([str(py), str(PREPARE), str(folder), experiment or ""],
                    env={**envallow.allowed(os.environ), "PYTHONUNBUFFERED": "1"}, cwd=folder,
                    timeout=PREPARE_TIMEOUT_SECONDS)
    try:
        answer = json.loads(done.stdout.strip().splitlines()[-1]) if done.ok else {}
    except (ValueError, IndexError):
        answer = {}
    if not isinstance(answer, dict) or not answer.get("uri"):
        reason = (done.stderr or done.stdout).strip().splitlines()[-1:] or [f"exit code {done.returncode}"]
        default = ("sqlite:///" + (folder / "mlflow.db").as_posix()) if _has_sql(py) else (folder / "mlruns").as_uri()
        print(f"WARNING: the local MLflow store could not be prepared ({reason[0]}); the step uses {default}.",
              file=sys.stderr)
        return LocalStore(folder, default)
    version = _version(str(answer.get("mlflow") or ""))
    if answer["uri"].startswith("sqlite:") and version and version < ARTIFACT_ROOT_SINCE:
        print(f"WARNING: MLflow {answer['mlflow']} in the step's Python keeps the artifacts of an experiment the step "
              f"names itself in ./mlruns of the step's folder; only the experiment {experiment} keeps them in "
              f"{LOCAL_DIR}/{STORE_DIR}. MLflow 3.10 or later keeps all of them there.", file=sys.stderr)
    if answer.get("error"):
        print(f"WARNING: the experiment {experiment} could not be created in the local MLflow store "
              f"({answer['error']}); the step creates it itself.", file=sys.stderr)
    return LocalStore(folder, answer["uri"])


def kept_line(store: LocalStore) -> str:
    """The line printed after the result: where the output is and how to look at it."""
    prefix = "MLFLOW_ALLOW_FILE_STORE=true " if store.uri.startswith("file:") else ""
    return (f"MLflow output kept in {LOCAL_DIR}/{STORE_DIR}. See it with: {prefix}mlflow ui --backend-store-uri "
            f"{store.uri}")


def _imports_mlflow(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "mlflow" or alias.name.startswith("kaos_lib.mlflow"):
                    return True
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            top = node.module.split(".")
            if top[0] == "mlflow" or node.module.startswith("kaos_lib.mlflow"):
                return True
            if node.module == "kaos_lib" and any(a.name == "mlflow" for a in node.names):
                return True
    return False


def uses_mlflow(step_dir: pathlib.Path, max_files: int = SCAN_MAX_FILES) -> bool:
    """Whether the step's own code imports MLflow (`mlflow`, or `kaos_lib.mlflow`): its `.py` files are read, never
    run. Folders whose name starts with a dot (its `.venv`) and `__pycache__` are not the step's code."""
    seen = 0
    for top, dirs, files in os.walk(step_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("__pycache__", "site-packages"))
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            seen += 1
            if seen > max_files:
                return False
            try:
                tree = ast.parse(pathlib.Path(top, name).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
                continue
            if _imports_mlflow(tree):
                return True
    return False
