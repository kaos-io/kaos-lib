"""F-30, D-16: `kaosctl step run` on a repository shaped like the templates: the step is started as the platform starts
it (no arguments, the step context), its inputs are folders on this machine, its outputs and its result stay in
`.kaos/local`, no platform secret is in its environment or files (AC-35), and it runs offline (AC-32). The step's
environment is the Python running the tests."""
import json
import sys
import os
import re
import types

import pytest

from kaos_lib import cli
from kaos_lib.studio import envallow, pipeline_engine, proc, pyenv, run, sample, steps
from fake_lakefs import FakeLakeFS
from studio_helpers import fake_venv, template_repo

SECRETS = {"LAKEFS_ACCESS_KEY": "AKIA-SECRET-1", "LAKEFS_SECRET_KEY": "s3cr3t-2", "LAKEFS_ENDPOINT": "http://lakefs.internal",
           "MLFLOW_TRACKING_URI": "http://mlflow.internal", "MLFLOW_TRACKING_TOKEN": "tok-3", "AWS_SECRET_ACCESS_KEY": "aws-4",
           "KUBECONFIG": "/home/u/.kube/config", "KUBERNETES_SERVICE_HOST": "10.0.0.1", "ZITADEL_MACHINE_KEY_FILE": "/k.json"}
DUMP_ENTRY = '''import json, os, pathlib, sys
from kaos_lib import step
step.start()
out = step.output("summary")
env = dict(os.environ)
context = json.loads(env.pop("KAOS_STEP_CONTEXT"))
(out / "env.json").write_text(json.dumps(env))
(out / "argv.json").write_text(json.dumps(sys.argv))
(out / "context.json").write_text(json.dumps(context))
print("in /work:", sorted(os.listdir("/work")), "cwd:", os.getcwd())
step.result()
'''


PARAMS = "summary:\n  label: Data summary\ndata:\n  seed: 42\ndataset: dataset-default@v1\n"
real_resolve_pin = pipeline_engine.resolve_pin


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """An app, and a stand-in for the platform's pipeline engine that composes ``PARAMS`` plus the overrides."""
    def compose(root, py, profile, overrides, output):
        text = PARAMS + "".join(token.replace("=", ": ", 1) + "\n" for token in overrides)
        output.write_text(text)
        return text

    monkeypatch.setattr(pipeline_engine, "resolve_pin", lambda *a, **k: None)
    monkeypatch.setattr(pipeline_engine, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(pipeline_engine, "profile_of", lambda *a, **k: "hera")
    monkeypatch.setattr(pipeline_engine, "compose", compose)
    root = template_repo(tmp_path / "app")
    for s in steps.discover(root):
        fake_venv(s.path)
    import kaos_lib                                      # the step's environment holds this kaos-lib
    monkeypatch.setenv("PYTHONPATH", os.path.dirname(os.path.dirname(kaos_lib.__file__)))
    monkeypatch.setattr(envallow, "allowed", lambda env, real=envallow.allowed: {
        **real(env), "PYTHONPATH": env.get("PYTHONPATH", "")})
    return root


@pytest.fixture
def images(tmp_path):
    folder = tmp_path / "my-images"
    (folder / "train").mkdir(parents=True)
    for name in ("a.jpg", "b.jpg", "train/c.jpg"):
        (folder / name).write_bytes(b"img")
    return folder


def kept(repo, step):
    return json.loads((repo / f".kaos/local/results/{step}.json").read_text())


def test_should_run_the_data_summary_step_offline_and_print_its_summary_and_result(repo, monkeypatch, capsys):
    """AC-32: prints its summary line and exits 0 with no network and no platform: only the composed params."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")                # nothing reachable
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "Data summary: seed=42 info=None" in out and "exited 0" in out
    assert 'values: {"seed": 42}' in out and "wrote   summary (artifact)" in out
    assert kept(repo, "data-summary")["values"] == {"seed": 42}
    assert json.loads((repo / ".kaos/local/staged/summary/summary.json").read_text()) == {"seed": 42}
    assert (repo / ".kaos/local/.gitignore").read_text() == "*\n"


def test_should_start_the_step_as_the_platform_does_with_no_arguments_and_the_step_context(repo, monkeypatch):
    seen = {}
    real = proc.stream
    monkeypatch.setattr(proc, "stream", lambda argv, **kw: seen.update(argv=argv, **kw) or real(argv, **kw))
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert seen["argv"][2:] == ["app.entry"]                            # [python, workmap.py, module]: no arguments
    assert seen["cwd"] == repo / "steps/data_summary"
    text = seen["env"]["KAOS_STEP_CONTEXT"]
    assert "{{" not in text and text.isascii() and "\n" not in text    # the contract's wire form
    context = json.loads(text)
    assert list(context) == ["version", "run", "app", "project", "step", "kind", "experiment", "params", "ledger",
                             "produces", "upstream"]
    assert (context["app"], context["step"], context["kind"]) == ("app", "data-summary", "evaluate")
    assert re.fullmatch(r"local-\d{8}t\d{6}z", context["run"])          # every local run has its own name
    assert context["experiment"] == "app"                                # no experiment.name in the config: the app
    assert context["params"] == {"data": {"seed": 42}, "summary": {"label": "Data summary"}}   # only what reads= names
    assert context["produces"] == [{"name": "summary", "type": "artifact", "repo": "outputs-app"}]
    assert context["upstream"] == {"dataset-loading": {"version": 1, "status": "absent"}}


def test_should_give_a_step_a_local_folder_as_its_input_and_keep_what_it_produces(repo, images, capsys):
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    out = capsys.readouterr().out
    assert f"input dataset: the folder {images}" in out and "loading 3 files" in out
    result = kept(repo, "dataset-loading")
    assert result["values"] == {"files": 3}
    assert [(r["name"], r["repo"], r["ref"]) for r in result["reads"]] == [("dataset", "dataset-default", "v1")]
    assert [(w["name"], w["type"], w["repo"]) for w in result["writes"]] == [("clean", "dataset", "dataset-app-clean")]
    staged = repo / ".kaos/local/staged"
    assert sorted(p.name for p in (staged / "clean").iterdir()) == ["a.jpg", "b.jpg", "c.jpg"]   # only the files
    assert sorted(p.name for p in (staged / "dataset").rglob("*") if p.is_file()) == ["a.jpg", "b.jpg", "c.jpg"]
    assert json.loads((staged / "clean.kaos-ready").read_text())["full"] is True and (staged / "dataset.kaos-ready").is_file()
    assert not list(images.glob("*.kaos-ready"))                        # the user's folder is never written to


def test_the_next_step_gets_the_result_of_the_last_local_run_of_the_step_it_needs(repo, images, capsys):
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    capsys.readouterr()
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "upstream dataset-loading: from its last local run" in out and "info={'files': 3}" in out


def test_should_say_when_a_needed_step_did_not_run_here(repo, capsys):
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "upstream dataset-loading: did not run here" in capsys.readouterr().out


def test_should_take_an_upstream_result_from_the_command_line_or_a_file(repo, tmp_path, capsys):
    result = {"version": 1, "status": "ok", "values": {"from": "file"}, "reads": [], "writes": []}
    f = tmp_path / "result.json"
    f.write_text(json.dumps(result))
    assert cli.main(["step", "run", "data-summary", str(repo), "--upstream", f"dataset-loading=@{f}"]) == 0
    assert "info={'from': 'file'}" in capsys.readouterr().out
    given = json.dumps(dict(result, values={"x": 1}))
    assert cli.main(["step", "run", "data-summary", str(repo), "--upstream", f"dataset-loading={given}"]) == 0
    assert "info={'x': 1}" in capsys.readouterr().out


@pytest.mark.parametrize("argv,fragment", [
    (["dataset-loading"], "dataset-loading reads the input 'dataset'. Give it with --input dataset=<folder>"),
    (["data-summary", "--input", "images=/tmp"], "data-summary has no input 'images'"),
    (["dataset-loading", "--input", "dataset"], "write NAME=<folder> or NAME=<dataset>@<version>"),
    (["data-summary", "--upstream", "model-training={}"], "for a step data-summary needs (dataset-loading)"),
    (["data-summary", "--upstream", "dataset-loading={oops"], "the result given for dataset-loading is not JSON"),
])
def test_should_say_what_is_missing_or_wrong_before_starting_the_step(repo, capsys, argv, fragment):
    assert cli.main(["step", "run", argv[0], str(repo), *argv[1:]]) == 1
    assert fragment in capsys.readouterr().err


def test_should_ask_for_a_kind_when_the_step_has_none(repo, capsys):
    text = (repo / "pipeline.py").read_text().replace('kind="evaluate", ', "")
    (repo / "pipeline.py").write_text(text)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 1
    assert 'data-summary has no kind in pipeline.py: add kind="..."' in capsys.readouterr().err


def test_should_pass_config_overrides_to_the_composition(repo, capsys):
    assert cli.main(["step", "run", "data-summary", str(repo), "--set", "data.seed=7"]) == 0
    assert "seed: 7" in (repo / ".kaos/local/params.yaml").read_text()


def test_should_use_a_given_params_file_without_composing(repo, tmp_path, capsys):
    p = tmp_path / "p.yaml"
    p.write_text("summary:\n  label: mine\ndata:\n  seed: 9\n")
    assert cli.main(["step", "run", "data-summary", str(repo), "--params-file", str(p)]) == 0
    assert "mine: seed=9" in capsys.readouterr().out and not (repo / ".kaos/local/params.yaml").exists()


def test_should_hold_no_platform_secret_in_the_steps_environment_or_in_any_file(repo, monkeypatch, capsys):
    """AC-35: nothing the platform injects reaches the run, even when the user's shell exports it."""
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    (repo / "steps/data_summary/app/entry.py").write_text(DUMP_ENTRY)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    env = json.loads((repo / ".kaos/local/staged/summary/env.json").read_text())
    assert not (set(env) & set(SECRETS)) and not envallow.leaked(env), sorted(env)
    for path in (repo / ".kaos/local").rglob("*"):
        if path.is_file():
            text = path.read_text(errors="ignore")
            assert not [v for v in SECRETS.values() if v in text], path
    assert env["KAOS_LOCAL_WORK"].endswith("work/data-summary") and env["KAOS_STAGED_ROOT"].endswith("staged")


def test_should_say_clearly_when_a_step_reads_a_platform_service(repo, capsys):
    (repo / "steps/data_summary/app/entry.py").write_text(
        'import os\nprint("uri:", os.environ.get("MLFLOW_TRACKING_URI", "unset"))\n')
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "this step reads MLFLOW_TRACKING_URI, which only the platform sets" in out and "uri: unset" in out


def test_should_map_the_platforms_work_folder_into_the_local_folder(repo, capsys):
    (repo / "steps/data_summary/app/entry.py").write_text(DUMP_ENTRY)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert not os.path.exists("/work/output/kaos-result.json")           # nothing was written to the machine's root
    assert (repo / ".kaos/local/work/data-summary/output/kaos-result.json").is_file()
    assert "in /work: ['kaos']" in capsys.readouterr().out


def test_should_return_the_steps_exit_code_and_say_that_it_left_no_result(repo, capsys):
    (repo / "steps/data_summary/app/entry.py").write_text("import sys\nsys.exit(3)\n")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 3
    cap = capsys.readouterr()
    assert "Result of data-summary: none written" in cap.out and "exited with code 3" in cap.err
    assert not (repo / ".kaos/local/results/data-summary.json").exists()


def test_a_step_that_ends_without_a_result_fails_here_as_it_would_on_the_platform(repo, capsys):
    (repo / "steps/data_summary/app/entry.py").write_text("from kaos_lib import step\nstep.start()\nprint('done')\n")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 1
    assert "none written" in capsys.readouterr().out


def test_a_step_that_skips_itself_is_shown_as_skipped_and_exits_0_here(repo, capsys):
    (repo / "steps/data_summary/app/entry.py").write_text(
        "from kaos_lib import step\nstep.start()\nstep.skip('nothing new to summarise')\n")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "Result of data-summary (kept in" in out and "skipped. nothing new to summarise" in out
    assert "Done: data-summary exited 0." in out
    kept = json.loads((repo / ".kaos/local/results/data-summary.json").read_text())
    assert kept == {"version": 1, "status": "skipped", "reason": "nothing new to summarise"}


LOOP_PIPELINE = """from kubecore.authoring import dataset, pipeline, step

with pipeline("p") as p:
    prep = step("prep", kind="transform", inputs=["dataset"], produces=[dataset("clean")])
    trials = [step(f"trial-{i}", kind="evaluate", needs=[prep], reads=["train"]) for i in range(2)]
    step("pick", kind="evaluate", needs=trials)
if __name__ == "__main__":
    p.write("out/x.yaml")
"""


def test_a_step_built_in_a_loop_is_found_by_running_the_pipeline_file_and_gets_its_inputs(repo, capsys):
    (repo / "pipeline.py").write_text(LOOP_PIPELINE)
    for name in ("prep", "trial_0", "trial_1", "pick"):
        folder = repo / "steps" / name
        (folder / "app").mkdir(parents=True, exist_ok=True)
        (folder / "app/__init__.py").write_text("")
        (folder / "Dockerfile").write_text("FROM python:3.12\n")
        (folder / "app/entry.py").write_text("from kaos_lib import step\nstep.start()\nstep.result(ok=True)\n")
    found = {s.name: s for s in steps.discover(repo)}
    assert found["trial-1"].needs == ["prep"] and found["trial-1"].reads == ["train"] and found["trial-1"].kind == "evaluate"
    assert found["prep"].inputs == ["dataset"] and found["prep"].produces == [("dataset", "clean")]
    assert found["pick"].needs == ["trial-0", "trial-1"], "the steps the list holds are the ones needed"
    (repo / "steps/prep/app/entry.py").write_text(
        "from kaos_lib import step\nstep.start()\n(step.output('clean') / 'x.txt').write_text('x')\nstep.result(ok=True)\n")
    fake_venv(repo / "steps" / "prep")
    data = repo / "data"
    data.mkdir()
    (data / "a.txt").write_text("a")
    assert cli.main(["step", "run", "prep", str(repo), "--input", f"dataset={data}"]) == 0, capsys.readouterr().err


def test_a_step_without_its_folder_says_which_folder_to_make_instead_of_exit_code_127(repo, capsys):
    (repo / "pipeline.py").write_text(
        "from kubecore.authoring import pipeline, step\nwith pipeline('p') as p:\n    step('model-eval', kind='evaluate')\n")
    assert cli.main(["step", "run", "model-eval", str(repo)]) == 1
    err = capsys.readouterr().err
    assert "step 'model-eval' has no folder steps/model_eval/." in err and "every hyphen written as an underscore" in err
    (repo / "steps" / "model-eval").mkdir()
    assert cli.main(["step", "run", "model-eval", str(repo)]) == 1
    assert "There is a folder steps/model-eval/: rename it to steps/model_eval/." in capsys.readouterr().err


def test_should_name_the_known_steps_for_an_unknown_one(repo, capsys):
    assert cli.main(["step", "run", "nope", str(repo)]) == 1
    assert "Steps: dataset-loading" in capsys.readouterr().err


def test_should_set_up_the_environment_first_when_the_step_has_none(tmp_path, monkeypatch, capsys, repo):
    import shutil
    shutil.rmtree(pyenv.step_env(repo / "steps/data_summary"), ignore_errors=True)
    calls = []

    def setup(step, flag, ctx, uv, echo=print):
        calls.append(step.name)
        fake_venv(step.path)
        from kaos_lib.studio.dev import DevOutcome
        return DevOutcome(step.name, "created")
    monkeypatch.setattr(run, "setup_step", setup)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert calls == ["data-summary"] and "has no environment yet" in capsys.readouterr().out


def test_should_ask_for_the_engine_or_a_params_file_when_none_is_given(repo, capsys, monkeypatch):
    monkeypatch.setattr(pipeline_engine, "resolve_pin", real_resolve_pin)
    monkeypatch.delenv("KAOS_ENGINE_WHEEL", raising=False)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 1
    err = capsys.readouterr().err
    assert "no pipeline engine: run `kaosctl login`" in err and "pass --params-file" in err


def test_should_take_a_small_sample_of_a_dataset_as_an_input(repo, monkeypatch, capsys):
    fake = FakeLakeFS()
    fake.add_repo("dataset-cats", metadata={"kaos.kind": "dataset"},
                  files={"readme.txt": b"cats", **{f"images/{i}.jpg": b"x" * 400_000 for i in range(10)}})
    fake.tag("dataset-cats", "v1")
    monkeypatch.setattr(sample.LakeFS, "connect", classmethod(lambda cls, *a, **k: fake.client()))
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", "dataset=dataset-cats@v1",
                     "--sample-mb", "1"]) == 0
    assert "input dataset: a sample of dataset-cats@v1 (" in capsys.readouterr().out
    read = kept(repo, "dataset-loading")["reads"][0]
    assert (read["name"], read["repo"], read["ref"]) == ("dataset", "dataset-cats", "v1")
    assert 1 < kept(repo, "dataset-loading")["values"]["files"] < 11


# --- the dataset sample (through the same client as `kaosctl dataset pull`) -------------------------------------

def test_should_choose_root_files_first_then_spread_over_folders_within_the_size(tmp_path):
    objects = [{"path": "data.yaml", "size_bytes": 10}] + [
        {"path": f"{d}/f{i}.jpg", "size_bytes": 100 + i} for d in ("train", "val") for i in range(5)]
    picked = [o["path"] for o in sample.choose(objects, 450)]
    assert picked[0] == "data.yaml" and "train/f0.jpg" in picked and "val/f0.jpg" in picked
    assert sum(o["size_bytes"] for o in sample.choose(objects, 450)) <= 450
    assert [o["path"] for o in sample.choose(objects, 450)] == picked      # deterministic


def test_should_download_only_a_small_sample_of_a_dataset(tmp_path):
    fake = FakeLakeFS()
    files = {"data.yaml": b"names: [a]\n", **{f"images/{i}.jpg": b"x" * 400_000 for i in range(10)}}
    fake.add_repo("dataset-cats", files=files)
    fake.tag("dataset-cats", "v1")
    count, size = sample.pull_sample("dataset-cats@v1", tmp_path / "d", 1, client=fake.client())
    assert 1 < count < 11 and size <= 1024 * 1024 and (tmp_path / "d/data.yaml").is_file()


def test_should_refuse_to_sample_a_dataset_with_no_files(tmp_path):
    from kaos_lib.errors import KaosLibError
    fake = FakeLakeFS()
    fake.add_repo("dataset-empty")
    with pytest.raises(KaosLibError, match="holds no files"):
        sample.pull_sample("dataset-empty@latest", tmp_path / "d", 1, client=fake.client())


def _app_files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if ".kaos" not in p.parts and "__pycache__" not in p.parts)


def test_should_run_the_step_with_the_given_python_and_build_no_environment(repo, tmp_path, monkeypatch, capsys):
    import shutil
    for s in steps.discover(repo):
        shutil.rmtree(pyenv.step_env(s.path), ignore_errors=True)      # no environment exists for any step
    before = _app_files(repo)
    monkeypatch.setattr(run, "setup_step", lambda *a, **k: pytest.fail("an environment was built"))
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable]) == 0
    assert _app_files(repo) == before and not list(repo.rglob(".venv"))
    assert not pyenv.step_env(repo / "steps/data_summary").exists()


def test_should_refuse_a_python_that_is_missing_or_has_no_kaos_lib(repo, tmp_path, capsys):
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", str(tmp_path / "nope")]) == 1
    assert "no such interpreter" in capsys.readouterr().err
    bare = tmp_path / "bare-python"
    bare.write_text('#!/bin/sh\nexit 1\n')
    bare.chmod(0o755)
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", str(bare)]) == 1
    assert "cannot import kaos_lib" in capsys.readouterr().err


def test_should_resolve_a_relative_python_against_the_folder_the_command_was_called_from(repo, tmp_path, monkeypatch):
    here = tmp_path / "here"
    (here / "bin").mkdir(parents=True)
    link = here / "bin" / "py"                                  # a wrapper, not a link: a linked interpreter
    link.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')  # loses the packages of its environment
    link.chmod(0o755)
    monkeypatch.chdir(here)
    seen = {}
    real = run.proc.stream
    monkeypatch.setattr(run.proc, "stream", lambda argv, **kw: seen.update(argv=argv) or real(argv, **kw))
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", "bin/py"]) == 0
    assert seen["argv"][0] == str(link)                        # absolute: the step starts in its own folder


def test_should_name_a_relative_python_that_does_not_exist_before_running_anything(repo, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run.proc, "stream", lambda *a, **k: pytest.fail("the step was started"))
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", "venv/bin/python"]) == 1
    err = capsys.readouterr().err
    assert "no such interpreter" in err and str(tmp_path / "venv/bin/python") in err


def test_the_environment_is_keyed_by_the_real_step_folder_so_a_link_puts_nothing_in_the_repository(repo, tmp_path):
    link = tmp_path / "linked-app"
    link.symlink_to(repo)
    real, via = repo / "steps/data_summary", link / "steps/data_summary"
    assert pyenv.step_env(via) == pyenv.step_env(real)
    assert repo not in pyenv.step_env(real).parents and tmp_path / "xdg" in pyenv.step_env(real).parents
    assert pyenv.step_env(repo / "steps/dataset_loading") != pyenv.step_env(real)
    assert cli.main(["step", "run", "data-summary", str(link)]) == 0
    assert not list(repo.rglob(".venv"))


# ---------------------------------------------------------------------------------------------------- matrix=
MATRIX_PIPELINE = """from kubecore.authoring import artifact, model, pipeline, step

with pipeline("p") as p:
    train = step("train", kind="train", matrix={"lr": [0.01, 0.001], "batch": [16, 32, 64]}, produces=[model("model")])
    step("pick-best", kind="evaluate", needs=[train], produces=[artifact("winner")])
"""
TRAIN_ENTRY = '''import json
from kaos_lib import step

ctx = step.start()
(step.output("model") / "w.json").write_text(json.dumps([ctx.params["lr"], ctx.params["batch"], ctx.matrix.index, ctx.matrix.of]))
step.result(score=ctx.params["lr"] * ctx.params["batch"])
'''
PICK_ENTRY = '''from kaos_lib import step

step.start()
items = step.upstream("train")
print("items", [(i.index, i.status, i.values.get("score")) for i in items])
best = max((i for i in items if i.status == "ok"), key=lambda i: i.values["score"])
print("best", best.index, best.matrix, (step.input("model", item=best.index) / "w.json").read_text())
(step.output("winner") / "w.txt").write_text(str(best.index))
step.result(best=best.index)
'''


@pytest.fixture
def matrix_repo(repo):
    (repo / "pipeline.py").write_text(MATRIX_PIPELINE)
    for name, entry in (("train", TRAIN_ENTRY), ("pick_best", PICK_ENTRY)):
        folder = repo / "steps" / name
        (folder / "app").mkdir(parents=True, exist_ok=True)
        (folder / "app/__init__.py").write_text("")
        (folder / "Dockerfile").write_text("FROM python:3.12\n")
        (folder / "app/entry.py").write_text(entry)
        fake_venv(folder)
    return repo


def test_the_items_of_a_matrix_are_every_combination_the_first_name_changing_slowest():
    assert run.combinations({"lr": [1, 2], "batch": ["a", "b", "c"]}) == [
        {"lr": 1, "batch": "a"}, {"lr": 1, "batch": "b"}, {"lr": 1, "batch": "c"},
        {"lr": 2, "batch": "a"}, {"lr": 2, "batch": "b"}, {"lr": 2, "batch": "c"}]


def test_a_matrix_step_needs_an_index_and_the_message_says_how_many_items_there_are(matrix_repo, capsys):
    assert cli.main(["step", "run", "train", str(matrix_repo)]) == 1
    err = capsys.readouterr().err
    assert "step 'train' has matrix=: it runs once for each of its 6 combinations" in err
    assert "--matrix-index N, N from 0 to 5, for example kaosctl step run train --matrix-index 0" in err


def test_an_index_outside_the_items_is_refused(matrix_repo, capsys):
    assert cli.main(["step", "run", "train", str(matrix_repo), "--matrix-index", "6"]) == 1
    assert "--matrix-index 6: step 'train' has 6 combinations, numbered 0 to 5" in capsys.readouterr().err
    assert cli.main(["step", "run", "train", str(matrix_repo), "--matrix-index", "-1"]) == 1


def test_an_index_on_a_step_without_matrix_is_refused(matrix_repo, capsys):
    assert cli.main(["step", "run", "pick-best", str(matrix_repo), "--matrix-index", "0"]) == 1
    assert "step 'pick-best' has no matrix= in pipeline.py, so --matrix-index does not apply" in capsys.readouterr().err


def test_a_matrix_that_is_not_written_out_is_refused(matrix_repo, capsys):
    text = MATRIX_PIPELINE.replace('{"lr": [0.01, 0.001], "batch": [16, 32, 64]}', "GRID")
    (matrix_repo / "pipeline.py").write_text("GRID = {'lr': [1]}\n" + text)
    assert cli.main(["step", "run", "train", str(matrix_repo), "--matrix-index", "0"]) == 1
    assert "cannot read matrix= in pipeline.py, because it is not written out as values" in capsys.readouterr().err


def test_an_item_runs_with_its_values_as_settings_and_keeps_its_own_output_and_result(matrix_repo, capsys):
    assert cli.main(["step", "run", "train", str(matrix_repo), "--matrix-index", "4"]) == 0
    out = capsys.readouterr().out
    assert "Running train item 4 of 6 {'lr': 0.001, 'batch': 32}" in out
    assert json.loads((matrix_repo / ".kaos/local/staged/model.4/w.json").read_text()) == [0.001, 32, 4, 6]
    assert json.loads((matrix_repo / ".kaos/local/results/train.4.json").read_text())["values"] == {"score": 0.032}
    assert not (matrix_repo / ".kaos/local/results/train.json").exists()


def test_the_next_step_gets_the_list_of_the_items_run_here_and_the_others_as_failed(matrix_repo, capsys):
    for index in ("1", "4"):
        assert cli.main(["step", "run", "train", str(matrix_repo), "--matrix-index", index]) == 0
    capsys.readouterr()
    assert cli.main(["step", "run", "pick-best", str(matrix_repo)]) == 0
    out = capsys.readouterr().out
    assert "upstream train: 2 of its 6 items from their last local runs" in out
    assert "items [(0, 'failed', None), (1, 'ok', 0.32), (2, 'failed', None), (3, 'failed', None), (4, 'ok', 0.032)," in out
    assert "best 1 {'lr': 0.01, 'batch': 32} [0.01, 32, 1, 6]" in out


def test_a_matrix_step_that_ran_no_item_here_is_seen_as_not_run(matrix_repo, capsys):
    (matrix_repo / "steps/pick_best/app/entry.py").write_text(
        "from kaos_lib import step\nstep.start()\nprint('absent', step.upstream('train', optional=True))\n(step.output('winner') / 'w').write_text('x')\nstep.result()\n")
    assert cli.main(["step", "run", "pick-best", str(matrix_repo)]) == 0
    out = capsys.readouterr().out
    assert "no item ran here successfully" in out and "kaosctl step run train --matrix-index N" in out and "absent None" in out


# ------------------------------------------------------------------------ an --input that is already staged
def _consumer_repo(repo):
    (repo / "pipeline.py").write_text(
        "from kubecore.authoring import dataset, model, pipeline, step\n\n"
        "with pipeline('p') as p:\n"
        "    load = step('dataset-loading', kind='transform', inputs=['dataset'], produces=[dataset('clean')])\n"
        "    step('consume', kind='train', inputs=['clean'], produces=[model('m')])\n")
    folder = repo / "steps/consume"
    (folder / "app").mkdir(parents=True, exist_ok=True)
    (folder / "app/__init__.py").write_text("")
    (folder / "Dockerfile").write_text("FROM python:3.12\n")
    (folder / "app/entry.py").write_text(
        "from kaos_lib import step\n\nstep.start()\n"
        "names = sorted(p.name for p in step.input('clean').iterdir())\n"
        "print('CONSUME READS', ','.join(names))\n"
        "(step.output('m') / 'w.txt').write_text('w')\nstep.result()\n")
    fake_venv(folder)
    return repo


def test_a_folder_that_is_already_staged_is_used_where_it_is_by_the_next_step(repo, images, capsys, monkeypatch):
    _consumer_repo(repo)
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    capsys.readouterr()
    staged = repo / ".kaos/local/staged"
    monkeypatch.chdir(repo)
    assert cli.main(["step", "run", "consume", str(repo), "--input", "clean=.kaos/local/staged/clean"]) == 0
    out = capsys.readouterr().out
    assert "input clean: the folder .kaos/local/staged/clean, used where it is" in out
    assert "CONSUME READS a.jpg,b.jpg,c.jpg" in out
    assert sorted(p.name for p in (staged / "clean").iterdir()) == ["a.jpg", "b.jpg", "c.jpg"]


def test_a_folder_nested_with_the_staged_input_is_refused_by_step_run_and_keeps_the_data(repo, images, capsys):
    _consumer_repo(repo)
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    capsys.readouterr()
    staged = repo / ".kaos/local/staged"
    inside = staged / "clean/sub"
    inside.mkdir()
    (inside / "d.jpg").write_bytes(b"x")
    assert cli.main(["step", "run", "consume", str(repo), "--input", f"clean={inside}"]) != 0
    assert (inside / "d.jpg").is_file() and (staged / "clean/a.jpg").is_file()


def test_a_mistyped_folder_is_refused_by_name_and_the_staged_input_stays(repo, images, capsys):
    _consumer_repo(repo)
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    capsys.readouterr()
    staged = repo / ".kaos/local/staged"
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}x"]) != 0
    assert "no such folder" in capsys.readouterr().err
    assert (staged / "dataset/a.jpg").is_file()


def test_a_sample_that_fails_leaves_the_staged_input_as_it_was(repo, images, monkeypatch, capsys):
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    capsys.readouterr()
    fake = FakeLakeFS()
    fake.add_repo("dataset-empty", metadata={"kaos.kind": "dataset"}, files={})
    fake.tag("dataset-empty", "v1")
    monkeypatch.setattr(sample.LakeFS, "connect", classmethod(lambda cls, *a, **k: fake.client()))
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", "dataset=dataset-empty@v1"]) != 0
    staged = repo / ".kaos/local/staged"
    assert (staged / "dataset/a.jpg").is_file() and not (staged / ".dataset.sampling").exists()


# ------------------------------------------- a kept output that a later step adds files to, or changes
GROW_ENTRY = '''import pathlib
from kaos_lib import step
step.start()
data = step.input("clean")
print("GROW READS", ",".join(sorted(str(p.relative_to(data)) for p in data.rglob("*") if p.is_file())))
action = pathlib.Path("action.txt").read_text().strip() if pathlib.Path("action.txt").is_file() else "cache"
if action == "cache":                       # what Ultralytics does: a cache file next to the labels
    (data / "labels").mkdir(exist_ok=True)
    (data / "labels" / "train.cache").write_bytes(b"cache")
elif action == "delete":
    (data / "a.jpg").unlink()
elif action == "resize":
    (data / "b.jpg").write_bytes(b"a longer image")
(step.output("m") / "w.txt").write_text("w")
step.result()
'''


def _grow_repo(repo, action="cache"):
    """A step that needs dataset-loading, reads its kept output 'clean' and, like yolo's model-training, writes into it."""
    (repo / "pipeline.py").write_text(
        "from kubecore.authoring import dataset, model, pipeline, step\n\n"
        "with pipeline('p') as p:\n"
        "    load = step('dataset-loading', kind='transform', inputs=['dataset'], produces=[dataset('clean')])\n"
        "    step('grow', kind='train', needs=[load], produces=[model('m')])\n")
    folder = repo / "steps/grow"
    (folder / "app").mkdir(parents=True, exist_ok=True)
    (folder / "app/__init__.py").write_text("")
    (folder / "Dockerfile").write_text("FROM python:3.12\n")
    (folder / "app/entry.py").write_text(GROW_ENTRY)
    (folder / "action.txt").write_text(action)
    fake_venv(folder)
    return repo


def test_a_kept_output_a_later_step_adds_files_to_is_read_again_without_a_download(repo, images, capsys):
    _grow_repo(repo)
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    capsys.readouterr()
    assert cli.main(["step", "run", "grow", str(repo)]) == 0
    assert "GROW READS a.jpg,b.jpg,c.jpg" in capsys.readouterr().out
    assert (repo / ".kaos/local/staged/clean/labels/train.cache").is_file()
    assert cli.main(["step", "run", "grow", str(repo)]) == 0                 # the second run: the kept folder again
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "GROW READS a.jpg,b.jpg,c.jpg,labels/train.cache" in text
    assert "downloading" not in text and "does not exist any more" not in text


@pytest.mark.parametrize("action,what", [("delete", "a.jpg is missing"), ("resize", "b.jpg changed")])
def test_a_kept_output_a_later_step_changed_stops_the_next_run_naming_the_step_to_run_again(repo, images, capsys,
                                                                                             action, what):
    _grow_repo(repo, action)
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    assert cli.main(["step", "run", "grow", str(repo)]) == 0
    capsys.readouterr()
    assert cli.main(["step", "run", "grow", str(repo)]) != 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert (f"the kept output 'clean' of dataset-loading was changed since dataset-loading wrote it ({what}); "
            "run `kaosctl step run dataset-loading` again.") in text
    assert "downloading" not in text and "does not exist any more" not in text
    assert cli.main(["step", "run", "dataset-loading", str(repo), "--input", f"dataset={images}"]) == 0
    (repo / "steps/grow/action.txt").write_text("cache")
    assert cli.main(["step", "run", "grow", str(repo)]) == 0                 # run again, as the message says: it works


# --- compose first, stop on ??? (kaos#3141) ---

def _composing(monkeypatch, text):
    monkeypatch.setattr(pipeline_engine, "compose", lambda root, py, profile, overrides, output: text)


def _record_environment(monkeypatch):
    calls = []
    real = run.ensure_environment
    monkeypatch.setattr(run, "ensure_environment", lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def test_missing_values_nested():
    params = {"train": {"epochs": "???", "opt": {"lr": 0.1, "w": ["???"]}}, "data": {"x": "???"}}
    assert run.missing_values(params, ["train"]) == ["train.epochs", "train.opt.w.0"]


def test_missing_value_outside_reads_ignored(repo, monkeypatch):
    _composing(monkeypatch, "summary:\n  label: x\ndata:\n  seed: 1\ntrain:\n  epochs: ???\n")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0


def test_missing_value_stops_run(repo, monkeypatch, capsys):
    _composing(monkeypatch, "summary:\n  label: x\ndata:\n  seed: ???\ntrain:\n  epochs: ???\n")
    calls = _record_environment(monkeypatch)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 1
    err = capsys.readouterr().err
    assert "data.seed have no default in config/: give them with --set data.seed=<value>" in err
    assert "train.epochs" not in err and calls == []


def test_compose_before_environment(repo, monkeypatch, capsys):
    def boom(*a, **k):
        raise run.KaosLibError("compose broke")
    monkeypatch.setattr(pipeline_engine, "compose", boom)
    calls = _record_environment(monkeypatch)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 1
    assert "compose broke" in capsys.readouterr().err and calls == []


def test_params_file_not_checked_for_missing(repo, tmp_path):
    p = tmp_path / "p.yaml"
    p.write_text("summary:\n  label: ???\ndata:\n  seed: 9\n")
    assert cli.main(["step", "run", "data-summary", str(repo), "--params-file", str(p)]) == 0


def test_params_file_bypasses_engine(repo, tmp_path, monkeypatch):
    def fail(*a, **k):
        raise AssertionError("engine resolved")
    for name in ("resolve_pin", "ensure", "compose"):
        monkeypatch.setattr(pipeline_engine, name, fail)
    p = tmp_path / "p.yaml"
    p.write_text("summary:\n  label: mine\ndata:\n  seed: 9\n")
    assert cli.main(["step", "run", "data-summary", str(repo), "--params-file", str(p)]) == 0


def test_existing_params_yaml_note(repo, capsys):
    (repo / "params.yaml").write_text("summary:\n  label: old\n")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    captured = capsys.readouterr()
    assert "NOTE" in captured.err and "--params-file params.yaml" in captured.err
    assert "Data summary" in (repo / ".kaos/local/params.yaml").read_text()


def test_compose_passes_root_and_offline(repo, monkeypatch):
    seen = {}
    pin = pipeline_engine.EnginePin("https://h/e.whl", "ab", "the platform at https://h", "1.2")
    monkeypatch.setattr(pipeline_engine, "resolve_pin", lambda *a, **k: seen.update(k) or pin)
    assert cli.main(["step", "run", "data-summary", str(repo), "--offline"]) == 0
    assert seen["root"] == repo and seen["offline"] is True


def test_host_line_names_engine_version_and_source(repo, monkeypatch, capsys):
    pin = pipeline_engine.EnginePin("https://h/e.whl", "ab", "the platform at https://h", "1.2")
    monkeypatch.setattr(pipeline_engine, "resolve_pin", lambda *a, **k: pin)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "settings composed from config/ with engine 1.2 (the platform at https://h)\n" in capsys.readouterr().err


def _compose_returns(monkeypatch, text, seen=None):
    def fake(root, args, local, **kw):
        if seen is not None:
            seen.update(kw)
        return text
    monkeypatch.setattr(run, "compose_params", fake)


def test_params_writes_file(repo, monkeypatch, capsys):
    _compose_returns(monkeypatch, "train:\n  epochs: 3\n")
    monkeypatch.chdir(repo)
    assert cli.main(["params", "."]) == 0
    assert (repo / "params.yaml").read_text() == "train:\n  epochs: 3\n"
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "wrote params.yaml (1 sections)"
    assert out[1] == "use it with: kaosctl step run <step> --params-file params.yaml"


def test_params_suppresses_existing_file_note(repo, monkeypatch):
    seen = {}
    _compose_returns(monkeypatch, "a:\n  b: 1\n", seen)
    assert cli.main(["params", str(repo), "--output", "o.yaml"]) == 0
    assert seen == {"note_existing": False} and (repo / "o.yaml").is_file()


def test_params_notes_missing_values_and_still_writes(repo, monkeypatch, capsys):
    _compose_returns(monkeypatch, "data:\n  seed: ???\nplatform:\n  x: ???\n")
    assert cli.main(["params", str(repo)]) == 0
    captured = capsys.readouterr()
    assert "NOTE" in captured.err and "data.seed" in captured.err and "platform.x" not in captured.err
    assert (repo / "params.yaml").is_file()


def test_params_refuses_overwrite(repo, monkeypatch, capsys):
    _compose_returns(monkeypatch, "new: 1\n")
    (repo / "params.yaml").write_text("old: 1\n")
    assert cli.main(["params", str(repo)]) == 1
    assert "--force" in capsys.readouterr().err
    assert (repo / "params.yaml").read_text() == "old: 1\n"


def test_params_force_overwrites(repo, monkeypatch):
    _compose_returns(monkeypatch, "new: 1\n")
    (repo / "params.yaml").write_text("old: 1\n")
    assert cli.main(["params", str(repo), "--force"]) == 0
    assert (repo / "params.yaml").read_text() == "new: 1\n"


def test_params_absolute_output(repo, monkeypatch, tmp_path):
    _compose_returns(monkeypatch, "new: 1\n")
    target = tmp_path / "elsewhere.yaml"
    assert cli.main(["params", str(repo), "--output", str(target)]) == 0
    assert target.read_text() == "new: 1\n"


def test_params_parser_has_set_and_output():
    args = cli.build_parser().parse_args(["params", "--set", "a=1", "--output", "x.yaml"])
    assert args.override == ["a=1"] and args.output == "x.yaml" and args.params_file is None


def test_params_paths_reachable_from_cwd(repo, monkeypatch, capsys):
    _compose_returns(monkeypatch, "a:\n  b: 1\n")
    monkeypatch.chdir(repo.parent)
    assert cli.main(["params", repo.name]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"wrote {repo.name}/params.yaml (1 sections)"
    assert out[1].endswith(f"--params-file {repo.name}/params.yaml")


def test_params_real_compose_no_existing_note(repo, monkeypatch, capsys):
    (repo / "params.yaml").write_text("old: 1\n")
    assert cli.main(["params", str(repo), "--force"]) == 0
    assert "NOTE: params.yaml" not in capsys.readouterr().err


def test_params_output_is_folder(repo, monkeypatch, capsys):
    _compose_returns(monkeypatch, "a: 1\n")
    (repo / "d").mkdir()
    assert cli.main(["params", str(repo), "--output", "d"]) == 1
    err = capsys.readouterr().err
    assert "is a folder: give a file name" in err and "--force" not in err


@pytest.fixture(autouse=True)
def _fresh_reads():
    from kaos_lib import support
    support._READS.clear()
    yield
    support._READS.clear()


def _platform_says(monkeypatch, value, reads=None):
    from kaos_lib import support
    reads = [] if reads is None else reads

    def read(root, timeout=3.0):
        reads.append(root)
        return support.PlatformRead("no-engine", "https://p.example.test", None, None, value)
    monkeypatch.setattr(support, "platform_engine_read", read)
    return reads


BEHIND_BLOB = {"version": "9.0.0", "supported": ">=0.3"}


def test_step_run_prints_notice_when_behind(repo, monkeypatch, capsys):
    reads = _platform_says(monkeypatch, BEHIND_BLOB)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    cap = capsys.readouterr()
    assert "WARNING:" in cap.err and "kaosctl upgrade" in cap.err and "pip install" not in cap.err
    assert "exited 0" in cap.out and len(reads) == 1


def test_step_run_notice_never_refuses_when_unsupported(repo, monkeypatch, capsys):
    _platform_says(monkeypatch, {"version": "9.0.0", "supported": ">=8"})
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "WARNING:" in capsys.readouterr().err


def test_step_run_notice_is_silent_when_current_or_unreachable(repo, monkeypatch, capsys):
    _platform_says(monkeypatch, {"version": "0.5.0", "supported": ">=0.3"})
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "WARNING" not in capsys.readouterr().err
    from kaos_lib import support
    support._READS.clear()
    _platform_says(monkeypatch, None)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "WARNING" not in capsys.readouterr().err


def test_step_run_reads_the_platform_once_for_the_notice_and_the_engine(repo, monkeypatch, capsys):
    reads = _platform_says(monkeypatch, BEHIND_BLOB)
    monkeypatch.setattr(pipeline_engine, "resolve_pin", real_resolve_pin)
    monkeypatch.setattr(run.pipeline_engine, "ensure", lambda *a, **k: None)
    cli.main(["step", "run", "data-summary", str(repo)])    # no engine published: composing stops, after one read
    assert len(reads) == 1


def test_step_run_with_params_file_reads_once_for_the_notice(repo, tmp_path, monkeypatch, capsys):
    reads = _platform_says(monkeypatch, BEHIND_BLOB)
    p = tmp_path / "p.yaml"
    p.write_text("summary:\n  label: mine\ndata:\n  seed: 9\n")
    assert cli.main(["step", "run", "data-summary", str(repo), "--params-file", str(p)]) == 0
    assert "kaosctl upgrade" in capsys.readouterr().err and len(reads) == 1


def test_step_run_offline_prints_no_notice_from_the_network(repo, monkeypatch, capsys):
    reads = _platform_says(monkeypatch, BEHIND_BLOB)
    assert cli.main(["step", "run", "data-summary", str(repo), "--offline"]) == 0
    assert reads == [] and "WARNING" not in capsys.readouterr().err


def test_a_fresh_cache_gives_the_notice_with_no_read(repo, monkeypatch, capsys):
    import datetime as dt
    from kaos_lib import addresses, support
    base = "https://p.example.test"
    (repo / ".kubecore").mkdir(exist_ok=True)
    (repo / ".kubecore/dataset-config.yaml").write_text(f"lakefsUrl: {base}\n")
    t0 = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(addresses, "now", lambda: t0)
    addresses.save_platform(base, BEHIND_BLOB)
    monkeypatch.setattr(addresses, "now", lambda: t0 + dt.timedelta(minutes=5))

    def never(root, timeout=3.0):
        pytest.fail("the platform was read")
    monkeypatch.setattr(support, "platform_engine_read", never)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "kaosctl upgrade" in capsys.readouterr().err
    monkeypatch.setattr(addresses, "now", lambda: t0 + dt.timedelta(days=3))    # stale, but --offline uses it
    assert cli.main(["step", "run", "data-summary", str(repo), "--offline"]) == 0
    assert "kaosctl upgrade" in capsys.readouterr().err


def test_a_cache_stamp_in_the_future_reads_again(repo, monkeypatch, capsys):
    import datetime as dt
    from kaos_lib import addresses
    base = "https://p.example.test"
    (repo / ".kubecore").mkdir(exist_ok=True)
    (repo / ".kubecore/dataset-config.yaml").write_text(f"lakefsUrl: {base}\n")
    t0 = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(addresses, "now", lambda: t0 + dt.timedelta(hours=1))
    addresses.save_platform(base, {"version": "0.5.0", "supported": ">=0.3"})
    monkeypatch.setattr(addresses, "now", lambda: t0)
    reads = _platform_says(monkeypatch, BEHIND_BLOB)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert len(reads) == 1 and "kaosctl upgrade" in capsys.readouterr().err


def test_a_stale_cache_reads_again_and_keeps_the_new_fields(repo, monkeypatch, capsys):
    import datetime as dt
    from kaos_lib import addresses
    base = "https://p.example.test"
    (repo / ".kubecore").mkdir(exist_ok=True)
    (repo / ".kubecore/dataset-config.yaml").write_text(f"lakefsUrl: {base}\n")
    t0 = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(addresses, "now", lambda: t0)
    addresses.save_platform(base, {"version": "0.5.0", "supported": ">=0.3"})
    monkeypatch.setattr(addresses, "now", lambda: t0 + dt.timedelta(minutes=11))
    reads = _platform_says(monkeypatch, BEHIND_BLOB)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert len(reads) == 1 and "kaosctl upgrade" in capsys.readouterr().err
    assert addresses.cached_support(base)[0]["version"] == "9.0.0"


# --- step run keeps the step's environment in step with the platform's kaos-lib (PRD 2649) ------------------------

PLATFORM = "https://p.example.test"
RECOMMENDS = "the version your platform recommends"


def _recommend(spec, index_url=None):
    from kaos_lib import addresses
    addresses.save_platform(PLATFORM, {"recommended": spec,
                                       **({"addresses": {"index_url": index_url}} if index_url else {})})


@pytest.fixture
def installs(monkeypatch):
    """`ensure_env` for real, but nothing is downloaded: the install is recorded (the requirements it was given)."""
    calls = []
    monkeypatch.setattr(pyenv, "find_uv", lambda which=None: None)
    monkeypatch.setattr(pyenv, "find_python", lambda minor, uv, which=None: (sys.executable, ""))
    monkeypatch.setattr(pyenv, "_install", lambda venv, req, uv: calls.append(req.read_text()) or proc.Result(0))
    return calls


def _built_with(repo, spec, flag=None):
    """The data-summary environment as `kaosctl dev --step data-summary` leaves it, with the platform recommending `spec`."""
    from kaos_lib.studio import dev
    _recommend(spec)
    step = steps.find(repo, "data-summary")
    assert dev.setup_step(step, flag, None, None).status in ("updated", "created")
    return step


def test_step_run_sets_the_environment_up_again_once_when_the_platform_recommends_another_kaos_lib(repo, installs, capsys):
    _built_with(repo, "==1.0.0rc34")
    capsys.readouterr()
    _recommend("==1.0.0rc35")
    before = len(installs)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    out = capsys.readouterr().out
    assert (f"data-summary: the environment is set up again: kaos-lib 1.0.0rc34 → 1.0.0rc35 ({RECOMMENDS})"
            in out.splitlines())
    assert len(installs) == before + 1 and "kaos-lib[zitadel]==1.0.0rc35" in installs[-1]
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0      # the next run: nothing to do
    assert "set up again" not in capsys.readouterr().out and len(installs) == before + 1


def test_step_run_leaves_out_the_old_kaos_lib_of_an_environment_an_older_kaosctl_made(repo, installs, capsys):
    _built_with(repo, "==1.0.0rc34")
    stamp = pyenv.step_env(repo / "steps/data_summary") / pyenv.STAMP
    old = json.loads(stamp.read_text())
    old.pop("kaos_lib")
    stamp.write_text(json.dumps(old))
    capsys.readouterr()
    _recommend("==1.0.0rc35")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert (f"data-summary: the environment is set up again: kaos-lib → 1.0.0rc35 ({RECOMMENDS})"
            in capsys.readouterr().out.splitlines())


def test_step_run_says_when_only_the_steps_own_requirements_changed(repo, installs, capsys):
    _built_with(repo, "==1.0.0rc35", flag="==1.0.0rc20")
    docker = repo / "steps/data_summary/Dockerfile"
    docker.write_text(docker.read_text().replace("PyYAML", "PyYAML requests"))
    capsys.readouterr()
    assert cli.main(["step", "run", "data-summary", str(repo), "--kaos-lib", "==1.0.0rc20"]) == 0
    assert ("data-summary: the environment is set up again: its requirements changed"
            in capsys.readouterr().out.splitlines())


def test_a_plain_step_run_leaves_an_environment_whose_kaos_lib_did_not_change_as_it_is(repo, installs, capsys):
    _built_with(repo, "==1.0.0rc35")
    docker = repo / "steps/data_summary/Dockerfile"
    docker.write_text(docker.read_text().replace("PyYAML", "PyYAML requests"))
    capsys.readouterr()
    before = len(installs)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "set up again" not in capsys.readouterr().out and len(installs) == before


def test_step_run_with_an_unchanged_recommendation_installs_nothing_and_says_nothing_new(repo, installs, capsys,
                                                                                         monkeypatch):
    _built_with(repo, "==1.0.0rc35")
    capsys.readouterr()
    before = len(installs)
    started = []
    real = proc.run
    monkeypatch.setattr(proc, "run", lambda argv, *a, **k: started.append(argv) or real(argv, *a, **k))
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert len(installs) == before and "set up again" not in capsys.readouterr().out
    assert started == []                     # not even the interpreter's version is asked


def test_step_run_offline_or_with_no_platform_keeps_the_environment_as_it_is(repo, installs, capsys):
    from kaos_lib import addresses
    _built_with(repo, "==1.0.0rc34")
    _recommend("==1.0.0rc35")
    capsys.readouterr()
    before = len(installs)
    assert cli.main(["step", "run", "data-summary", str(repo), "--offline"]) == 0
    assert len(installs) == before and "set up again" not in capsys.readouterr().out
    addresses.cache_path().unlink()                                    # no platform kept on this machine
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert len(installs) == before and "set up again" not in capsys.readouterr().out


def test_step_run_keeps_a_pinned_kaos_lib_with_no_rebuild_loop(repo, installs, capsys):
    _built_with(repo, "==1.0.0rc35", flag="==1.0.0rc20")
    before = len(installs)
    for _ in range(2):
        assert cli.main(["step", "run", "data-summary", str(repo), "--kaos-lib", "==1.0.0rc20"]) == 0
        assert "set up again" not in capsys.readouterr().out
    assert len(installs) == before


def test_step_run_stops_when_setting_the_environment_up_again_fails(repo, installs, capsys, monkeypatch):
    _built_with(repo, "==1.0.0rc34")
    _recommend("==1.0.0rc35")
    capsys.readouterr()
    monkeypatch.setattr(pyenv, "_install", lambda venv, req, uv: proc.Result(1, "", "no such version"))
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 1
    captured = capsys.readouterr()
    assert "cannot set up the environment of data-summary: installing the dependencies failed (output below)" \
        in captured.err
    assert "Running data-summary" not in captured.out


def _have():
    from importlib import metadata
    return metadata.version("kaos-lib")


def test_step_run_with_python_notes_a_kaos_lib_other_than_the_platforms(repo, capsys):
    _recommend("==0.0.1rc1")
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable]) == 0
    captured = capsys.readouterr()
    note = (f'NOTE: {sys.executable} has kaos-lib {_have()}; your platform recommends 0.0.1rc1. To use it: '
            f'{sys.executable} -m pip install "kaos-lib[zitadel]==0.0.1rc1"')
    assert (captured.out + captured.err).count("NOTE: " + sys.executable) == 1 and note in captured.err
    assert "Done: data-summary exited 0" in captured.out


def test_step_run_with_python_says_nothing_when_its_kaos_lib_is_the_platforms_or_offline(repo, capsys):
    _recommend(f"=={_have()}")
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable]) == 0
    captured = capsys.readouterr()
    assert "has kaos-lib" not in captured.out + captured.err
    _recommend("==0.0.1rc1")
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable, "--offline"]) == 0
    captured = capsys.readouterr()
    assert "has kaos-lib" not in captured.out + captured.err


def test_step_run_with_a_python_without_kaos_lib_gives_todays_error_and_no_note(repo, tmp_path, capsys):
    _recommend("==0.0.1rc1")
    bare = tmp_path / "bare-python"
    bare.write_text('#!/bin/sh\nexit 1\n')
    bare.chmod(0o755)
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", str(bare)]) == 1
    captured = capsys.readouterr()
    assert "cannot import kaos_lib" in captured.err and "has kaos-lib" not in captured.out + captured.err


INDEX = "https://europe-west1-python.pkg.dev/kaos-dev-511509/kaos-lib-rc/simple/"
DEV_WHEEL = ("https://europe-west1-python.pkg.dev/kaos-dev-511509/kaos-lib-rc/kaos-lib/kaos_lib-0.5.0rc35-py3-none-any.whl"
             "#sha256=" + "6" * 64)


def test_the_python_note_names_the_package_index_the_environment_would_use(repo, capsys):
    _recommend("==0.0.1rc1", index_url=INDEX)
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable]) == 0
    note = (f'NOTE: {sys.executable} has kaos-lib {_have()}; your platform recommends 0.0.1rc1. To use it: '
            f'{sys.executable} -m pip install --extra-index-url {INDEX} "kaos-lib[zitadel]==0.0.1rc1"')
    assert note in capsys.readouterr().err.splitlines()


def test_the_python_note_installs_a_recommended_wheel_by_its_address_with_no_index(repo, capsys):
    _recommend(f"@ {DEV_WHEEL}", index_url=INDEX)
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable]) == 0
    note = (f'NOTE: {sys.executable} has kaos-lib {_have()}; your platform recommends 0.5.0rc35. To use it: '
            f'{sys.executable} -m pip install "kaos-lib[zitadel] @ {DEV_WHEEL}"')
    assert note in capsys.readouterr().err.splitlines()


def test_the_python_note_never_prints_a_credential_of_the_index(repo, capsys):
    _recommend("==0.0.1rc1", index_url="https://user:t0ken-SECRET@pkg.example.test/simple/")
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable]) == 0
    err = capsys.readouterr().err
    assert "t0ken-SECRET" not in err and "user@" not in err
    assert "--extra-index-url https://pkg.example.test/simple/ " in err


def test_the_rebuild_line_names_a_recommended_wheel_by_its_version(repo, installs, capsys):
    _built_with(repo, "==0.5.0rc34")
    capsys.readouterr()
    _recommend(f"@ {DEV_WHEEL}")
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert (f"data-summary: the environment is set up again: kaos-lib 0.5.0rc34 → 0.5.0rc35 ({RECOMMENDS})"
            in capsys.readouterr().out.splitlines())


def _stamp(repo):
    return json.loads((pyenv.step_env(repo / "steps/data_summary") / pyenv.STAMP).read_text())


def test_the_stamp_keeps_where_the_kaos_lib_came_from(repo, installs):
    _built_with(repo, "==1.0.0rc35")
    assert (_stamp(repo)["kaos_lib"], _stamp(repo)["kaos_lib_source"]) == ("kaos-lib[zitadel]==1.0.0rc35", "recommended")
    _built_with(repo, "==1.0.0rc35", flag="==1.0.0rc20")
    assert _stamp(repo)["kaos_lib_source"] == "--kaos-lib"


def test_a_plain_step_run_leaves_a_kaos_lib_from_a_local_checkout_alone(repo, installs, capsys, tmp_path):
    checkout = tmp_path / "my-kaos-lib"
    checkout.mkdir()
    _built_with(repo, "==1.0.0rc34", flag=str(checkout))
    _recommend("==1.0.0rc35")
    capsys.readouterr()
    before = len(installs)
    for _ in range(2):
        assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
        captured = capsys.readouterr()
        assert "set up again" not in captured.out + captured.err
    assert len(installs) == before and _stamp(repo)["kaos_lib"].endswith(checkout.as_uri())


def test_a_step_run_that_names_another_kaos_lib_sets_it_up_and_names_a_path_in_plain_words(repo, installs, capsys,
                                                                                         tmp_path):
    checkout = tmp_path / "my-kaos-lib"
    checkout.mkdir()
    _built_with(repo, "==1.0.0rc35", flag=str(checkout))
    capsys.readouterr()
    assert cli.main(["step", "run", "data-summary", str(repo), "--kaos-lib", "==1.0.0rc35"]) == 0
    assert ("data-summary: the environment is set up again: kaos-lib from a path on this machine → 1.0.0rc35 "
            "(--kaos-lib)" in capsys.readouterr().out.splitlines())


def test_context_then_plain_runs_set_the_environment_up_once_not_back_and_forth(repo, installs, capsys, tmp_path):
    _built_with(repo, "==1.0.0rc35")
    ctx = tmp_path / "ctx.yaml"
    ctx.write_text("kaosLib:\n  spec: ==1.0.0rc36\n")
    capsys.readouterr()
    before = len(installs)
    lines = []
    for extra in (["--context", str(ctx)], [], ["--context", str(ctx)], []):
        assert cli.main(["step", "run", "data-summary", str(repo), *extra]) == 0
        lines += [l for l in capsys.readouterr().out.splitlines() if "set up again" in l]
    assert len(installs) == before + 1
    assert lines == [f"data-summary: the environment is set up again: kaos-lib 1.0.0rc35 → 1.0.0rc36 "
                     f"(the context file {ctx})"]


def test_a_kept_recommendation_kaosctl_refuses_keeps_the_environment_and_says_nothing_new(repo, installs, capsys):
    _built_with(repo, "==1.0.0rc35")
    _recommend("@ http://insecure.example.test/kaos_lib-1.0.0-py3-none-any.whl")      # not https: refused
    capsys.readouterr()
    before = len(installs)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    captured = capsys.readouterr()
    assert len(installs) == before and "set up again" not in captured.out
    assert "insecure" not in captured.out + captured.err


def test_a_bad_context_file_named_on_this_run_gives_the_error_kaosctl_dev_gives(repo, installs, capsys, tmp_path):
    from kaos_lib.studio import dev
    from kaos_lib.errors import KaosLibError
    _built_with(repo, "==1.0.0rc35")
    missing = tmp_path / "nope.yaml"
    with pytest.raises(KaosLibError) as dev_error:
        dev.setup_step(steps.find(repo, "data-summary"), None, str(missing), None)
    capsys.readouterr()
    assert cli.main(["step", "run", "data-summary", str(repo), "--context", str(missing)]) == 1
    assert str(dev_error.value) in capsys.readouterr().err


def test_the_next_run_tries_again_after_a_failed_rebuild(repo, installs, capsys, monkeypatch):
    _built_with(repo, "==1.0.0rc34")
    _recommend("==1.0.0rc35")
    real = pyenv._install
    monkeypatch.setattr(pyenv, "_install", lambda venv, req, uv: proc.Result(1, "", "offline index"))
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 1
    monkeypatch.setattr(pyenv, "_install", real)
    capsys.readouterr()
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "kaos-lib 1.0.0rc34 → 1.0.0rc35" in capsys.readouterr().out
    assert _stamp(repo)["kaos_lib"] == "kaos-lib[zitadel]==1.0.0rc35"


def test_the_python_note_follows_a_kaos_lib_named_on_the_same_command(repo, capsys, tmp_path):
    _recommend(f"=={_have()}")                                       # the platform's matches: no NOTE for it
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable,
                     "--kaos-lib", "==0.0.1rc1"]) == 0
    note = (f'NOTE: {sys.executable} has kaos-lib {_have()}; --kaos-lib asks for 0.0.1rc1. To use it: '
            f'{sys.executable} -m pip install "kaos-lib[zitadel]==0.0.1rc1"')
    assert note in capsys.readouterr().err.splitlines()
    ctx = tmp_path / "ctx.yaml"
    ctx.write_text("kaosLib:\n  spec: ==0.0.2rc1\n")
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable, "--context", str(ctx)]) == 0
    assert f"; the context file {ctx} names 0.0.2rc1. To use it: " in capsys.readouterr().err
    _recommend("==0.0.1rc1")
    assert cli.main(["step", "run", "data-summary", str(repo), "--python", sys.executable,
                     "--kaos-lib", f"=={_have()}"]) == 0                # what you named wins over the platform's
    assert "has kaos-lib" not in capsys.readouterr().err


def test_an_environment_set_up_before_signing_in_follows_the_platform_once(repo, installs, capsys):
    from kaos_lib.studio import dev
    step = steps.find(repo, "data-summary")
    assert dev.setup_step(step, None, None, None).status in ("updated", "created")       # no platform kept yet
    assert (_stamp(repo)["kaos_lib"], _stamp(repo)["kaos_lib_source"]) == ("kaos-lib[zitadel]==0.4.0rc20", "dockerfile")
    _recommend("==1.0.0rc35")                                                             # then: kaosctl login
    capsys.readouterr()
    before = len(installs)
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert (f"data-summary: the environment is set up again: kaos-lib 0.4.0rc20 → 1.0.0rc35 ({RECOMMENDS})"
            in capsys.readouterr().out.splitlines())
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "set up again" not in capsys.readouterr().out and len(installs) == before + 1


def test_an_environment_from_kaosctls_own_version_follows_the_platform(repo, installs, capsys):
    stamp_path = pyenv.step_env(repo / "steps/data_summary") / pyenv.STAMP
    _built_with(repo, "==1.0.0rc34")
    stamp_path.write_text(json.dumps({**_stamp(repo), "kaos_lib_source": "own-version"}))
    _recommend("==1.0.0rc35")
    capsys.readouterr()
    assert cli.main(["step", "run", "data-summary", str(repo)]) == 0
    assert "kaos-lib 1.0.0rc34 → 1.0.0rc35" in capsys.readouterr().out


def test_the_result_of_a_failed_step_is_not_kept_for_the_next_one(tmp_path, capsys):
    """Neither its last good result nor the failed one: the next step sees the step as not run."""
    work, results = tmp_path / "work", tmp_path / "results"
    (work / "output").mkdir(parents=True)
    results.mkdir()
    failed = '{"version":1,"status":"failed","failure":{"code":"run_disk_full"}}'
    (work / "output" / "kaos-result.json").write_text(failed)
    (results / "train.json").write_text('{"version":1,"status":"ok"}')
    run.print_result(types.SimpleNamespace(name="train"), work, results, tmp_path / "staged")
    assert not (results / "train.json").exists()
    assert capsys.readouterr().out == ("Result of train: none, the step failed. The steps that need it would see it as "
                                       "not run.\n")
    (results / "train.0.json").write_text(failed)
    entry, ran = run.matrix_upstream("train", [{"lr": 1}], results)
    assert entry["items"] == [{"index": 0, "values": {"lr": 1}, "status": "failed"}] and ran == 0
