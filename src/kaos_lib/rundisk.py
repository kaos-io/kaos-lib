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
import time
from typing import Optional

from .errors import RunDiskFull, StepError

DISK_ENV, SIZE_ENV = "KAOS_RUN_DISK", "KAOS_RUN_DISK_SIZE"
FOLDER_MODE, FILE_MODE = 0o2775, 0o664
STALE_PART_SECONDS = 600               # a half-written copy in which nothing changed for this long is nobody's
CHAIN_MAX = 10                         # how many errors behind an error are looked at
FULL_BELOW = 64 * 1024 * 1024          # bytes free on the run disk under which it counts as full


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
    now = os.stat(path).st_mode & 0o7777
    # A file may be a hard link to the step's own file: it only gets bits, it loses none.
    mode = FOLDER_MODE if os.path.isdir(path) else now | FILE_MODE
    if now != mode:                                  # only the owner may set it: leave what is already right
        os.chmod(path, mode)


def open_to_group(path) -> None:
    """Give a file or a folder tree the library just created the modes of the run disk (folders 2775, files at least
    664: a bit a file has stays), so that the next step, another user of the same group, can use it. Nothing happens to
    a path that is not on it."""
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


def _last_change(tree: pathlib.Path) -> float:
    """When the folder or anything in it was last modified; OSError when it changes while it is read."""
    def stop(exc):
        raise exc

    times = [os.lstat(tree).st_mtime]
    for parent, folders, files in os.walk(tree, onerror=stop):
        times += [os.lstat(os.path.join(parent, name)).st_mtime for name in folders + files]
    return max(times)


def sweep_parts(cache: pathlib.Path, now: Optional[float] = None) -> None:
    """Remove the half-written copies (``*.part-*``) a killed step left in the dataset cache: those in which nothing
    changed for ``STALE_PART_SECONDS`` before ``now`` (default: the time it is), since another process may still be
    downloading. A cache that is not on the run disk is left alone, and so is everything inside a finished copy."""
    from .layouts.local import marker_file
    now = time.time() if now is None else now

    def stale(part: pathlib.Path) -> bool:
        try:
            return now - _last_change(part) > STALE_PART_SECONDS
        except OSError:                                      # someone is at work in it
            return False

    def sweep(folder: pathlib.Path, depth: int) -> None:      # [<owner>/]<repo>/<commit>
        try:
            found = [p for p in folder.iterdir() if p.is_dir() and not p.is_symlink() and not marker_file(p).exists()]
        except OSError:                                      # not there, or not readable: nothing to remove
            return
        for path in found:
            if depth and ".part-" in path.name:
                if stale(path):
                    shutil.rmtree(path, ignore_errors=True)
            elif depth < 2:
                sweep(path, depth + 1)

    if on_disk(cache):
        sweep(cache, 0)


def _no_space_for(exc: BaseException) -> Optional[list]:
    """The paths that could not be written because a disk is full, empty when the error names none; None when ``exc`` is
    another error."""
    if isinstance(exc, shutil.Error):    # copytree gathers its files' failures as (from, to, text), with no errno
        failed = exc.args[0] if exc.args and isinstance(exc.args[0], list) else []
        told = [f for f in failed if isinstance(f, (tuple, list)) and len(f) == 3]    # anyone may raise it, with anything
        return [os.fsdecode(to) for _, to, why in told
                if f"[Errno {errno.ENOSPC}]" in str(why) and isinstance(to, (str, bytes, os.PathLike))] or None
    if not isinstance(exc, OSError) or exc.errno != errno.ENOSPC:
        return None
    name = exc.filename if exc.filename2 is None else exc.filename2        # of a copy: from, to
    return [os.fsdecode(name)] if isinstance(name, (str, bytes, os.PathLike)) else []


def name_no_space(exc: OSError, path: pathlib.Path) -> None:
    """Say in a "no space left" error that names no file (a failed write) that it was ``path``, on the run disk. For code
    that removes what it wrote before the error is judged: the space left then no longer tells."""
    if on_disk(path) and _no_space_for(exc) == []:
        exc.filename = str(path)


def full_disk_error(exc: BaseException) -> Optional[RunDiskFull]:
    """The one message for "no space left" on the run disk; None for any other error, without a run disk, and when
    another disk is the full one. An error that names no file counts when the run disk has almost nothing left.
    The step's exception hook calls it: without a run disk it does not look at the error, and it never raises."""
    disk = run_disk()
    paths = None if disk is None else _no_space_for(exc)
    if paths is None:
        return None
    try:
        full = any(on_disk(p) for p in paths) if paths else shutil.disk_usage(disk).free < FULL_BELOW
    except (OSError, ValueError, RuntimeError):              # also a path that cannot be one, or a loop of links
        return None
    if not full:
        return None
    size = f" ({size_label()})" if size_label() else ""
    return RunDiskFull(f"run disk full: {disk}{size} has no space left. Start the run again with a larger run disk.")


def chained_full_disk_error(exc: BaseException) -> Optional[RunDiskFull]:
    """``full_disk_error`` of the errors behind ``exc`` (a library that wraps a failed write in its own error): the ones
    Python's traceback shows, so not what ``from None`` hides. At most ``CHAIN_MAX`` of them, each once."""
    seen = {id(exc)}
    for _ in range(CHAIN_MAX):
        exc = exc.__cause__ if exc.__cause__ is not None else None if exc.__suppress_context__ else exc.__context__
        if exc is None or id(exc) in seen:
            return None
        seen.add(id(exc))
        full = full_disk_error(exc)
        if full:
            return full
    return None
