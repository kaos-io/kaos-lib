"""Leave an output a step has saved in the dataset cache of the run disk, so that the next step reads it there.

Only on a run disk (``rundisk``). The files are hard links to the ones the step uploaded: nothing is on the disk twice,
and the copy in the cache stays when the step empties its output folder at another attempt. The copy and its marker are
what a download of that commit makes, so the next step finds it as it finds any cached copy. Any doubt means no
copy: the next step then downloads.
"""
from __future__ import annotations

import errno
import os
import pathlib
import shutil
import sys
import tempfile
from typing import Optional

from . import datasets, layouts, rundisk
from .errors import StepError
from .layouts import local, rules
from .writer import Sealed


def record(sealed: Sealed, produce, commit: str) -> bool:
    """Put the output ``sealed`` into the cache as the copy of ``commit``, the commit the next step asks for (what
    ``promote`` returned for a model or an artifact). True when a finished copy is there. Never raises: a failure
    is one warning line and leaves nothing behind."""
    if rundisk.run_disk() is None:
        return False
    try:
        if not rundisk.on_disk(sealed.folder) or not rundisk.on_disk(local.cache_root()):
            return False
        include = _include(sealed) if produce.type == "dataset" else None
        prefix = sealed.prefix or None
        target = local.cache_dir(sealed.repo, commit, prefix)
        if not local.marker_matches(target, sealed.repo, commit, prefix, include=include):
            _copy(sealed, commit, prefix, include, target)
        return True
    except Exception as exc:  # noqa: BLE001 - the output is saved: the next step can always download it
        why = " ".join(str(exc).split())
        print(f"WARNING: output '{sealed.name}' could not be left on the run disk, so the next step will download it "
              f"({exc.__class__.__name__}: {why}).", file=sys.stderr, flush=True)
        return False


def _include(sealed: Sealed) -> Optional[list]:
    """What a step that reads this dataset downloads of it: the patterns of the layout its repository is labelled with.
    A label that names no layout known here is an error (``datasets.layout_of`` reads it as ``raw``): the image of the
    next step may know it."""
    label = sealed.client.metadata(sealed.repo).get(datasets.LABEL_TEMPLATE)
    return layouts.load(label or "raw", sealed.client).include


def _copy(sealed: Sealed, commit: str, prefix: Optional[str], include: Optional[list], target: pathlib.Path) -> None:
    if target.exists():                      # a step may be reading it, or it holds files of the user's
        raise StepError(f"{target} is there and is not a finished copy")
    sizes = {path[len(sealed.prefix):]: size for path, (size, _) in sealed.files.items()
             if include is None or any(rules.matches(g, path) for g in include)}
    if not sizes:
        raise StepError("it holds no file that its layout downloads")
    rundisk.make_dirs(target.parent)
    part = pathlib.Path(tempfile.mkdtemp(prefix=target.name + ".part-", dir=target.parent))
    try:
        rundisk.open_to_group(part)          # as in `local.fetch`: a later step may have to remove it
        for rel in sizes:
            _link(sealed.folder / rel, part / rel)
        rundisk.open_to_group(part)
        # A process of the step may still write to a file that is linked. The stamp is taken once, compared with what
        # was uploaded and written as it is: a file that changes later no longer agrees with the marker.
        stamp = local.stamp(part)
        held = {rel: size for rel, (size, _) in stamp["manifest"].items()}
        if held != sizes:
            changed = sorted(rel for rel in held.keys() | sizes.keys() if held.get(rel) != sizes.get(rel))
            raise StepError(f"{changed[0]} changed after it was uploaded")
        local.marker_file(target).unlink(missing_ok=True)     # an old one never describes the new folder
        os.replace(part, target)                              # the folder keeps its inode, so the stamp stays true
        try:
            local.write_marker(target, sealed.repo, commit, prefix, include=include, stamped=stamp)
        except BaseException:
            local.marker_file(target).unlink(missing_ok=True)
            shutil.rmtree(target, ignore_errors=True)
            raise
    finally:
        shutil.rmtree(part, ignore_errors=True)


def _link(source: pathlib.Path, dest: pathlib.Path) -> None:
    """``dest`` as another name of the file ``source``, or a copy where the system refuses the link."""
    rundisk.make_dirs(dest.parent)
    source = source.resolve()                # of a link, the file it points to: that is what was uploaded
    try:
        os.link(source, dest)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM):
            raise
        shutil.copyfile(source, dest)
