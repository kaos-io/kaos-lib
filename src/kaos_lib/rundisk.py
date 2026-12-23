"""The run disk: one disk that every cloud step of a pipeline run mounts, one step after the other.

``$KAOS_RUN_DISK`` names its folder; this module is the only place that reads it. Without it (a laptop, an HPC (Slurm)
site, a run without a disk) every function here does nothing and kaos-lib works as it does without a run disk.

The steps of a run may have different users and share one group, and the disk moves from machine to machine: what the
library leaves on it is open to the group.
"""
from __future__ import annotations

import errno
import os
import pathlib
import shutil
from typing import Optional

from .errors import RunDiskFull, StepError

DISK_ENV, SIZE_ENV = "KAOS_RUN_DISK", "KAOS_RUN_DISK_SIZE"
FOLDER_MODE, FILE_MODE = 0o2775, 0o664


def run_disk() -> Optional[pathlib.Path]:
    """The folder of the run disk; None when the run has none."""
    raw = os.environ.get(DISK_ENV)
    return pathlib.Path(raw) if raw and os.path.isdir(raw) else None


def size_label() -> str:
    """The size of the run disk for messages (``600Gi``); empty when it is not known."""
    return os.environ.get(SIZE_ENV) or ""


def on_disk(path) -> bool:
    """Whether ``path`` (it need not exist) is inside the run disk, links followed."""
    disk = run_disk()
    return disk is not None and pathlib.Path(path).resolve().is_relative_to(disk.resolve())


def step_root(step: str) -> Optional[pathlib.Path]:
    """The folder of the step on the run disk; None without a run disk. Its folders are emptied at each attempt, so it
    is never another step's: a name that is not one folder, or a link in its place, is refused."""
    disk = run_disk()
    if disk is None:
        return None
    if step in ("", ".", "..") or "/" in step:
        raise StepError(f"the step name {step!r} is not a folder name, so the step has no place on the run disk.")
    root = disk / "steps" / step
    if root.resolve() != disk.resolve() / "steps" / step:
        raise StepError(f"{root} is a link, and the folder of a step must be a real folder. Nothing was changed.")
    return root


def _open(path) -> None:
    if os.path.islink(path):
        return
    mode = FOLDER_MODE if os.path.isdir(path) else FILE_MODE
    if os.stat(path).st_mode & 0o7777 != mode:       # only the owner may set it: leave what is already right
        os.chmod(path, mode)


def open_to_group(path) -> None:
    """Give a file or a folder tree the library just created the modes of the run disk (folders 2775, files 664), so
    that the next step, another user of the same group, can use it. Nothing happens to a path that is not on it."""
    if not on_disk(path):
        return
    _open(path)
    for parent, folders, files in os.walk(path):
        for name in folders + files:
            _open(os.path.join(parent, name))


def make_dirs(folder: pathlib.Path, exist_ok: bool = True) -> None:
    """``mkdir -p``; on the run disk every folder it makes is open to the group."""
    made = []
    if on_disk(folder):
        made = [p for p in (folder, *folder.parents) if not p.exists()]
    folder.mkdir(parents=True, exist_ok=exist_ok)
    for path in made:
        _open(path)


def sweep_parts(cache: pathlib.Path) -> None:
    """Remove the half-written copies (``*.part-*``) a killed step left in the dataset cache. The steps of a run with a
    disk run one at a time, so none is in use. A cache that is not on the run disk is left alone (other processes may be
    downloading into it), and so is everything inside a finished copy."""
    from .layouts.local import marker_file

    def sweep(folder: pathlib.Path, depth: int) -> None:      # [<owner>/]<repo>/<commit>
        try:
            found = [p for p in folder.iterdir() if p.is_dir() and not p.is_symlink() and not marker_file(p).exists()]
        except OSError:                                      # not there, or not readable: nothing to remove
            return
        for path in found:
            if depth and ".part-" in path.name:
                shutil.rmtree(path, ignore_errors=True)
            elif depth < 2:
                sweep(path, depth + 1)

    if on_disk(cache):
        sweep(cache, 0)


def full_disk_error(exc: BaseException) -> Optional[RunDiskFull]:
    """The one message for "no space left" on a run with a run disk; None for any other error and without a disk."""
    disk = run_disk()
    if disk is None or not isinstance(exc, OSError):
        return None
    # shutil.copytree gathers the failures of its files into one error that has no errno, only their texts
    if exc.errno != errno.ENOSPC and not (isinstance(exc, shutil.Error) and f"[Errno {errno.ENOSPC}]" in str(exc)):
        return None
    size = f" ({size_label()})" if size_label() else ""
    return RunDiskFull(f"run disk full: {disk}{size} has no space left. Start the run again with a larger run disk.")
