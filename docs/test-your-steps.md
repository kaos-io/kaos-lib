# Test your steps

**You want** to know that a step does what you think before you push it. You call its `main()` from a test, with the
settings, inputs and earlier results you choose. Nothing is uploaded, no login is needed, and no cluster is involved.

## The shape of a test

`kaos_lib.testing.running` gives the step what the platform gives it. You call `main()`, then read what the step
handed on (`run.result`) and what it wrote (`run.output(name)`).

Save the file as `step_tests/test_prepare.py` in your app. Install pytest once, in the Python environment where you
installed kaos-lib: `pip install pytest`.

```python title="step_tests/test_prepare.py"
--8<-- "examples/first-pipeline/try-locally/step_tests/test_prepare.py"
```

```bash
python -m pytest step_tests
```

## What you give it

`running` takes `params`, `inputs`, `upstream`, `upstream_writes` and `produces`, and the fields `kind`, `name`, `app` and
`experiment`. Each argument, and the call of the step that reads it, is in the
[Reference](reference.md#test-a-step-kaos_libtestingrunningtmp_path-kwargs).

## What to assert

- `run.result["values"]`: what the step handed to the next one.
- `run.output("name")`: the folder the step wrote. List it, read a file.
- `run.result["reads"]` and `run.result["writes"]`: what the step recorded as read and written. A model the step logs, registers or loads through MLflow is there too, with `repo` `"mlflow"` ([Models in MLflow](data-writes.md#models-in-mlflow)).

A step that breaks a rule raises `kaos_lib.errors.StepError`; assert it with `pytest.raises`. A step that ends without
`step.result()` fails the test run with exit code 1, as it would on the platform.

## A step that copes with a skipped step

Give an earlier step the value `None`: it did not run. The step must work with and without it.

```python title="step_tests/test_final.py"
--8<-- "examples/flows/skip/step_tests/test_final.py:15:40"
```

A step that was skipped by `step.skip()` has a reason. Give it with `upstream_skipped={"evaluate": "the reason"}`: the
step then finds `step.skipped("evaluate")` set. A step that ends itself with `step.skip(...)` raises `SystemExit` with
code 0: call it inside `pytest.raises(SystemExit)`, and read `run.result` for `{"status": "skipped", "reason": ...}`
([Conditions and skipping](conditions-and-skipping.md)).

## A step with `matrix=`

A step with `matrix=` runs once for each combination ([Sweeps](sweeps.md)). Test one run of it with `matrix=`, the values
of that run, and `matrix_index`, its number. The step reads them as `params["lr"]`, and its output is `run.output(name, item=index)`:

```python
with testing.running(tmp_path, name="train", produces=[("model", "model")],
                     matrix={"lr": 0.01, "batch": 16}, matrix_index=2, matrix_of=6) as run:
    entry.main()
assert run.output("model", item=2).is_dir()
```

Test the step after it with `upstream_matrix`: the list of the runs, in order. Each run has the values `matrix`, what it
handed on (`values`), what it saved (`writes`, `reads`) and a `status`: `"ok"` (the default), `"failed"` or `"skipped"` with a `reason`.

```python
items = [{"matrix": {"lr": 0.1}, "values": {"loss": 0.4}, "writes": {"model": tmp_path / "m0"}},
         {"matrix": {"lr": 0.01}, "status": "failed"}]
with testing.running(tmp_path, name="pick-best", kind="evaluate", produces=[("artifact", "winner")],
                     upstream_matrix={"train": items}) as run:
    entry.main()
```

The entries of the list are the ones [Sweeps](sweeps.md#pick-the-best) describes. Cover a failed run: the step must still
pick from the others.

## A step that stops and continues

Ask the step to stop after the second pass, check that it ended with exit code 85, and run it again with the same
checkpoint folder. Save it as `step_tests/test_train.py`.

```python title="step_tests/test_train.py"
--8<-- "examples/first-pipeline/long-job/step_tests/test_train.py"
```

## Run the steps one after the other

To run a step the way the platform does, with `python -m app.entry` and the result kept for the next step, use
`kaosctl step run`. [Try it locally](try-it-locally.md#run-steps-the-way-the-platform-does) shows it. To check the
pipeline file without running anything, use `kaosctl lint`.
