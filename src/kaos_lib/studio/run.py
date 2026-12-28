"""`kaosctl step run <step>`: run one step on this machine with the platform's contract (PRD-CONSOLE-1682 F-30, D-16).

Why: trying a step should not need a cluster. The step is started as the platform starts it, `python -m app.entry` with
no arguments and the step context in `$KAOS_STEP_CONTEXT`, in its own environment. What differs from the platform is
only where things are: the `/work` folder is mapped into `.kaos/local/work/<step>`, each input is a folder under
`.kaos/local/staged/` (a local folder, or a small sample of a dataset), the step's outputs are kept there too and are
never uploaded, and its result is kept in `.kaos/local/results/<step>.json` for the next step. It inherits only an
allowlisted environment (CON-16) and needs no login or network unless a sample of a dataset is asked for.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import shutil
import sys
import urllib.parse
from typing import Iterable, Optional

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

from .. import addresses, channel, datasets, lock, testing
from ..errors import KaosLibError
from ..lint.constants import STEP_KINDS
from ..lint.matrix import value_problem
from ..lint.pipeline_reader import UNKNOWN
from . import dev, envallow, kaoslib, mlflowlocal, pipeline_engine, pyenv, proc, sample, steps
from .constants import LOCAL_DIR, LOCAL_RUN_ID, OUTPUT_PRINT_CHARS
from .dev import setup_step

RESULT_NAME = "kaos-result.json"
PLATFORM_SECTIONS = ("platform", "plan")

WORKMAP = pathlib.Path(__file__).with_name("workmap.py")


def local_dir(root: pathlib.Path) -> pathlib.Path:
    """`.kaos/local` of the repository, with a `.gitignore` of `*` so nothing in it is ever committed."""
    path = root / LOCAL_DIR
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    return path


def ensure_environment(step: steps.StepInfo, args) -> pathlib.Path:
    """The step's Python: `--python` as given (nothing is built), else the step's environment in the cache folder,
    set up first (as `kaosctl dev` would) when it is not there, and set up again when it no longer holds the kaos-lib
    it should (see `environment_change`). `--offline`, or no platform kept: used as it is."""
    if args.python:
        py = pathlib.Path(os.path.abspath(args.python))      # the step starts in its own folder: a relative path would not resolve
        if not py.is_file():
            raise KaosLibError(f"--python {args.python}: no such interpreter ({py}).")
        if not proc.run([str(py), "-c", "import kaos_lib"]).ok:
            raise KaosLibError(f"--python {args.python} cannot import kaos_lib: install kaos-lib into that "
                               "environment. Nothing was changed there.")
        if not getattr(args, "offline", False):
            python_note(args.python, py, args.kaos_lib, args.context)
        return py
    py = pyenv.venv_python(pyenv.step_env(step.path))
    if not py.is_file():
        print(f"{step.name} has no environment yet: setting it up (kaosctl dev --step {step.name}) ...")
    elif getattr(args, "offline", False) or not addresses.cached_recommended():
        return py
    else:
        change = environment_change(step, args)
        if change is None:
            return py
        print(f"{step.name}: the environment is set up again: {change}")
    outcome = setup_step(step, args.kaos_lib, args.context, pyenv.find_uv())
    if outcome.status == "failed":
        raise KaosLibError(f"cannot set up the environment of {step.name}: {outcome.detail}")
    return py


def _version_of(req: Requirement) -> Optional[str]:
    """The one version a requirement names: `==X`, or the version in a registry wheel's file name; else None."""
    if req.url:
        return channel.wheel_version(req.url)
    specs = list(req.specifier)
    return specs[0].version if len(specs) == 1 and specs[0].operator in ("==", "===") else None


def _shown(requirement: Optional[str]) -> str:
    """The version a requirement names (`kaos-lib[zitadel]==1.0.0rc35` -> `1.0.0rc35`, a wheel by its file name),
    else its whole text."""
    try:
        req = Requirement(requirement or "")
    except InvalidRequirement:
        return requirement or ""
    if (req.url or "").startswith("file:"):
        return "from a path on this machine"
    return _version_of(req) or requirement or ""


def _source(text: str) -> str:
    """A choice's source without a closing remark in brackets, as it is printed inside brackets itself."""
    return re.sub(r" \([^()]*\)$", "", text)


def environment_change(step: steps.StepInfo, args) -> Optional[str]:
    """What changed since the step's environment was set up, in words, or None when it is to be used as it is. Reads
    files only (the step's, the environment's stamp, the kept recommendation): no program is started.

    Only two things set an existing environment up again: its kaos-lib was not chosen by you (the platform's
    recommendation, the Dockerfile's default, kaosctl's own version, or an older kaosctl kept no source) and the
    platform now recommends another; or this run names a kaos-lib itself (`--kaos-lib`,
    or `--context` with a `kaosLib.spec`) that the environment does not hold. A kaos-lib you chose with `kaosctl dev`
    is left alone by a plain `step run`. A kaos-lib that cannot be chosen keeps the environment as it is, unless this
    run named `--kaos-lib` or `--context`: then the error is the one `kaosctl dev` gives."""
    try:
        _, spec, text = dev.step_requirements(step, args.kaos_lib, args.context)
    except KaosLibError:
        if args.kaos_lib or args.context:
            raise
        return None
    if spec is None:                          # a step without kaos-lib does not follow the platform
        return None
    venv = pyenv.step_env(step.path)
    if pyenv.holds(venv, text):
        return None
    stamp = pyenv.read_stamp(venv)
    same_kaos_lib = "kaos_lib" in stamp and stamp["kaos_lib"] == spec.requirement
    if spec.kind not in kaoslib.CHOSEN:
        if stamp.get("kaos_lib_source") in kaoslib.CHOSEN or same_kaos_lib:
            return None
    if same_kaos_lib:
        return "its requirements changed"
    old = stamp.get("kaos_lib")
    return f"kaos-lib {_shown(old) + ' ' if old else ''}→ {_shown(spec.requirement)} ({_source(spec.source)})"


def _without_secret(url: str) -> str:
    """A URL with any user name or password taken out: a printed command never carries a credential."""
    parts = urllib.parse.urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    return urllib.parse.urlunsplit(parts._replace(netloc=host + (f":{parts.port}" if parts.port else "")))


def install_command(interpreter: str, spec: "kaoslib.KaosLibSpec") -> str:
    """The pip command that installs `spec` as a step's environment gets it: its package indexes as
    `--extra-index-url` (as in the environment's requirements file), then the requirement. No credential is in it."""
    indexes = "".join(f"--extra-index-url {_without_secret(url)} " for url in sorted(set(spec.index_urls)))
    return f'{interpreter} -m pip install {indexes}"{spec.requirement}"'


def python_note(shown: str, py: pathlib.Path, flag: Optional[str] = None, context: Optional[str] = None) -> None:
    """One NOTE when the kaos-lib of `--python` is not the one `--kaos-lib`, the context file or the platform's kept
    recommendation names (in the order `kaosctl dev` uses; nothing is read from the network). Silent when none names
    one, when it cannot be chosen, or when either version cannot be read. Never stops a run."""
    try:
        spec = kaoslib.chosen_or_recommended(flag, context)
    except KaosLibError:
        return
    if spec is None:
        return
    req = Requirement(spec.requirement)
    want = _version_of(req)
    if want is None and (req.url or not req.specifier):
        return
    out = proc.run([str(py), "-c", "from importlib.metadata import version; print(version('kaos-lib'))"], timeout=30)
    have = out.stdout.strip() if out.ok else ""
    try:
        if not have or (Version(have) == Version(want) if want else req.specifier.contains(Version(have),
                                                                                           prereleases=True)):
            return
    except InvalidVersion:
        return
    names = {"--kaos-lib": "--kaos-lib asks for", "--context": f"the context file {context} names"}.get(
        spec.kind, "your platform recommends")
    print(f"NOTE: {shown} has kaos-lib {have}; {names} {want or req.specifier}. To use it: "
          f"{install_command(shown, spec)}", file=sys.stderr)


def compose_params(root: pathlib.Path, args, local: pathlib.Path, note_existing: bool = True) -> str:
    """The composed params.yaml text: `--params-file`, else the platform's pipeline engine (fetched, checked and run
    as `kaosctl render` does)."""
    if args.params_file:
        try:
            return pathlib.Path(args.params_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise KaosLibError(f"cannot read --params-file {args.params_file}: {exc.strerror or exc}") from None
    try:
        pin = pipeline_engine.resolve_pin(getattr(args, "engine_wheel", None), args.context, root=root,
                                          offline=getattr(args, "offline", False))
    except KaosLibError as exc:
        raise KaosLibError(f"cannot compose the settings from config/: {exc}") from None
    py = pipeline_engine.ensure(root, pin, pyenv.find_uv())
    profile = pipeline_engine.profile_of(root, getattr(args, "profile", None))
    text = pipeline_engine.compose(root, py, profile, list(args.override), local / "params.yaml")
    print(f"settings composed from config/ with engine {getattr(pin, 'version', '') or '?'} "
          f"({getattr(pin, 'source', '')})", file=sys.stderr)
    if note_existing and (root / "params.yaml").is_file():
        print("NOTE: params.yaml in the app folder is not used: the settings are composed from config/. To run with "
              "that file instead, pass --params-file params.yaml.", file=sys.stderr)
    return text


def write_params(args) -> int:
    """The `kaosctl params` command: write the composed settings to a file you can read and edit. `???` values do
    not stop it (they are listed in a NOTE); the existing-params.yaml NOTE is left out, as the file is the output."""
    root = steps.repo_root(args.path)
    target = pathlib.Path(args.output)
    if not target.is_absolute():
        target = root / target
    if target.is_dir():
        raise KaosLibError(f"--output {args.output} is a folder: give a file name.")
    if target.exists() and not args.force:
        raise KaosLibError(f"{args.output} already exists: pass --force to overwrite it, or --output to write elsewhere.")
    text = compose_params(root, args, local_dir(root), note_existing=False)
    try:
        params = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise KaosLibError(f"the composed parameters are not YAML ({exc}).") from None
    if not isinstance(params, dict):
        raise KaosLibError("the composed parameters are not a mapping.")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise KaosLibError(f"cannot write {args.output}: {exc.strerror or exc}") from None
    gaps = missing_values(params, [s for s in params if s not in PLATFORM_SECTIONS])
    shown = str(target)
    if not pathlib.Path(args.output).is_absolute():
        rel = os.path.relpath(target)
        if not rel.startswith(os.pardir):
            shown = rel
    print(f"wrote {shown} ({len(params)} sections)")
    print(f"use it with: kaosctl step run <step> --params-file {shown}")
    if gaps:
        print(f"NOTE: {', '.join(gaps)} have no default in config/: fill them in the file or give --set <key>=<value>.",
              file=sys.stderr)
    return 0


def missing_values(params: dict, sections: Iterable[str]) -> list:
    """The dotted keys under the given top-level sections whose value is exactly "???" (a list index is written `.N`)."""
    found: list = []

    def walk(value, path):
        if isinstance(value, dict):
            for key, item in value.items():
                walk(item, f"{path}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}.{index}")
        elif value == "???":
            found.append(path)

    for section in sections:
        if section in params:
            walk(params[section], str(section))
    return found


def _dataset_of(params: dict, name: str) -> tuple:
    """`(repository, ref)` the config names for the input (`<repository>@<ref>`), for the ledger: what a real run
    would have pinned. A setting that holds no reference gives `dataset-<name>` at `local`."""
    value = params.get(name)
    repo, _, ref = value.rpartition("/")[2].partition("@") if isinstance(value, str) else ("", "", "")
    return repo or datasets.dataset_repo(name), ref or "local"


def stage_inputs(step: steps.StepInfo, args, params: dict, staged: pathlib.Path) -> list:
    """Put every input of the step in `staged/<name>` and return the ledger reads that name them."""
    given = {}
    for item in args.input or []:
        name, eq, value = item.partition("=")
        if not eq or not value:
            raise KaosLibError(f"--input {item!r}: write NAME=<folder> or NAME=<dataset>@<version>.")
        if name not in step.inputs:
            raise KaosLibError(f"--input {name}: {step.name} has no input '{name}'. Its inputs (inputs= in "
                               f"pipeline.py) are: {', '.join(step.inputs) or 'none'}.")
        given[name] = value
    reads = []
    for name in step.inputs:
        if name not in given:
            raise KaosLibError(f"{step.name} reads the input '{name}'. Give it with --input {name}=<folder> (a folder "
                               f"on this machine) or --input {name}=<dataset>@<version> (a small sample; needs "
                               "`kaosctl login`).")
        target, value = staged / name, given[name]
        repo, ref = _dataset_of(params, name)
        if pathlib.Path(value).is_dir():
            where = (f"the folder {value}, used where it is" if testing.staged_in_place(target, value)
                     else f"the folder {value}")
            reads.append(testing.stage_input(staged, name, value, repo, ref))
        elif "@" not in value:
            raise KaosLibError(f"--input {name}: no such folder: {value}; give a folder or <dataset>@<version>.")
        else:
            fetched = staged / f".{name}.sampling"          # the old folder stays until the sample is whole
            shutil.rmtree(fetched, ignore_errors=True)
            try:
                files, size = sample.pull_sample(value, fetched, args.sample_mb)
            except BaseException:
                shutil.rmtree(fetched, ignore_errors=True)
                raise
            shutil.rmtree(target, ignore_errors=True)
            fetched.rename(target)
            reads.append(testing.mark(target, sample.repository(value), value.partition("@")[2], sample.layout(value)))
            where = f"a sample of {value} ({files} file(s), {size // 1024} KiB)"
        print(f"  input {name}: {where}")
    return reads


def combinations(matrix: dict) -> list:
    """Every combination of the values of a step's `matrix=`, the first name changing slowest: the order of the items."""
    out = [{}]
    for axis, values in matrix.items():
        out = [{**done, axis: value} for done in out for value in values]
    return out


def matrix_items(step: steps.StepInfo) -> list:
    """The combinations of a step with `matrix=` as pipeline.py writes it; a refusal when it cannot be read."""
    if step.matrix is UNKNOWN or not isinstance(step.matrix, dict):
        raise KaosLibError(f"step '{step.name}': kaosctl cannot read matrix= in pipeline.py, because it is not written "
                           "out as values. Write it in the step() call, for example "
                           "matrix={\"lr\": [0.01, 0.001]}.")
    for axis, values in step.matrix.items():
        for value in values if isinstance(values, (list, tuple)) else ():
            problem = value_problem(f"step '{step.name}': matrix= value {value!r} of {axis!r}", value)
            if problem:
                raise KaosLibError(problem)
    return combinations(step.matrix)


def matrix_item(step: steps.StepInfo, index) -> "dict | None":
    """`{"index", "of", "values"}` of the item `kaosctl step run --matrix-index` runs; None for a step with no
    `matrix=`. A refusal that names the fix when the step needs an index and has none, or the index does not fit."""
    if step.matrix is None:
        if index is not None:
            raise KaosLibError(f"step '{step.name}' has no matrix= in pipeline.py, so --matrix-index does not apply. "
                               "Remove it, or add matrix={...} to the step.")
        return None
    items = matrix_items(step)
    last = len(items) - 1
    if index is None:
        raise KaosLibError(f"step '{step.name}' has matrix=: it runs once for each of its {len(items)} combinations. "
                           f"Run one with --matrix-index N, N from 0 to {last}, for example "
                           f"kaosctl step run {step.name} --matrix-index 0.")
    if not 0 <= index <= last:
        raise KaosLibError(f"--matrix-index {index}: step '{step.name}' has {len(items)} combinations, numbered 0 to "
                           f"{last}. Choose one of them.")
    return {"index": index, "of": len(items), "values": items[index]}


def matrix_upstream(name: str, combos: list, results: pathlib.Path) -> tuple:
    """`(entry, how many ran)`: what a step gets for a needed step with `matrix=`, from the items run here
    (`results/<step>.<index>.json`); an item that was not run is listed as failed."""
    items, ran = [], 0
    for index, values in enumerate(combos):
        kept = results / f"{name}.{index}.json"
        item = {"index": index, "values": values, "status": "failed"}
        if kept.is_file():
            try:
                result = json.loads(kept.read_text(encoding="utf-8"))
            except ValueError:
                result = {}
            if result.get("status") == "skipped":
                item.update(status="skipped", reason=result.get("reason") or "skipped")
            elif result.get("status") == "ok":
                item.update(status="ok", result=result)
            ran += item["status"] != "failed"
        items.append(item)
    return {"version": 1, "status": "matrix", "items": items}, ran


def upstream_results(step: steps.StepInfo, args, results: pathlib.Path, fanned: Optional[dict] = None) -> dict:
    """The result of every step this one needs: `--upstream`, else its last local run, else "did not run". A needed
    step with `matrix=` (`fanned`: its name -> its combinations) is the list of the items run here."""
    given = {}
    for item in args.upstream or []:
        name, eq, value = item.partition("=")
        if not eq or name not in step.needs:
            raise KaosLibError(f"--upstream {item!r}: write STEP=<json> or STEP=@<file>, for a step {step.name} "
                               f"needs ({', '.join(step.needs) or 'it needs none'}).")
        given[name] = pathlib.Path(value[1:]).read_text(encoding="utf-8") if value.startswith("@") else value
    out = {}
    for name in step.needs:
        if name in (fanned or {}) and name not in given:
            entry, ran = matrix_upstream(name, fanned[name], results)
            ok = sum(i["status"] == "ok" for i in entry["items"])
            out[name] = entry if ok else dict(testing.ABSENT)
            print(f"  upstream {name}: " + (f"{ran} of its {len(entry['items'])} items from their last local runs; the "
                                            "others did not run here and are listed as failed" if ok else
                                            "no item ran here successfully: the step sees it as not run. Run its "
                                            f"items first (kaosctl step run {name} --matrix-index N)"))
            continue
        kept = results / f"{name}.json"
        text = given.get(name) or (kept.read_text(encoding="utf-8") if kept.is_file() else None)
        try:
            out[name] = json.loads(text) if text else dict(testing.ABSENT)
        except ValueError as exc:
            raise KaosLibError(f"the result given for {name} is not JSON ({exc}).") from None
        where = "from --upstream" if name in given else f"from its last local run ({kept.name})" if text else \
            "did not run here: the step sees it as not run. Run it first, or give its result with --upstream"
        print(f"  upstream {name}: {where}")
    return out


def step_context(root: pathlib.Path, step: steps.StepInfo, params: dict, reads: list, upstream: dict,
                 matrix: Optional[dict] = None) -> dict:
    """The step context of a local run, in the contract's field order."""
    if step.kind not in STEP_KINDS:
        raise KaosLibError(f"{step.name} has no kind in pipeline.py: add kind=\"...\", one of {', '.join(STEP_KINDS)}.")
    app = re.sub(r"[^a-z0-9-]", "-", root.name.lower()).strip("-") or "app"
    experiment = (params.get("experiment") or {}).get("name") if isinstance(params.get("experiment"), dict) else None
    run = f"{LOCAL_RUN_ID}-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dt%H%M%Sz}"
    # As on the platform: a step gets the config sections it names in reads=, never the platform's own.
    own = {k: v for k, v in params.items() if k in step.reads and k not in PLATFORM_SECTIONS}
    return testing.local_context(run=run, app=app, step_name=step.name, kind=step.kind, params=own, reads=reads,
                                 experiment=experiment if isinstance(experiment, str) and experiment else app,
                                 produces=step.produces, upstream=upstream, matrix=matrix)


def child_env(work: pathlib.Path, staged: pathlib.Path, context: dict,
              store: "Optional[mlflowlocal.LocalStore]" = None) -> dict:
    """The environment of the step: the allowlist, the step context and where this machine keeps things. Nothing
    from the platform. With `--mlflow-local` (`store`), also the address of the local MLflow store."""
    return {**envallow.allowed(os.environ), "KAOS_STEP_CONTEXT": lock.wire(context), "KAOS_LOCAL_WORK": str(work),
            "KAOS_STAGED_ROOT": str(staged), "PYTHONUNBUFFERED": "1", **(store.env() if store else {})}


def print_result(step: steps.StepInfo, work: pathlib.Path, results: pathlib.Path, staged: pathlib.Path,
                 item: Optional[int] = None) -> None:
    """Print the step's result and keep it where the next step's run will look (`<step>.<index>.json` for an item)."""
    file = work / "output" / RESULT_NAME
    kept = results / (f"{step.name}.json" if item is None else f"{step.name}.{item}.json")
    if not file.is_file():
        kept.unlink(missing_ok=True)
        print(f"Result of {step.name}: none written. The steps that need it would see it as not run.")
        return
    text = file.read_text(encoding="utf-8", errors="replace")
    try:
        result = json.loads(text)
    except ValueError:
        result = {}
    if result.get("status") == "failed":             # it says why the step failed; it is not a result for the next step
        kept.unlink(missing_ok=True)
        print(f"Result of {step.name}: none, the step failed. The steps that need it would see it as not run.")
        return
    results.mkdir(parents=True, exist_ok=True)
    kept.write_text(text, encoding="utf-8")
    if result.get("status") == "skipped":
        print(f"Result of {step.name} (kept in {kept}): skipped. {result.get('reason')}")
        print("  The steps that need it still run and see it as skipped (kaos_lib.step.skipped).")
        return
    values = json.dumps(result.get("values", {}))
    print(f"Result of {step.name} (kept in {kept}):")
    print("  values: " + (values if len(values) <= OUTPUT_PRINT_CHARS else values[:OUTPUT_PRINT_CHARS] + "..."))
    for read in result.get("reads", []):
        print(f"  read    {read.get('name')}: {read.get('repo')} at {str(read.get('commit'))[:12]}")
    for write in result.get("writes", []):
        folder = str(write.get("name")) + ("" if item is None else f".{item}")
        print(f"  wrote   {write.get('name')} ({write.get('type')}): {staged / folder}")


def version_notice(root: pathlib.Path, args) -> None:
    """One WARNING line when this kaos-lib is behind, deprecated or unsupported under the platform's metadata. Never
    refuses and never fails the run. The support fields the platform published are kept with the address cache: while
    they are less than ten minutes old (and with ``--offline``, at any age) they are used and nothing is read. Otherwise
    the platform is read once (shared with the engine choice) and the fields are kept again."""
    from .. import addresses, cli, support
    try:
        base = pipeline_engine._base_of(root)
        kept = addresses.cached_support(base) if base else None
        offline = getattr(args, "offline", False)
        live = None
        if kept:
            when = pipeline_engine._seen_at(kept[1])
            if offline or (when and datetime.timedelta(0) <= addresses.now() - when < pipeline_engine.FRESH):
                live = kept[0]
        if live is None and not offline:
            read = support.platform_engine_read_once(root)
            live = read.value
            if isinstance(live, dict) and read.base:
                addresses.save_platform(read.base, live, make_last=False)
        if live is not None:
            cli.support_notice(live)
    except Exception:  # noqa: BLE001 - a notice is advice; it never stops a run
        pass


def run_step(args) -> int:
    """The `kaosctl step run` command. Returns the step's own exit code, or 1 when it could not be started."""
    root = steps.repo_root(args.path)
    step = steps.find(root, args.step)
    if not step.path.is_dir():
        hyphen = root / "steps" / step.name
        raise KaosLibError(
            f"step '{step.name}' has no folder {step.folder}/. The folder of a step is steps/ plus the step's name with "
            f"every hyphen written as an underscore. Create {step.folder}/ with a Dockerfile and app/entry.py."
            + (f" There is a folder steps/{step.name}/: rename it to {step.folder}/." if hyphen.is_dir() else ""))
    version_notice(root, args)
    item = matrix_item(step, getattr(args, "matrix_index", None))
    local = local_dir(root)
    label = step.name if item is None else f"{step.name}.{item['index']}"
    work, staged, results = local / "work" / label, local / "staged", local / "results"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)     # /work exists in the platform's container; /work/output does not until the step makes it
    staged.mkdir(exist_ok=True)
    try:
        params = yaml.safe_load(compose_params(root, args, local)) or {}
    except yaml.YAMLError as exc:
        raise KaosLibError(f"the composed parameters are not YAML ({exc}).") from None
    if not isinstance(params, dict):
        raise KaosLibError("the composed parameters are not a mapping.")
    if not args.params_file:
        gaps = missing_values(params, [s for s in step.reads if s not in PLATFORM_SECTIONS])
        if gaps:
            raise KaosLibError(f"{', '.join(gaps)} have no default in config/: give them with "
                               + ", ".join(f"--set {k}=<value>" for k in gaps))
    py = ensure_environment(step, args)
    fanned = {s.name: matrix_items(s) for s in steps.discover(root) if s.name in step.needs and s.matrix is not None}
    context = step_context(root, step, params, stage_inputs(step, args, params, staged),
                           upstream_results(step, args, results, fanned), item)
    store = None
    if getattr(args, "mlflow_local", False):
        store = mlflowlocal.prepare(local, py, context["experiment"])
    elif mlflowlocal.uses_mlflow(step.path):
        print(mlflowlocal.NOTE)
    env = child_env(work, staged, context, store)
    services = [s for s in envallow.platform_services_read(step.path) if s not in env]
    if services:
        print(f"NOTE: this step reads {', '.join(services)}, which only the platform sets. Here they are not set (no "
              f"platform secret reaches a local run), so a step that needs one stops with its own error, and one that has a fallback (config, a default) runs on it.")
    print(f"Running {step.name}" + ("" if item is None else f" item {item['index']} of {item['of']} {item['values']}")
          + f": python -m app.entry (run {context['run']}; the step context holds "
          f"{len(lock.wire(context['params']))} characters of composed params: {', '.join(context['params']) or 'no section'})")
    done = proc.stream([str(py), str(WORKMAP), "app.entry"], env=env, cwd=step.path)
    print_result(step, work, results, staged, None if item is None else item["index"])
    if store:
        print(mlflowlocal.kept_line(store))
    if done.returncode:
        print(f"ERROR: {step.name} exited with code {done.returncode}.", file=sys.stderr)
    else:
        print(f"Done: {step.name} exited 0. Next: kaosctl step run <the step that needs {step.name}>, or kaosctl build {step.name}")
    return done.returncode
