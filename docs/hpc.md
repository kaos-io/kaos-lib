# 9. HPC (Slurm)

You have a step that runs on your project's own machines. If your project is connected to an HPC (Slurm) site, the
same step can run there. The code does not change. You choose the place on the run form, one step at a time.

## Pick a Slurm class

The class field of a step, `<step>-class`, lists the Slurm classes next to the platform's own, for every step that may
run on HPC. Pick one for `train` and submit. The other steps stay where they are. If the field has no Slurm class, your
project is not connected to a site, or the allocation of that class is used up: ask your platform contact.

A step does not name a queue or a quality of service in `pipeline.py`. The platform chooses them, unless you pick a lane on the run form ([Lanes](#lanes)).

## The time of a step

The time limit is not in `pipeline.py`. You set it on the run form, for each HPC (Slurm) step, under where the step
runs. Leave it empty to take the longest time your project allows, or write a shorter one (`90`, `90m` or `2h`).

The limit is the whole time of the step on HPC (Slurm), over all its jobs. One job runs at most as long as its lane
allows. A step that saves progress ([page 8](long-jobs.md)) is continued in new jobs until the limit is used, and then
it ends with "it reached the platform's cap of ...". A step that saved nothing ends when its first job ends: the
message says it ran without saving progress, or that it reached the cap when that job used the whole limit. Saving progress does not get a step past a limit that is too short: set a
longer limit.
[Long jobs](long-jobs.md#how-a-step-can-end) says how a step can end.

```python title="pipeline.py" hl_lines="24"
--8<-- "examples/first-pipeline/hpc/pipeline.py"
```

## Lanes

A lane is a queue on the HPC site, with its own longest time and its own number of jobs per user. The run form
offers the lanes your project may use next to each HPC (Slurm) step, and `Auto` is the default. The names are the
site's, so look at the run form for yours. At the site we use, `test` and `dev` are short lanes for trying a step
quickly, and `default` is the long lane.

- A lane holds only so many of your jobs at once: at the site we use, `test` and `dev` take one job each (the run form shows the figure of each lane). A job that
  finds its lane full does not wait for it. It runs under `Auto`.
- The same happens when the site refuses the lane or a reservation of it ended: the step runs under `Auto` and the
  step's log names the lane it got.
- A lane your project may not use is refused with a message that names the rule. So is a time limit longer than the
  lane allows. With a short lane, always set a time limit: an empty one is the longest time and does not fit.

Use a short lane with a short time limit for a test run, and keep the long lane for the real one.

## What differs on HPC (Slurm)

A step that produces a dataset runs on the platform's own machines, so `prepare` stays where it is. Every other step
except the step types `ingest`, `publish` and `control` may run on HPC. `train` reads `clean` from a copy that the platform
puts beside the job before it starts, and `step.input()` returns that copy. What is copied, when, and what the next run reuses: [a dataset a step made, read on HPC (Slurm)](data-reads.md#a-dataset-a-step-made-read-on-hpc-slurm). The job waits in the Slurm queue first, for
minutes or hours. Outputs, result and MLflow use the same calls as anywhere. The step code never names a place.

Several steps of one project on one class may share a node: each gets its own GPU and its share of the CPUs and the
memory. Compute only on the GPU the step is given. [GPUs on HPC (Slurm)](gpus-on-hpc.md) shows how a step
reads what it got.

## When a job ends

A step that keeps a checkpoint ([page 8](long-jobs.md)) continues in a new job, from the last saved state. A step that
does not keep one ends after one job, and the status says so.

A step that waits or is refused has a reason in its status:
[Why an HPC (Slurm) step waits or is refused](when-something-goes-wrong.md#why-an-hpc-slurm-step-waits-or-is-refused) lists them.

What a failed step leaves on the site, and what is removed for you: [Clean up](clean-up.md).

Next: [Try it locally](try-it-locally.md).
