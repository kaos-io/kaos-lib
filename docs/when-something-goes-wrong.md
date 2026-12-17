# When something goes wrong

Find the message you see, read what it means, do what it says. The messages are written as the library and the platform
print them; `...` stands for a name or a number that is yours. Every message that starts with `ERROR:` ends the step or
the command.

## A run fails

| you see | it means | do this |
|---|---|---|
| `input 'dataset': dataset-default holds no files at the version this run read (latest). Push data to it with kaosctl dataset push <folder> dataset-default, or choose another dataset for 'dataset' on the run form.` | the dataset the step reads is empty at that version. A new app's first run reads the empty default dataset | push files and merge the pull request, as on [page 1](run-it.md#put-a-few-files-in-a-dataset), or pick another dataset on the run form |
| `ERROR: step '...' ended without step.result(): the next step would get nothing. Call step.result() as the last line.` | the step finished, or exited with 0, without handing a result | end the step with `step.result()`, with no values if there are none |
| `'x' is not an input of step 'y'. Its inputs are: ... Add it to inputs=[...] in pipeline.py.` | the step asked for a name it did not declare | declare it in `inputs=`, or name the step that makes it in `needs=` |
| `'x' is not produced by step 'y'. It produces: ... Add it to produces=[...] in pipeline.py.` | `step.output("x")` for an output the step did not declare | add `dataset("x")`, `model("x")` or `artifact("x")` to `produces=` |
| `step 'x' is not upstream of 'y'. Add needs=['x'] in pipeline.py.` | `step.upstream("x")` without `needs=` | add the step to `needs=` |
| `step 'x' did not run, so it left no result, and 'y' needs it.`, `step 'x' was skipped (reason), so it left no result, and 'y' needs it.` and `input 'x' of step 'y' is not there, and ... did not run or was skipped` | `x` was skipped by its `when=` or ended itself with `step.skip()` | read it with `optional=True`: [Conditions and skipping](conditions-and-skipping.md#what-a-step-that-needs-a-skipped-step-sees) |
| `output 'x' was not written: step 'y' declares it in produces= and never called step.output('x').` | a declared output was never asked for | write into `step.output("x")`, or take it out of `produces=` |
| `output 'x' is empty: the step wrote no files into ...` | the folder holds no files | write a file into it. Nothing was saved |
| `output 'x' failed its check: it holds N files; at least M are needed` | a `step.check("x", min_files=M)` was not met | fix what the step writes. Nothing was saved |
| `output 'x' holds a file in .kaos/` | a dataset output has a file under `.kaos/` | write it elsewhere: the platform keeps that folder |
| `the result costs N; the limit is 8192.` | the values passed to `step.result()` are too big | send metrics to MLflow, and files in an output: [Pass things on](pass-things-on.md) |
| `result value 'x' is a ...; values are text, numbers, booleans, lists and objects.` | a value that is not plain data, for example a numpy array | convert it: `int(x)`, `x.tolist()` |
| `this app may not write dataset-...: only what the step declares in produces=[...] in pipeline.py can be written.` | the step wrote a dataset another app declares, or one it did not declare | declare it in `produces=`, or write a dataset of your own |
| `dataset-... does not exist. The platform creates the dataset or the outputs of an app when its pipeline declares them in produces=[...]; it is there shortly after that change is merged.` | the first run started before the platform made the dataset | run again shortly: it is made soon after the change that declares it is merged |
| `FAILED: Promoted by this run: ... Not promoted, because another run promoted the dataset first: dataset 'clean' (dataset-...) ... Another run moved a dataset, so trying this task again cannot finish it: start a new run to promote clean.` | another run moved `latest` of the dataset while this one was running | start a new run to promote the datasets the message names. Every version of this run is kept and can be read by its exact version |
| `FAILED: Promoted by this run: ... Dataset 'x' (...) could not be promoted: ... The data store did not answer as needed: try again.` | the data store failed between two moves of `latest` | the platform tries again by itself; a dataset this run moved is recognised. If it still fails, start a new run ([what is left](data-writes.md#if-the-end-of-the-run-is-cut-short)) |
| `... rejected the credential this step was given, or it has expired. The app cannot fix this: report it to the platform team with the run's name` | the step's sign-in was refused | report it with the run's name; your code cannot fix it |
| `KAOS: this GPU step cannot reach the NVIDIA driver (libcuda.so.1 not found: ...); the image or node is not set up for GPU` | the GPU machine the step got has no usable driver | pick a class that has a GPU; if it has one, tell your platform contact |
| `ERROR: this is not a pipeline step: KAOS_STEP_CONTEXT is not set. Run the step with: kaosctl step run <step>` | you started `entry.py` by hand | use `kaosctl step run`, or [a test](test-your-steps.md) |

## Messages that need no action

| you see | it means |
|---|---|
| `kaos-lib: ... could not be reached (...); the sign-in is tried again in N seconds.` | the sign-in service did not answer. A short outage is normal: the step tries again for about two and a half minutes and goes on when it answers. Do nothing. If the tries run out the step fails with `cannot reach ...` and the name of the sign-in service |
| `output 'x': the same content as the last version of dataset-... (...); no new version.` | the step wrote the files the last version already holds |
| `output 'x': sealed dataset-... at ... (kept as ...). It becomes the latest when the whole run has ended well, if the run form's promote-x is ticked.` | the step made its version; `latest` moves at the end of the run, if `promote-<name>` is `true` and every step went well |
| `output 'x': 0 file(s) to upload, 0 to delete, 0 unchanged since the last version of dataset-..., 201 reused from an earlier run (copied, not uploaded).` | the files are the ones an earlier run sealed and did not move `latest` to: they were copied, not uploaded again. The run still has its own version |
| `output 'x': 1 of the 201 file(s) could not be copied and were uploaded.` | a file of an earlier run could not be copied, so this step uploaded it. Nothing to do |

## A pipeline or a run is refused

`kaosctl lint` reports these before you push; the platform reports them when it builds the pipeline or starts the run.
The sentences, with what each means and what to do, are in
[What the platform refuses](contract.md#what-the-platform-refuses). Each lint rule has a page: [Lint checks](lint.md).

## On the run form

| you see | it means |
|---|---|
| a step offers only machines of your project and no HPC (Slurm) class | a step that makes a dataset is not offered HPC (Slurm) classes. Its neighbours are |
| a step offers no GPU class | a step is offered GPU classes when it declares `gpu=True` |
| no HPC (Slurm) class at all | your project is not connected to a site, or the allocation of that class is used up: ask your platform contact |

### Why an HPC (Slurm) step waits or is refused

The status of a step says why. These are the reasons you can meet:

| reason | meaning | what to do |
|---|---|---|
| `WaitingForBudget` | the project's allocation covers the step once running steps end | wait |
| `ConcurrencyLimit` | the project runs as many Slurm jobs as it may | wait |
| `BudgetBlocked` | the step needs more node-hours than the project's share has left this month | shorten it, or ask your platform contact |
| `SiteLimit` | the site's monthly limit for the account is used up | ask your platform contact |
| `SubmitLimit` | the site allows only so many queued and running jobs, and the project has that many. The step fails | run it again when jobs have ended |
| `DatasetNotStaged` | a dataset of more than 50 GB could not be copied to the site in the time allowed. The step fails before it is sent | run the step again: the copy goes on from the files already on the site ([what is copied](data-reads.md#a-dataset-a-step-made-read-on-hpc-slurm)) |
| `GPUViolation` | the step used a GPU that was not its own, on a node several steps share | use only the GPU the step is given |

## On your laptop

| you see | it means | do this |
|---|---|---|
| `ERROR: cannot compose the settings from config/: no pipeline engine: run kaosctl login for your platform once (it names its engine), or give --engine-wheel / $KAOS_ENGINE_WHEEL, or write a params.yaml and pass --params-file.` | kaosctl found no engine: you have not signed in to your platform, or it cannot be reached and kaosctl kept none | run `kaosctl login` inside your app folder once; or give `--engine-wheel` or `--params-file` |
| `ERROR: ... your platform at <host> does not publish its pipeline engine yet: give --engine-wheel / $KAOS_ENGINE_WHEEL, or write a params.yaml and pass --params-file` | the platform answered and names no engine (for example before its next release). The engine kept earlier is not used | ask your platform team for the engine's wheel address and checksum, and give `--engine-wheel 'URL#sha256=...'` or set `KAOS_ENGINE_WHEEL`; or pass `--params-file` |
| `ERROR: ... the platform at <host> names engine <version>; run kaosctl login for this platform to use it (or pass --params-file)` | kaosctl uses a platform's engine only after you signed in to that platform | run `kaosctl login` inside your app folder |
| `ERROR: ... the platform's engine needs a newer kaosctl: run kaosctl upgrade (or pass --params-file)` | the engine is newer than your kaosctl can call | run `kaosctl upgrade` |
| `ERROR: <key> have no default in config/: give them with --set <key>=<value>` | a section the step reads holds `???` | give each value with `--set key=value`, or write it in `config/` |
| `NOTE: platform <host> not reachable; using its engine <version> kept <date>` and `NOTE: --offline; using the engine <version> the platform at <host> published, kept <date>` | the platform did not answer in 3 seconds, or you gave `--offline`. kaosctl uses the engine that platform published when you last asked | nothing; the run goes on |
| `NOTE: params.yaml in the app folder is not used: the settings are composed from config/. To run with that file instead, pass --params-file params.yaml.` | a `params.yaml` lies in your app folder | pass `--params-file params.yaml` to use it, or ignore the NOTE |
| `ERROR: params.yaml already exists: pass --force to overwrite it, or --output to write elsewhere.` | `kaosctl params` does not overwrite a file | give `--force` or `--output FILE` |
| `WARNING: kaos-lib ... is supported; ... is available. Fix: run kaosctl upgrade` | your kaosctl is behind your platform's recommendation. The step runs | run `kaosctl upgrade` when it suits you |
| `--python x: no such interpreter (/path/x).` | the Python you named is not at that path. A relative path is read from the folder you run the command in | give a path that exists from there, or an absolute one |
| `--python x cannot import kaos_lib: install kaos-lib into that ...` | that Python has no kaos-lib | install kaos-lib into it |
| `not signed in. Run kaosctl login ...` | no sign-in on this machine | run `kaosctl login` inside your app folder |
| `your kaosctl login session has expired: run kaosctl login again.` | the session ended | `kaosctl login` again |
| `no step named 'x' in ... Steps: ...` | a typo in the step name | use one of the names listed |

## Datasets and commands

| you see | it means | do this |
|---|---|---|
| `cannot determine the data store URL ...` | `kaosctl` does not know your project | run it inside your app folder, or pass `--url` |
| `... has no version v3. Available: v1, v2.` | the version does not exist | `kaosctl dataset versions <repo>`; release a version after the pull request is merged |
| `nothing new to release: the head of ... main is already v2.` | nothing changed since `v2` | merge a pull request first |
| `'x' is not a dataset reference: write <repository>@<ref>` | a reference without its version | write `dataset-name@v1` |
| `dataset failed validation (N problem(s))` (exit code 2) | the files do not fit the layout | fix the files the lines above name, and run `kaosctl dataset validate <dir>` |
| `unknown layout 'x'. Known: raw, yolo.` | a layout name that does not exist | `kaosctl layout list` |
| `kaos_lib.mlflow needs the MLflow client, which kaos-lib installs` | kaos-lib was installed with `--no-deps`, or the client was removed | install kaos-lib again without `--no-deps`, and remove any line of your own that installs or pins `mlflow` or `mlflow-skinny` |
| `cannot determine the MLflow tracking URI ...` | a run on your machine does not know your project's MLflow | run it inside your app folder, after `git pull` (the platform keeps the address in `.kubecore/dataset-config.yaml`) |

What is a warning and what stops a run is in [Warning or stop](reference.md#warning-or-stop).

Exit codes of `kaosctl`: `0` ok, `1` a mistake of yours (one `ERROR:` line), `2` an invalid dataset or a lint error.
