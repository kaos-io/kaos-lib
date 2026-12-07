"""Automatic checkpoint hooks for the frameworks a step may use (Ultralytics, PyTorch Lightning, Hugging Face Trainer).

Where the platform sets ``KAOS_CHECKPOINT_DIR`` (and ``KAOS_CHECKPOINT_HOOKS`` is not 0), importing ``kaos_lib``
attaches these hooks; your code calls nothing. A framework is touched only when your step imports it: nothing here
imports a framework, and kaos-lib depends on none of them. Each hook does two things:

* **Save.** While training, a checkpoint of the framework's own state is copied into the checkpoint folder every few
  minutes (see ``kaos_lib.checkpoint``) and, when the step is asked to stop (SIGTERM or SIGUSR1), at the next safe
  point, after which the step ends so it can continue elsewhere.
* **Resume.** When training starts and the folder holds a checkpoint that verifies, training continues from it
  (same total epochs/steps) instead of starting over. A run you already told to resume is left alone.
* **MLflow on resume.** A continuation logs into the same MLflow run; parameters that differ from the first attempt
  (checkpoint path, temporary files) are logged as ``resume.<name>`` instead of failing the framework's MLflow setup.

Plain PyTorch and anything else: register your own functions with ``kaos_lib.checkpoint.register(save=, load=)``.
"""
from __future__ import annotations

import functools
import importlib
import importlib.abc
import json
import os
import pathlib
import shutil
import sys
from typing import Callable, Dict, Optional

from . import checkpoint, progress

_patched: Dict[str, bool] = {}


def _warn(what: str, exc: BaseException) -> None:
    print("kaos-lib: checkpoint hooks not attached to %s: %s" % (what, exc), file=sys.stderr, flush=True)


def _newest(filename: str) -> Optional[pathlib.Path]:
    """``filename`` inside the newest checkpoint of the folder that verifies, or None."""
    folder = checkpoint.checkpoint_dir()
    if not folder.is_dir():
        return None
    for found in checkpoint.loadable(folder):
        if (found / filename).exists():
            return found / filename
    return None


# ------------------------------------------------------------------------------------------------ Ultralytics

ULTRA_RUN_FILE = "kaos-run.json"


def _patch_ultralytics(module) -> None:
    trainer_cls = module.BaseTrainer
    original = trainer_cls.__init__

    @functools.wraps(original)
    def __init__(self, *args, **kwargs):
        args, kwargs = _ultra_resume(args, kwargs)
        original(self, *args, **kwargs)
        try:
            _ultra_attach(self)
        except Exception as exc:               # a hook problem must never fail the training
            _warn("Ultralytics", exc)

    trainer_cls.__init__ = __init__


def _ultra_resume(args, kwargs):
    """Point the trainer's ``resume`` at the folder's last.pt, unless the caller chose. The overrides dict is
    changed in place: ``YOLO.train`` reads the same dict to decide whether to skip building a fresh model."""
    try:
        if "overrides" in kwargs:
            overrides = kwargs["overrides"]
            if overrides is None:
                overrides = kwargs["overrides"] = {}
        elif len(args) > 1:
            overrides = args[1]
            if overrides is None:
                args = (args[0], {}) + tuple(args[2:])
                overrides = args[1]
        else:
            overrides = kwargs["overrides"] = {}
        if overrides.get("resume"):
            return args, kwargs
        last = _newest("last.pt")
        if last is None:
            return args, kwargs
        overrides["resume"] = str(last)
        run = last.parent / ULTRA_RUN_FILE
        if run.exists():                        # continue the same MLflow run, not a new one
            run_id = json.loads(run.read_text()).get("mlflow_run_id")
            if run_id:
                os.environ.setdefault("MLFLOW_RUN_ID", run_id)
        print("kaos-lib: resuming Ultralytics training from %s" % last, file=sys.stderr, flush=True)
    except Exception as exc:
        _warn("Ultralytics (resume)", exc)
    return args, kwargs


def _mlflow_run_id() -> Optional[str]:
    mlflow = sys.modules.get("mlflow")          # only if the step already uses it
    try:
        run = mlflow.active_run() if mlflow else None
        return run.info.run_id if run else None
    except Exception:
        return None


def _ultra_restore_best(trainer) -> None:
    """Put the folder's best.pt back where Ultralytics keeps it. A continuation starts on an empty run directory
    and Ultralytics only writes best.pt when an epoch beats the best fitness it restored from last.pt, so without
    this a run that peaked before the interruption ends with no best.pt at all."""
    last = _newest("last.pt")
    target = getattr(trainer, "best", None)
    best = last.parent / "best.pt" if last is not None else None
    if best is None or target is None or not best.exists() or pathlib.Path(target).exists():
        return
    pathlib.Path(target).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(best), str(target))
    print("kaos-lib: restored best.pt from %s" % best, file=sys.stderr, flush=True)


def _ultra_progress(trainer) -> None:
    progress.report(int(trainer.epoch) + 1, getattr(trainer, "epochs", None), "epoch")


def _ultra_attach(trainer) -> None:
    trainer.add_callback("on_fit_epoch_end", _ultra_progress)     # progress for the run page, checkpoints or not

    def save(path: pathlib.Path):
        shutil.copy2(str(trainer.last), str(path / "last.pt"))
        best = getattr(trainer, "best", None)
        if best is not None and pathlib.Path(best).exists():    # the best weights are not inside last.pt
            shutil.copy2(str(best), str(path / "best.pt"))
        (path / ULTRA_RUN_FILE).write_text(json.dumps({"mlflow_run_id": _mlflow_run_id()}))
        return {"epoch": int(trainer.epoch) + 1}

    if checkpoint.attach(save) is None:
        return
    _ultra_restore_best(trainer)
    # on_model_save fires after the trainer wrote last.pt at the end of an epoch: the safe point.
    trainer.add_callback("on_model_save", lambda t: checkpoint.tick())


# ------------------------------------------------------------------------------------------------ Lightning

def _patch_lightning(module) -> None:
    trainer_cls = module.Trainer
    original = trainer_cls.fit
    top = module.__name__.rsplit(".trainer.trainer", 1)[0]

    @functools.wraps(original)
    def fit(self, model, *args, **kwargs):
        try:
            if kwargs.get("ckpt_path") is None and len(args) < 4:
                last = _newest("last.ckpt")
                if last is not None:
                    kwargs["ckpt_path"] = str(last)
                    print("kaos-lib: resuming Lightning training from %s" % last, file=sys.stderr, flush=True)
            _lightning_attach(self, top)
        except Exception as exc:
            _warn("Lightning", exc)
        return original(self, model, *args, **kwargs)

    trainer_cls.fit = fit


def _lightning_attach(trainer, top: str) -> None:
    if not getattr(trainer, "is_global_zero", True):
        return                                   # one rank writes the checkpoint and reports progress
    base = importlib.import_module(top + ".callbacks").Callback

    class KaosProgress(base):                   # progress for the run page, checkpoints or not
        def on_train_epoch_end(self, trainer, pl_module, *a, **k):
            _lightning_progress(trainer)

        def on_train_batch_end(self, trainer, pl_module, *a, **k):
            pass

    trainer.callbacks.append(KaosProgress())

    def save(path: pathlib.Path):
        trainer.save_checkpoint(str(path / "last.ckpt"))
        return {"epoch": int(trainer.current_epoch), "step": int(trainer.global_step)}

    if checkpoint.attach(save) is None:
        return

    class KaosCheckpoint(base):                 # defined here so Lightning is imported only if the step imported it
        def on_train_batch_end(self, trainer, pl_module, *a, **k):
            checkpoint.tick()

    trainer.callbacks.append(KaosCheckpoint())


def _positive(value) -> Optional[int]:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def _lightning_progress(trainer) -> None:
    """Epochs when the run has a number of epochs, else steps when it has a number of steps, else the epoch alone."""
    epochs, steps = _positive(getattr(trainer, "max_epochs", None)), _positive(getattr(trainer, "max_steps", None))
    if epochs is None and steps is not None:
        progress.report(int(trainer.global_step), steps, "step")
    else:
        progress.report(int(trainer.current_epoch) + 1, epochs, "epoch")


# ------------------------------------------------------------------------------------------------ Hugging Face

def _patch_transformers(module) -> None:
    trainer_cls = module.Trainer
    original = trainer_cls.train

    @functools.wraps(original)
    def train(self, resume_from_checkpoint=None, *args, **kwargs):
        try:
            if resume_from_checkpoint is None:
                found = _newest("hf-checkpoint")
                if found is not None:
                    resume_from_checkpoint = str(found)
                    print("kaos-lib: resuming Hugging Face training from %s" % found, file=sys.stderr, flush=True)
            _hf_attach(self)
        except Exception as exc:
            _warn("Hugging Face Trainer", exc)
        return original(self, resume_from_checkpoint, *args, **kwargs)

    trainer_cls.train = train


def _hf_attach(trainer) -> None:
    callback_base = importlib.import_module("transformers").TrainerCallback

    class KaosProgress(callback_base):          # progress for the run page, checkpoints or not
        def on_step_end(self, args, state, control, **kwargs):
            if getattr(state, "is_world_process_zero", True):
                progress.report(int(state.global_step), _positive(getattr(state, "max_steps", None)), "step")

        def on_save(self, args, state, control, **kwargs):
            pass

    trainer.add_callback(KaosProgress())
    holder = {"state": None}

    def latest(output_dir: str) -> pathlib.Path:
        found = [p for p in pathlib.Path(output_dir).glob("checkpoint-*") if p.name.split("-")[-1].isdigit()]
        return max(found, key=lambda p: int(p.name.split("-")[-1]))

    def save(path: pathlib.Path):
        shutil.copytree(str(latest(trainer.args.output_dir)), str(path / "hf-checkpoint"))
        return {"step": int(holder["state"].global_step)}

    if checkpoint.attach(save) is None:
        return
    base = importlib.import_module("transformers").TrainerCallback

    class KaosCheckpoint(base):
        pending = False

        def on_step_end(self, args, state, control, **kwargs):
            if checkpoint.stop_requested() or checkpoint.is_due():
                self.pending, control.should_save = True, True    # have the Trainer write its checkpoint now

        def on_save(self, args, state, control, **kwargs):
            if self.pending and state.is_world_process_zero:
                holder["state"], self.pending = state, False
                checkpoint.save_now()

    trainer.add_callback(KaosCheckpoint())


# ------------------------------------------------------------------------------------------------ MLflow on resume

CLASH_MESSAGE = "Changing param values is not allowed"
RESUME_PARAM_PREFIX = "resume."


def _patch_mlflow_client(module) -> None:
    """Make a continued run able to log its parameters into the run it continues.

    MLflow refuses to change a parameter that a run already holds, and a continuation in the same run does
    change some (Ultralytics: ``model``, ``data`` and ``resume`` now point at the checkpoint and this attempt's
    temporary files). Ultralytics' callback, Lightning's ``MLFlowLogger`` and Hugging Face's ``MLflowCallback``
    all log through ``MlflowClient.log_batch``, which then rejects the whole batch. When that exact clash
    happens, the batch is retried: new parameters as they are, unchanged ones skipped, changed ones under
    ``resume.<name>`` (first attempt's value stays under ``<name>``). Metrics and tags in the batch always go through.
    """
    client_cls = module.MlflowClient
    original = client_cls.log_batch

    @functools.wraps(original)
    def log_batch(self, run_id, metrics=(), params=(), tags=(), *args, **kwargs):
        try:
            return original(self, run_id, metrics, params, tags, *args, **kwargs)
        except Exception as exc:
            if not params or CLASH_MESSAGE not in str(exc):
                raise
            kept = _resume_params(self.get_run(run_id).data.params, params)
        return original(self, run_id, metrics, kept, tags, *args, **kwargs)

    client_cls.log_batch = log_batch


def _resume_params(existing: Dict[str, str], params) -> list:
    """The parameters of a clashing batch that can be logged: new ones, and changed ones renamed ``resume.<name>``."""
    kept = []
    for param in params:
        key, value = param.key, str(param.value)
        if key not in existing:
            kept.append(param)
        elif existing[key] != value:
            renamed = RESUME_PARAM_PREFIX + key
            if renamed not in existing or existing[renamed] == value:
                kept.append(type(param)(renamed, value))
    return kept


# --------------------------------------------------------------------------------------------- the ledger on the run

_ledger_written: Dict[str, int] = {}            # MLflow run id -> how many entries its ledger held when last written


def write_ledger(run_id: Optional[str]) -> bool:
    """Put the step's ledger on the MLflow run ``run_id`` (tags and ``ledger/<step>.json``), once per change.

    What the step read and wrote is the platform's to record, not the step's: a model must always say which data
    it was trained on. Returns whether something was written. Never raises: a tracking problem must not fail a
    step that is ending.
    """
    try:
        from . import lock, runtime
        ledger = lock.current()
        size = len(ledger.reads) + len(ledger.writes)
        if not run_id or not size or _ledger_written.get(run_id) == size:
            return False
        ledger.write_step(runtime.context().step or "local", run_id)
        _ledger_written[run_id] = size
        return True
    except Exception as exc:
        print("kaos-lib: the ledger was not written to MLflow run %s: %s" % (run_id, exc), file=sys.stderr,
              flush=True)
        return False


_ended_runs: list = []                          # MLflow run ids this process ended, in order


def mlflow_run_id() -> Optional[str]:
    """The MLflow run of this step: the active one, else the last one it ended; None when it never used MLflow."""
    return _mlflow_run_id() or (_ended_runs[-1] if _ended_runs else None)


def rewrite_ledgers() -> None:
    """Write the ledger again to every MLflow run of this process (``step.result`` adds the writes after a run ended)."""
    for run_id in list(_ledger_written):
        write_ledger(run_id)


def _patch_mlflow_fluent(module) -> None:
    """Write the ledger when a run ends (``mlflow.end_run()``, leaving ``with mlflow.start_run()``, and the
    frameworks' own MLflow integrations all end a run through this function)."""
    original = module.end_run

    @functools.wraps(original)
    def end_run(*args, **kwargs):
        try:
            active = module.active_run()
            if active is not None:
                _ended_runs.append(active.info.run_id)
            write_ledger(active.info.run_id if active is not None else None)
        except Exception as exc:                # the run must end whatever happens here
            _warn("MLflow (data lock)", exc)
        return original(*args, **kwargs)

    module.end_run = end_run
    top = sys.modules.get("mlflow")              # `import mlflow` may already have bound the original name
    if top is not None and getattr(top, "end_run", None) is original:
        top.end_run = end_run


# ------------------------------------------------------------------------------------- models in the ledger

def _model_write(name: str, commit: str) -> None:
    """A model the step logged or registered: ``writes`` gets ``{name: <model URI>, type: model, repo: mlflow}``."""
    from . import lock
    lock.current().wrote(lock.Write(name, "model", lock.MLFLOW_REPO, commit))


def _model_read(uri: str) -> None:
    """A registered model the step loaded: ``reads`` gets ``{name: <model URI>, repo: mlflow, ref: <URI>}``."""
    from . import lock
    tail = uri.rstrip("/").rsplit("/", 1)[-1]
    lock.current().record(lock.MLFLOW_REPO, uri, tail if "/" in uri[len("models:/"):] else uri, None, uri)


def _patch_mlflow_registry(module) -> None:
    """A model the step registers (``mlflow.register_model``, ``registered_model_name=`` of any ``log_model``) is
    written as ``models:/<name>/<version>``. Never changes what MLflow returns or raises."""
    original = module._register_model

    @functools.wraps(original)
    def _register_model(*args, **kwargs):
        version = original(*args, **kwargs)
        try:
            _model_write("models:/%s/%s" % (version.name, version.version), str(version.version))
        except Exception as exc:                # the model is registered whatever happens here
            _warn("MLflow (registered model in the ledger)", exc)
        return version

    module._register_model = _register_model


def _patch_mlflow_model(module) -> None:
    """A model the step logs without registering it (``log_model`` of any flavor) is written under its model URI."""
    original = module.Model.__dict__["log"].__func__

    @functools.wraps(original)
    def log(cls, *args, **kwargs):
        info = original(cls, *args, **kwargs)
        try:
            uri = getattr(info, "model_uri", None)
            if uri and not getattr(info, "registered_model_version", None):      # a registered one is written by the registry hook
                _model_write(uri, getattr(info, "run_id", None) or getattr(info, "model_id", None) or uri)
        except Exception as exc:
            _warn("MLflow (logged model in the ledger)", exc)
        return info

    module.Model.log = classmethod(log)


def _patch_mlflow_download(module) -> None:
    """A registered model the step loads (``models:/...`` through any flavor's ``load_model``) is read."""
    original = module._download_artifact_from_uri

    @functools.wraps(original)
    def download(artifact_uri, *args, **kwargs):
        path = original(artifact_uri, *args, **kwargs)
        try:
            if isinstance(artifact_uri, str) and artifact_uri.startswith("models:/"):
                _model_read(artifact_uri)
        except Exception as exc:
            _warn("MLflow (loaded model in the ledger)", exc)
        return path

    module._download_artifact_from_uri = download
    for name, other in list(sys.modules.items()):  # flavors imported before this hook bound the plain function
        if name.startswith("mlflow.") and getattr(other, "_download_artifact_from_uri", None) is original:
            other._download_artifact_from_uri = download


# ------------------------------------------------------------------------------------------------ import hook

WATCHED: Dict[str, Callable] = {
    "ultralytics.engine.trainer": _patch_ultralytics,
    "pytorch_lightning.trainer.trainer": _patch_lightning,
    "lightning.pytorch.trainer.trainer": _patch_lightning,
    "transformers.trainer": _patch_transformers,
    "mlflow.tracking.client": _patch_mlflow_client,
    "mlflow.tracking.fluent": _patch_mlflow_fluent,
    "mlflow.tracking._model_registry.fluent": _patch_mlflow_registry,
    "mlflow.models.model": _patch_mlflow_model,
    "mlflow.tracking.artifact_utils": _patch_mlflow_download,
}


def _apply(name: str, module) -> None:
    if _patched.get(name):
        return
    _patched[name] = True
    try:
        WATCHED[name](module)
    except Exception as exc:                    # a framework version we do not know: leave it alone
        _warn(name, exc)


class _Loader(importlib.abc.Loader):
    def __init__(self, inner, name):
        self._inner, self._name = inner, name

    def create_module(self, spec):
        return self._inner.create_module(spec) if hasattr(self._inner, "create_module") else None

    def exec_module(self, module):
        self._inner.exec_module(module)
        _apply(self._name, module)


class _Finder(importlib.abc.MetaPathFinder):
    """Lets the real import happen, then attaches the hook to the module that was just imported."""

    def find_spec(self, fullname, path, target=None):
        if fullname not in WATCHED or _patched.get(fullname):
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None and spec.loader is not None:
                spec.loader = _Loader(spec.loader, fullname)
                return spec
        return None


_finder = _Finder()


def install() -> None:
    """Attach to the frameworks already imported, and to those imported later. Safe to call twice."""
    for name in WATCHED:
        if name in sys.modules:
            _apply(name, sys.modules[name])
    if _finder not in sys.meta_path:
        sys.meta_path.insert(0, _finder)
