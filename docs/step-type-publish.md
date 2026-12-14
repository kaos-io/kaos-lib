# publish

## What it is for

A `publish` step delivers a result: registers a model, calls a service, copies files out. It writes nothing the platform
keeps, so it produces nothing. It reads what the step before it made, and hands on what it delivered.

## The contract

| | |
|---|---|
| **Must** | nothing about what it produces |
| **May** | read earlier steps (`needs=`) and datasets (`inputs=`); hand on values, such as the name it delivered under; set `when=`, `gpu=True` |
| **Must not** | produce anything: no `produces=` |

## Where it runs

On the platform's own machines, always. The run form offers a `publish` step no HPC (Slurm) class.

## What the platform does

- Checks, when the pipeline is built, that the step has no `produces=`.
- Runs the step on the platform's own machines, and never makes an HPC (Slurm) variant of it.
- Gives later steps the values it hands on. The record of the delivery (an address, an id) goes in
  `step.result(delivered=...)`, not in a file.
- Runs it only when its `when=` is true. A `publish` step is often run only when the evaluation passed:
  `when="evaluate.passed == true"` ([Conditions and skipping](conditions-and-skipping.md)).

## A complete minimal example

```python title="pipeline.py"
--8<-- "examples/flows/publish/pipeline.py:6:8"
```

```python title="steps/register/app/entry.py"
--8<-- "examples/flows/publish/steps/register/app/entry.py"
```

```yaml title="config/registry.yaml"
--8<-- "examples/flows/publish/config/registry.yaml"
```

```yaml title="config/config.yaml"
--8<-- "examples/flows/publish/config/config.yaml"
```

```python title="steps/train/app/entry.py (the step before it)"
--8<-- "examples/flows/publish/steps/train/app/entry.py"
```

`step.input("model")` is the model `train` wrote. `step.result(delivered=name)` is the whole record of the delivery.

### Recipe: train, evaluate, register a model with MLflow

Three steps: `train` logs the model, `evaluate` scores it, and `register` (a `publish` step) registers it in the
project's MLflow only when the score passed. kaos-lib has no register call of its own: use MLflow's, under a name that
starts with your app's name. kaos-lib notes the registered version in the step's `writes` ([Models in MLflow](data-writes.md#models-in-mlflow)).

```python title="pipeline.py"
from kubecore.authoring import model, step  # provided by the platform

train = step("train", kind="train", produces=[model("model")])
evaluate = step("evaluate", kind="evaluate", needs=[train])
register = step("register", kind="publish", needs=[train, evaluate], when="evaluate.passed == true")
```

```python title="steps/train/app/entry.py"
import mlflow
import mlflow.sklearn
from kaos_lib import mlflow as tracking
from kaos_lib import step
from sklearn.linear_model import LogisticRegression

ctx = step.start()
tracking.mlflow()  # signs in and points `mlflow` at the project's server
mlflow.set_experiment(ctx.app)  # the name starts with the app's name
with mlflow.start_run(run_name=ctx.run):
    model = LogisticRegression().fit(X, y)  # your training
    info = mlflow.sklearn.log_model(model, name="model")  # logged, not registered yet
mlflow.sklearn.save_model(model, str(step.output("model") / "sklearn"))  # the files of the model output of `train`
step.result(model_uri=info.model_uri)
```

```python title="steps/evaluate/app/entry.py"
import mlflow.sklearn
from kaos_lib import mlflow as tracking
from kaos_lib import step

ctx = step.start()
tracking.mlflow()
model = mlflow.sklearn.load_model(step.upstream("train").values["model_uri"])
score = float(model.score(X_test, y_test))  # your measuring
step.result(score=score, passed=score >= 0.9)
```

```python title="steps/register/app/entry.py"
import mlflow
from kaos_lib import mlflow as tracking
from kaos_lib import step

ctx = step.start()
tracking.mlflow()
uri = step.upstream("train").values["model_uri"]
version = mlflow.register_model(uri, f"{ctx.app}.classifier")
step.result(registered=f"{ctx.app}.classifier", version=version.version)
```

To register straight from `train`, pass `registered_model_name=f"{ctx.app}.classifier"` to `mlflow.sklearn.log_model`
and drop the `register` step. Use the call of your framework's flavor (`mlflow.pytorch.log_model`, and so on).

The image of each step needs what its flavor needs: `mlflow.sklearn` needs `scikit-learn`, `pandas` and `skops` in that step's
requirements ([Add packages](add-packages.md)). kaos-lib brings `mlflow-skinny`, which has none of them. A step that
lacks one fails at the import or at `log_model`, so run each step once on your machine first
([Try it locally](try-it-locally.md)).

## Common mistakes

| the mistake | what you get |
|---|---|
| a `produces=` on a `publish` step | `kaosctl lint`: `L-E07`, `Step 'register': a publish step delivers a result and produces nothing here. Remove produces=, or give the step the kind of the work it does.` The platform's check says the same with a small `s` |
| an HPC (Slurm) class chosen on the run form | `step 'register' cannot run on class '...': a publish step never runs on HPC (Slurm). Choose one of: ...` The run is refused before it starts |
| writing the record of the delivery into a file | nothing is saved for it. Put it in the values of `step.result(...)` |
| a delivery that must not repeat on a retry | the platform runs a step again when its machine is lost: make the call safe to repeat |

## Related

[Step types](step-types.md) · [Conditions and skipping](conditions-and-skipping.md) · [Pass things on](pass-things-on.md) ·
[Your contract with the platform](contract.md)
