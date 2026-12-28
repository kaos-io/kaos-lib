# 10. Try it locally

You have the app from the earlier pages. On your laptop, with no cluster and no upload, you run a step, test it, and
check the pipeline before you push. Install `kaosctl` as on [page 1](run-it.md#install-kaosctl). Run every command in
the folder of your app.

## Test a step

`kaos_lib.testing.running` gives a step what the platform gives it: the settings, the folders of its inputs and the
results of the steps before it. You call the step's `main()` and read what it handed on.

Save this as `step_tests/test_prepare.py` in your app. Install pytest once, in the Python environment where you
installed kaos-lib: `pip install pytest`.

```python title="step_tests/test_prepare.py"
--8<-- "examples/first-pipeline/try-locally/step_tests/test_prepare.py"
```

```bash
python -m pytest step_tests
```

pytest lists a dot for each test that passes, and one test of `step_tests` is `test_train.py` from
[page 8](long-jobs.md), if you saved it. Nothing is uploaded. The arguments of `running` are in the
[Reference](reference.md#test-a-step-kaos_libtestingrunningtmp_path-kwargs).

## Run steps the way the platform does

`kaosctl step run <step>` starts the step with `python -m app.entry`, in the step's own Python environment. It makes the
environment when there is none; `kaosctl dev` makes one for every step. When the kaos-lib your platform recommends
changes (for example after a release), the next `kaosctl step run` sets the step's environment up again and prints one
line that names the old and the new version. This holds too for an environment set up before you signed in. With
`--offline` it uses the environment as it is. A kaos-lib you chose yourself (`kaosctl dev --kaos-lib` or `--context`)
stays until you name another.

You write no settings file. On every run kaosctl composes the settings from `config/` with the pipeline engine of your
platform, the same one the platform uses, and prints which engine it used:

```text
settings composed from config/ with engine 0.5.0 (the platform at example.com)
```

Sign in once with `kaosctl login` inside your app folder: kaosctl uses the engine of a platform only after you signed in
to it. To change a value for one run, give `--set key=value` (for example `--set prepare.min_bytes=100`); repeat the flag for more.

`prepare` reads the folder `toy` of [page 1](run-it.md#put-a-few-files-in-a-dataset). `hello-world` also reads a
reference dataset, so make a folder of three small files for it first:

```bash
mkdir reference && printf 'a\n' > reference/a.txt && printf 'b\n' > reference/b.txt && printf 'c\n' > reference/c.txt
```

The step names and the `--set` keys come from your own `pipeline.py` and `config/` files: here `prepare` and
`hello-world`; in the yolo template, for example, `model-registration` and `registration.registered_model_name`.

```bash
kaosctl step run prepare --input dataset=./toy
kaosctl step run hello-world --input reference=./reference
```

The output is abridged here:

```text
  input dataset: the folder ./toy
Running prepare: python -m app.entry (run local-20261112t034217z; ...)
[prepare] kept 2 of 3 files
Result of prepare (kept in .kaos/local/results/prepare.json):
  values: {"files": 2, "dropped": 1}
  read    dataset: dataset-dataset at 0fbede0b4d6d
  wrote   clean (dataset): .kaos/local/staged/clean
  wrote   dropped-files (artifact): .kaos/local/staged/dropped-files
Done: prepare exited 0. Next: kaosctl step run <the step that needs prepare>, or kaosctl build prepare
  input reference: the folder ./reference
  upstream prepare: from its last local run (prepare.json)
Running hello-world: python -m app.entry (run local-20261112t034217z; ...)
[hello-world] hello (my-experiment-v1): 2 files (12 bytes) in clean, 3 in the reference, 1 dropped by prepare: empty.txt
Result of hello-world (kept in .kaos/local/results/hello-world.json):
  values: {"files": 2, "size": 12, "reference": 3}
  read    reference: dataset-reference at 8306d71f5aba
  read    clean: dataset-myapp-clean at b2e7b6573672
  wrote   report (artifact): .kaos/local/staged/report
Done: hello-world exited 0. Next: kaosctl step run <the step that needs hello-world>, or kaosctl build hello-world
```

A step that needs an earlier step finds that step's last local result, so run them in order. A step that reads the output of a step in `needs=` needs no `--input` for it, as long as that name is not in the step's own `inputs=`.
To feed a folder that is already in `.kaos/local/staged/<name>` (for example an earlier step's output) to `--input <name>`, give it as it is: it is used where it is. Nothing is copied or deleted; only its record is updated.
kaos-lib 0.5.0rc28 and earlier delete that folder: copy it outside `.kaos/local/staged/` first and pass the copy.
A kept output stays usable when a later step adds files to it, such as the caches a training step writes next to its labels. When a step deletes or changes a file of it, or deletes the whole folder, the next run stops and names the step to run again: run that step again with `kaosctl step run <step>`.
Nothing is uploaded: outputs
stay in `.kaos/local/staged/<name>/`.

### Keep MLflow on your machine

Without a flag, what a step sends to MLflow (runs, metrics, artifacts, model versions) goes to your project's MLflow,
and `kaosctl step run` prints a NOTE when the step's code uses MLflow. Add `--mlflow-local` to keep all of it on your
machine, in `.kaos/local/mlflow`. The model registry works there too, so a registration step can be tried in full. A
tag that a step puts on a local output in the data store stays on your machine too. Use the flag for every step of
the local run, so that each step finds the MLflow runs of the one before it. After the result, kaosctl prints how to
look at the store, for example:

```text
MLflow output kept in .kaos/local/mlflow. See it with: mlflow ui --backend-store-uri sqlite:////home/me/app/.kaos/local/mlflow/mlflow.db
```

The store is a SQLite file when the step's Python has the full `mlflow` package, and a folder (`mlruns`) when it has only
the MLflow client that kaos-lib installs.

Every flag, and what `--params-file` and `--python` do, is in the
[Reference](reference.md#kaosctl-step-run).

### See or edit the settings

`kaosctl params` composes the same settings and writes them to a file, `params.yaml` in your app folder, so you can read
and edit them:

```bash
kaosctl params
kaosctl step run prepare --params-file params.yaml --input dataset=./toy
```

It does not overwrite a file that exists unless you give `--force`; `--output FILE` writes elsewhere. A `params.yaml` in
your app folder is never used on its own: `kaosctl step run` prints a NOTE and composes from `config/`. Give
`--params-file params.yaml` to run with it. A file you give with `--params-file` always wins: nothing is composed or
checked, so no platform is asked.

A value with no default in `config/` is written `???`. If a step reads a section with one, `kaosctl step run` stops before
it builds the step's environment and names the keys: give them with `--set <key>=<value>`. `kaosctl params` lists them in a NOTE
and still writes the file.

A settings file you write yourself is optional. This one has the values of the first pipeline, and is what `--params-file`
takes:

```yaml title="params.yaml (optional)"
--8<-- "examples/first-pipeline/try-locally/params.yaml"
```

### Offline, or a platform without an engine

kaosctl asks your platform for its engine, waits 3 seconds, and reuses an answer less than 10 minutes old. When the
platform cannot be reached it uses the engine that platform published when you last asked, and says so with the date in a
NOTE. `--offline` skips the network and does the same. This works only for a platform you signed in to with
`kaosctl login`.

A platform that answers but does not publish its engine yet (for example before its next release) stops the run with a
message that names `--engine-wheel`. Until it does, ask your platform team for the engine's wheel address and checksum
and give them as `--engine-wheel 'URL#sha256=...'`, or once for the shell as `KAOS_ENGINE_WHEEL`. Or run with
`--params-file`. Unset `KAOS_ENGINE_WHEEL` once your platform publishes its engine: while it is set it wins, and your
local engine can differ from the platform's.

## Check the pipeline

```bash
kaosctl lint
```

```text
steps/hello_world/Dockerfile:3:1: info L-D07 RootUser: The image of step 'hello-world' runs as root (no USER). ...
steps/prepare/Dockerfile:3:1: info L-D07 RootUser: The image of step 'prepare' runs as root (no USER). ...
skipped L-E03 UnknownClass: the catalogue has no list of compute classes (give --context, the project's platform context)
skipped L-I03 Schedules: ...
0 errors, 0 warnings, 2 infos; 2 rules skipped. Rule set 2.1.0; facts from: built-in default.
```

`kaosctl lint` reads `pipeline.py`, `config/` and the Dockerfiles as text and runs nothing. With a step's `kind=` taken
off:

```text
pipeline.py:19:15: error L-E07 StepDeclaration: Step 'prepare' has no kind=, which every step declares: one of ingest, transform, train, evaluate, publish, control.
```

The exit code is 0 without errors and 2 with one. The platform runs the same check on every pull request. A check that
needs facts about your project, such as the list of classes, is skipped, never passed, until you give `--context`.
[Reference](lint.md) lists every rule.

Next: [A real pipeline](a-real-pipeline.md).
