"""What a local run (`kaosctl step run`) made on this machine, for the code that must not send it to lakeFS.

Why: a local run uploads nothing. Each output it keeps is a folder under ``$KAOS_STAGED_ROOT`` with a record beside it,
and the commit the next step sees for it is a hash of its content, a commit lakeFS does not have. A step that tags such
a commit (a registration step links its model version to the training outputs) would get "repository not found" or
"commit not found" from the real lakeFS. So a tag on such a commit is kept here, in ``.kaos/local/lakefs-tags.json``,
and read back from here: the step's code runs unchanged, and nothing of a local test reaches the project's lakeFS.

Python standard library only.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
from typing import Optional

LOCAL_WORK_ENV = "KAOS_LOCAL_WORK"     # set by `kaosctl step run`: the folder that stands for /work
STAGED_ENV = "KAOS_STAGED_ROOT"        # where the inputs and the kept outputs are
STAGED_MARKER = ".kaos-ready"          # the record beside a staged folder
TAGS_FILE = "lakefs-tags.json"         # in .kaos/local, beside staged/: {repo: {tag: commit}}
MLFLOW_LOCAL_ENV = "KAOS_MLFLOW_LOCAL"  # set by `kaosctl step run --mlflow-local`: the folder of the local MLflow store


def active() -> bool:
    """True inside a step started by `kaosctl step run`."""
    return bool(os.environ.get(LOCAL_WORK_ENV) and os.environ.get(STAGED_ENV))


def mlflow_local() -> bool:
    """True inside a step started by `kaosctl step run --mlflow-local`."""
    return active() and bool(os.environ.get(MLFLOW_LOCAL_ENV))


def forget_tags(local: pathlib.Path) -> None:
    """Forget every tag local runs kept (``local`` is ``.kaos/local``): for a model registry made from scratch, whose
    version 1 is not the version 1 a kept tag was made for."""
    (pathlib.Path(local) / TAGS_FILE).unlink(missing_ok=True)


def local_commit(commit: Optional[str]) -> bool:
    """True when this is a local run and ``commit`` is the commit of a folder a local run on this machine kept: an
    output of a step, or an input it staged. Only kaos-lib's own records count (they carry the folder's inode); the
    records the platform writes on an HPC site name real commits and carry none."""
    if not commit or not isinstance(commit, str) or not active():
        return False
    root = pathlib.Path(os.environ[STAGED_ENV])
    try:
        records = list(root.glob("*" + STAGED_MARKER))
    except OSError:
        return False
    for record in records:
        try:
            info = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(info, dict) and "inode" in info and info.get("commit") == commit:
            return True
    return False


def tags_file() -> pathlib.Path:
    """``.kaos/local/lakefs-tags.json``: the folder of ``$KAOS_STAGED_ROOT`` is ``.kaos/local/staged``."""
    return pathlib.Path(os.environ[STAGED_ENV]).parent / TAGS_FILE


def _tags() -> dict:
    try:
        kept = json.loads(tags_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return kept if isinstance(kept, dict) else {}


def kept_tag(repo: str, tag: str) -> Optional[str]:
    """The commit a local run tagged ``tag`` in ``repo``, or None (always None outside a local run)."""
    if not active():
        return None
    found = (_tags().get(repo) or {}).get(tag)
    return found if isinstance(found, str) else None


def keep_tag(repo: str, tag: str, commit: str) -> Optional[str]:
    """Keep the tag ``tag`` on ``commit`` of ``repo`` on this machine and say so in one line. Returns the commit the
    tag already points at when it exists (a tag is never moved, as in lakeFS), else None."""
    tags = _tags()
    held = tags.setdefault(repo, {})
    if tag in held:
        return held[tag]
    held[tag] = commit
    path = tags_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(tags, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(part, path)
    print(f"local run: lakeFS tag {tag} on {repo}@{commit} kept on this machine", file=sys.stderr, flush=True)
    return None
