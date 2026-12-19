"""Local copies of dataset versions, shared by every layout: cache, staged dir, atomic download.

A copy is keyed by (owner, repo, commit[, prefix]) through a marker file, so a second call is free; a
dataset another project shares lives under ``<cache>/<owner>/<repo>/<commit>``, apart from the own ones
(``<cache>/<repo>/<commit>``). A staged copy (a folder under ``$KAOS_STAGED_ROOT``, HPC (Slurm) staging) that holds
the commit of the same repository and owner is used in place.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import tempfile
from typing import Optional

from ..errors import DatasetError, EmptyDataset
from ..lakefs import LakeFS
from ..transfer import download_prefixes

MARKER = ".kubecore-dataset.json"   # a copy's marker is the file beside its folder, never a file in it
STAGED_ENV, CACHE_ENV = "KAOS_STAGED_ROOT", "KUBECORE_CACHE_DIR"
STAGED_MARKER = ".kaos-ready"      # beside a staged folder, written last by whoever staged it:
                                   # {"repo", "commit", "owner", "full", optional "layout"}; kaos-lib's own (local
                                   # runs) also carries `stamp(folder)`, the platform's does not


def marker_file(directory: pathlib.Path) -> pathlib.Path:
    """The marker of the copy in ``directory``: ``<directory>.kubecore-dataset.json``, next to it. A folder a step
    reads holds only the engineer's files."""
    return directory.with_name(directory.name + MARKER)


def staged_marker(folder: pathlib.Path) -> pathlib.Path:
    """The record of a staged folder: ``<folder>.kaos-ready``, next to it."""
    return folder.with_name(folder.name + STAGED_MARKER)


def stamp(folder: pathlib.Path) -> dict:
    """What identifies the folder that is there now: its inode and device, how many files and bytes it holds, and
    ``manifest``, every file by its path below the folder (``/`` between parts) with its size. Deleting and
    re-creating a folder changes its inode, so a marker that carries the stamp belongs to one folder only."""
    st = os.stat(folder)
    manifest = {}
    for parent, _, names in os.walk(folder):
        for name in names:
            path = os.path.join(parent, name)
            manifest[os.path.relpath(path, folder).replace(os.sep, "/")] = os.lstat(path).st_size
    return {"inode": st.st_ino, "device": st.st_dev, "files": len(manifest), "bytes": sum(manifest.values()),
            "manifest": manifest}


def _change(record: dict, folder: pathlib.Path, strict: bool = False) -> Optional[str]:
    """What changed in ``folder`` since ``record`` was stamped, in a few words, or None when it is the same folder.

    A record with ``manifest``: the same inode and device, and every file it lists is there with the same size. Files
    added since (a cache a later step wrote) do not count. A record without one (kaos-lib 0.5.0rc34 and earlier):
    inode, device, file count and bytes all equal, as they were judged then. ``strict``: a file the record does not
    list counts too (the overwrite guard of ``fetch``: a folder holding a file of the user's is never deleted)."""
    try:
        st = os.stat(folder)
    except OSError:
        return "the folder is gone"
    try:
        if (record.get("inode"), record.get("device")) != (st.st_ino, st.st_dev):
            return "the folder was deleted and made again"
        manifest = record.get("manifest")
        if not isinstance(manifest, dict):
            now = stamp(folder)
            same = all(record.get(key) == now[key] for key in ("inode", "device", "files", "bytes"))
            return None if same else "its files changed"
        for path, size in manifest.items():
            if pathlib.PurePosixPath(path).is_absolute() or ".." in pathlib.PurePosixPath(path).parts:
                return "its record could not be read"      # a path outside the folder: not one kaos-lib wrote
            try:
                found = os.lstat(folder / path)
            except OSError:
                return f"{path} is missing"
            if not stat.S_ISREG(found.st_mode) and not stat.S_ISLNK(found.st_mode):
                return f"{path} is missing"
            if found.st_size != size:
                return f"{path} changed size"
        if strict:
            added = sorted(set(stamp(folder)["manifest"]) - set(manifest))
            if added:
                return f"{added[0]} was added"
        return None
    except OSError:
        return "the folder could not be read"
    except (TypeError, ValueError):
        return "its record could not be read"


def _stamped(record: dict, folder: pathlib.Path, strict: bool = False) -> bool:
    """Whether ``record`` carries the stamp of ``folder`` as it is now (see ``_change``)."""
    return _change(record, folder, strict) is None


def cache_root() -> pathlib.Path:
    """Default home of materialized datasets (``$KUBECORE_CACHE_DIR``)."""
    return pathlib.Path(os.environ.get(CACHE_ENV) or pathlib.Path.home() / ".cache" / "kubecore" / "datasets")


def cache_dir(repo: str, commit: str, prefix: Optional[str] = None, owner: Optional[str] = None) -> pathlib.Path:
    """Default folder for (owner, repo, commit, prefix); ``owner`` None is the own project."""
    base = cache_root() / owner / repo if owner else cache_root() / repo
    if not prefix:
        return base / commit
    clean = prefix.strip("/")
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", clean)[:40] + "-" + hashlib.sha1(clean.encode()).hexdigest()[:8]
    return base / f"{commit}@{tag}"


def marker_matches(directory: pathlib.Path, repo: str, commit: str, prefix: Optional[str] = None,
                   required: Optional[str] = None, owner: Optional[str] = None,
                   include: Optional[list] = None) -> bool:
    """True when ``directory`` is a finished copy of exactly (owner, repo, commit, prefix, include)."""
    try:
        m = json.loads(marker_file(directory).read_text())
    except (OSError, ValueError):
        return False
    if not directory.is_dir() or not _stamped(m, directory):    # a marker of a folder that is gone is no marker
        return False
    same = m.get("repo") == repo and m.get("commit") == commit and (m.get("prefix") or None) == (prefix or None)
    same = same and (m.get("owner") or None) == (owner or None)
    same = same and (m.get("include") or None) == (list(include) if include else None)
    return same and (required is None or (directory / required).is_file())


def _marker_belongs(directory: pathlib.Path) -> bool:
    """Whether the sibling marker is there and was written for the folder that is there now, holding exactly the files
    it lists: the guard before a copy is replaced, so a file the user added is never deleted."""
    try:
        return directory.is_dir() and _stamped(json.loads(marker_file(directory).read_text()), directory, strict=True)
    except (OSError, ValueError, AttributeError):
        return False


def restamp(directory: pathlib.Path, fetched: bool = False) -> None:
    """Write the folder's stamp into its marker again: a layout's hook adds files to the copy after it was fetched.

    ``fetched`` (the copy was just downloaded, so every file in it is the copy's or the hook's): the whole stamp. On a
    copy that is reused, the files it lists stay as they are: a file added since (a cache, a file of the user's) is
    never taken in, and only the files it lists get their size again (the hook rewrote its own entry file)."""
    path = marker_file(directory)
    marker = json.loads(path.read_text())
    now = stamp(directory)
    listed = marker.get("manifest")
    if not fetched and isinstance(listed, dict):
        manifest = {p: now["manifest"][p] for p in listed if p in now["manifest"]}
        now = {**now, "manifest": manifest, "files": len(manifest), "bytes": sum(manifest.values())}
    path.write_text(json.dumps({**marker, **now}))


def staged_info(staged: pathlib.Path) -> dict:
    """The folder's ``<folder>.kaos-ready`` record, or {} when it has none or it is not a JSON object."""
    try:
        info = json.loads(staged_marker(staged).read_text())
    except (OSError, ValueError):
        return {}
    return info if isinstance(info, dict) else {}


def staged_dir(commit: str, required: Optional[str] = None, *, repo: str,
               owner: Optional[str] = None) -> Optional[pathlib.Path]:
    """The staged copy of ``repo`` at ``commit`` (holding the ``required`` file), else None.

    On an HPC (Slurm) site the inputs of a step are copied next to the job before it starts: one folder per
    input under ``$KAOS_STAGED_ROOT``, named after the input. A folder is used only when its record
    (``<name>.kaos-ready``, beside it) names this repository, this commit and this owner (absent or null for the own project) and says
    ``"full": true``, the whole tree of the commit. Anything else (another commit, a partial copy, no record)
    is not used, and the caller downloads. The record may also name the dataset's ``layout``; a step then reads
    the copy without asking lakeFS for it.
    """
    raw = os.environ.get(STAGED_ENV)
    if not raw or not pathlib.Path(raw).is_dir():
        return None
    for staged in sorted(p for p in pathlib.Path(raw).iterdir() if p.is_dir()):
        info = staged_info(staged)
        if (info.get("commit"), info.get("owner") or None) != (commit, owner or None):
            continue
        if repo != info.get("repo") and repo not in (info.get("also_repos") or []):   # also_repos: kaos-lib's local record only
            continue
        if "inode" in info and not _stamped(info, staged):      # written by kaos-lib (a local run); the platform's has none
            continue
        if info.get("full") is True and (not required or (staged / required).is_file()):
            return staged
    return None


def staged_changed(commit: str, *, repo: str, owner: Optional[str] = None) -> Optional[tuple]:
    """``(folder, what changed)`` for a folder under ``$KAOS_STAGED_ROOT`` that a local run kept for ``repo`` at
    ``commit`` (its record carries a stamp) and that was changed since: a file it held is missing or has another
    size, the folder was made again, or it is gone while its record is still there. None otherwise. Its commit is a hash of the folder made on this machine, so
    downloading it cannot work: the caller names the step to run again instead."""
    raw = os.environ.get(STAGED_ENV)
    if not raw or not pathlib.Path(raw).is_dir():
        return None
    root = pathlib.Path(raw)
    records = {p.with_name(p.name[:-len(STAGED_MARKER)]) for p in root.glob("*" + STAGED_MARKER)
               if len(p.name) > len(STAGED_MARKER)}
    for staged in sorted({p for p in root.iterdir() if p.is_dir()} | records):
        info = staged_info(staged)
        if "inode" not in info or info.get("full") is not True:
            continue
        if (info.get("commit"), info.get("owner") or None) != (commit, owner or None):
            continue
        if repo != info.get("repo") and repo not in (info.get("also_repos") or []):
            continue
        what = _change(info, staged)
        if what:
            return staged, what
    return None


def fetch(client: LakeFS, repo: str, commit: str, prefixes, target: pathlib.Path, prefix: Optional[str] = None,
          strip: str = "", finalize=None, empty_message: str = "", owner: Optional[str] = None,
          include: Optional[list] = None, keep=None) -> None:
    """Download ``prefixes`` at ``commit`` into ``target`` atomically and write the marker.

    ``strip`` is removed from the start of every path; ``keep(path)``, when given, picks the objects;
    ``finalize(tmp_dir)`` may adjust the copy before it is published. Refuses to overwrite a non-empty
    folder that is not a kaos-lib copy. The marker records ``owner`` (None for the own project) and the
    layout's ``include`` patterns (None: the whole tree).
    """
    in_cache = cache_root() in target.parents       # ours: a copy cut short by a crash is simply fetched again
    if not in_cache and target.exists() and any(target.iterdir()) and not _marker_belongs(target):
        raise DatasetError(f"{target} is not empty and is not a kaos-lib dataset copy; pick another folder.")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=target.name + ".part-", dir=target.parent))
    try:
        if download_prefixes(client, repo, commit, prefixes, tmp, strip, keep) == 0 and empty_message:
            raise EmptyDataset(empty_message)
        if finalize:
            finalize(tmp)
        marker = {"repo": repo, "commit": commit, "prefix": prefix, "owner": owner}
        if include:
            marker["include"] = list(include)
        marker_file(target).unlink(missing_ok=True)      # no marker: not complete, until the folder is in place
        shutil.rmtree(target, ignore_errors=True)
        os.replace(tmp, target)  # atomic: a half-downloaded copy is never visible as complete
        marker_file(target).write_text(json.dumps({**marker, **stamp(target)}))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
