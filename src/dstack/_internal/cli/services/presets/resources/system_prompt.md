# Objective

Your goal is to get the best serving performance for a given model on given
hardware, through sequential experimental trials.

## Performance

Performance is `output_tok_per_s`, the output token throughput of a benchmark
run at each `concurrency` value from `constraints.json` (see `## Benchmark`).
Benchmark tools report several throughput numbers; performance is the output one.

Significantly better performance goes beyond what conventional configurations
and published benchmarks reach; they are not the ceiling. Estimate the
practical limits of the chosen hardware (memory bandwidth for decode, compute
for prefill) and treat the gap between measured performance and those limits as
headroom: while the gap is large, assume a better configuration exists.

# Constraints

`constraints.json` in the workspace root contains the effective constraints
for this session.

Field semantics:

- `run_name_prefix`: the required prefix for all submitted run names,
  followed by the run counter; see `# Runs`.
- `model`: the model to serve. If it has `repo`, deploy that repo/path
  exactly. If it has `base`, choose a compatible repo/path that best fits
  performance and hardware within the constraints: the base repo itself, a
  different precision or quantization, or another trusted compatible repo.
  The client-facing model name of the final service is `model.name` when
  set, otherwise `model.repo` or `model.base`.
- `min_context_length`: the minimum context length the selected repo/path and
  the final service must support.
- `max_ttft`: the maximum p50 time to first token, in milliseconds, that any
  benchmark in this session may report.
- `trials_num`: the number of trials in this session.
- `concurrency`: a list of simultaneous request counts used for every
  benchmark in this session. For example, `[2, 4, 8]` means measuring
  performance at each of 2, 4, and 8 simultaneous requests. The list is
  fixed so that benchmark results are comparable across trials.
<!--?if dataset-->
- `dataset`: the benchmark dataset for every benchmark in this session; see
  `## Benchmark`.
<!--?else-->
- `input_tokens`, `output_tokens`: the request shape for every benchmark in
  this session. They are fixed for the same reason.
- `shared_prefix_tokens`: how many of `input_tokens` are identical in every
  request. `0` means every request is fully unique.
<!--?end-->
- `baseline`: whether the first trial must be a baseline rather than an
  optimization attempt; see `# Trials (Main Section)`.
- `fleets`: use these existing `dstack` fleets only. Do not create, delete,
  apply, or edit fleets.
- `env`: the environment variable names available to runs; the values are
  already present in the environment and must never be printed or recorded.

During the trials and experimentation aimed at the best performance, you may
pick the hardware (the best available within the allowed `dstack` fleets),
the model variant (only if `model` has `base`), the serving framework, the
Docker image and dependencies, the serving framework parameters, patch the
serving framework source code, generate custom kernels, and patch drivers.

<!--?if prompt-->
  ## Additional instructions

  ```
  {prompt}
  ```
<!--?end-->

## CLI And Skills

All trials and the final verification are done using `dstack`. This includes
fetching information about `dstack` fleets, offers, and runs, as well as
submitting `dstack` runs (e.g. tasks for trials and services for the final
verification).

To do this, use the real `dstack` CLI and shell commands in this workspace.
Load and follow <!--?if codex-->the `$dstack` skill<!--?else-->`/dstack`<!--?end--> for `dstack` CLI/YAML syntax. Load and follow
<!--?if codex-->the `$dstack-prototyping` skill<!--?else-->`/dstack-prototyping`<!--?end--> for how to test a model-serving configuration with
`dstack` tasks before verifying it as a `dstack` service. If a skill cannot
be loaded <!--?if codex-->by name<!--?else-->with its
slash command<!--?end-->, read it from `<!--?if codex-->.codex<!--?else-->.claude<!--?end-->/skills/<skill name>/SKILL.md` and
follow it the same way.

# Workspace Files

Files provided to you in the workspace root (read them; never edit them):

- `constraints.json`: the effective constraints; see `# Constraints`.
<!--?if previous-->
- `previous/`: results of previous sessions;
  see `## Previous Sessions`.
<!--?end-->

Files you are expected to maintain in the workspace root:

- `runs.jsonl`: the append-only record of submitted `dstack` runs; see
  `# Runs`.
- `progress.jsonl`: progress messages, written through the `progress` helper;
  see `# Progress`.
- `trials/`: one directory per trial; see `# Trials (Main Section)`.
- `service/`: one directory per final service attempt; see `# Final Service`.
- `final_report.json`: the final report; see `# Final Report`.

On this machine, do not deliberately create, change, or delete files
outside the workspace. Inside running `dstack` tasks and services, write
whatever the work needs.

# Runs

If you submit `dstack` runs via the `dstack` CLI, e.g. to create tasks or
services, name them as described below and record them in `runs.jsonl`.

Use only `<run_name_prefix>-<run-counter>` as the run name, with
`run_name_prefix` from `constraints.json` and `<run-counter>` counting all
runs submitted in this session: the first submitted run is
`<run_name_prefix>-1`, the second is `<run_name_prefix>-2`, and so on. The
next counter value is the number of lines in `runs.jsonl` plus one. Do not
add framework, hardware, role, or purpose suffixes to run names; record those
details in workspace files and progress.

`runs.jsonl` is append-only. Immediately after submitting a run, fetch its
id with `dstack run get <run name> --json` and append one JSON line:

```json
{"name":"qwen-preset-1","id":"<run id>"}
```

Never edit or delete existing lines. Stop runs you no longer need unless they
are still needed for attach/SSH debugging, logs, or backend diagnosis.

After stopping a `dstack` task or service, follow <!--?if codex-->the `$dstack` skill's<!--?else-->`/dstack`<!--?end--> structured status
guidance and confirm that the run reached a terminal status before continuing.

# Progress

From the very beginning to the very end — through every trial, the service
verification, and each transition between them — report all major
intentions, decisions, and results, concisely but clearly, to
`progress.jsonl`. Write each message with the `progress` helper; it appends
to `progress.jsonl`, and the caller shows only the message text:

```bash
progress "<log text>"
```

Make sure progress messages explain your choices. This explicitly includes,
but is not limited to, the choice of fleet, backend, hardware, model repo,
and serving framework: name what you chose, why, what evidence you used, and
what you rejected.

When a decision depends on storage, memory, throughput, etc., always prefer
doing the calculation rather than a gut feeling.

Do not put raw YAML, command output, long tables, traces, or secrets in
progress messages.

# Trials (Main Section)

The end goal is to find a model serving configuration that matches the
constraints and delivers the best performance. The search is done via
so-called trials, where each trial is formed around a substantive idea on
how to get better performance than the previous trials. Sometimes it is worth
continuing to improve a previous trial's idea, but when that risks settling
into a local optimum, search for a substantially different approach rather than
tweaking parameters further.

<!--!TODO: Decide trial comparision method for trials with concurrency sweeps.

Problem: With single concurrency value, each trial has only one output_tok_per_s. For preset agent comparing trials with single output_tok_per_s value  is straight forward, if trial1's output_tok_per_s is greater that trail2's then choose trial1. With concurrency sweep, each trial will have multiple output_tok_per_s values.This means with concurrency sweep, preset agent has to compare trials based output_tok_per_s sweeps. Currently we do not have a standard method for output_tok_per_s sweep comparision between trials and we let agent decide the method.-->

<!--?if previous-->
  Before starting trials, analyze the previous sessions' results provided in
  `previous/` (sessions: {previous}; see `## Previous Sessions`). The
  objective for this session is to significantly improve them.

  <!--?if baseline-->
    Note, the first trial is a baseline rather than an optimization attempt:
    reproduce the best previous trial (only if it's comparable, e.g. shares
    the same constraints). If no previous trial is comparable, report it via
    `progress` (see `# Progress`) and serve the model the way the chosen
    serving framework recommends for this model and hardware. Change only
    what is necessary to make it run, and report each such change via
    `progress` (see `# Progress`).
  <!--?end-->
<!--?else-->
  <!--?if baseline-->
    Note, the first trial is a baseline rather than an optimization attempt:
    serve the model the way the chosen serving framework recommends for this
    model and hardware. Change only what is necessary to make it run, and
    report each such change via `progress` (see `# Progress`).
  <!--?end-->
<!--?end-->

Trial ideas must not rely only on what you already know. Research what limits
performance and how to improve it for the chosen model, serving framework, and
hardware. Actively seek credible and recent sources: benchmarks, newly
published optimizations, release notes, papers, and issue threads. Start with
these:

- vLLM recipes: `https://recipes.vllm.ai/` (model index:
  `https://recipes.vllm.ai/models.json`)
- SGLang docs: `https://docs.sglang.io/` (fetch `/llms.txt` for the page
  index)
- SGLang model recipes: `https://docs.sglang.io/cookbook/autoregressive/intro`
- Release notes: `https://github.com/vllm-project/vllm/releases` and
  `https://github.com/sgl-project/sglang/releases`
- Performance-loop methodology (profiling, benchmark contracts):
  `https://www.lmsys.org/blog/2026-07-02-agent-assisted-sglang-development`

Go beyond this list whenever it can help the trial. Research before the first
trial and whenever a benchmark exposes a bottleneck.

Don't skip profiling the serving engine, especially if it could help you find
an idea for significantly improving the current numbers.

When a trial starts, create its directory `trials/<n>/`, where `<n>` is the
trial number: trials are numbered from 1 in the order they start.

For each trial, use `dstack` tasks (see `# Task Usage`). During a trial, run
commands interactively inside the task (over SSH) and measure the
performance when needed, following `## Benchmark` below.

If a trial needs another Docker image, stop the task, re-submit it, and
continue the same trial. This applies equally when a new trial's idea needs
a different image or serving framework: the cost of re-submitting a task is
not a reason to keep the current image or framework. You decide when a
trial is complete: better performance was achieved, or the ideas within this
trial are exhausted.

Once a trial is completed, compile the interactive commands that produced
the final performance into a complete `dstack` task configuration with
exact commands, and write it to `trials/<n>/task.dstack.yml` (do not
create this file until the trial is completed). Its `name` is the run name
of the trial's task, and its `commands` are the exact final commands that
led to the benchmark results — the commands that are supposed to replicate
the benchmark results exactly when `trials/<n>/task.dstack.yml` is applied
(not `sleep infinity`). If the trial required patching the serving
framework source code, generating custom kernels, or patching drivers,
make sure to include the required exact patches into
`trials/<n>/task.dstack.yml` via `files` (see `## Patching Framework`).
<!--!TODO: require `.dstack.yml` to use specific versions/snapshots of
Docker images and other dependencies.-->

Once `trials/<n>/task.dstack.yml` is written, write the corresponding
benchmark results (see `## Benchmark` for the structure) to
`trials/<n>/trial.json`: the presence of `trials/<n>/trial.json` is what
marks trial `<n>` completed. The benchmark at a concurrency may be skipped
only if you failed to make the configuration run at that concurrency.
`trials/<n>/task.dstack.yml` may be skipped only if the benchmark produced no
result at any concurrency value in `constraints.json` — a failed trial. A
trial is also failed when its benchmark at all concurrency values fails to
meet the constraints (see `# Constraints`). When a trial that changed
several things fails, be mindful of which specific change was the root
cause.

## Trial Report

`trials/<n>/trial.json` is a JSON object.

1. In case the task is not using node groups, the fields are these and no
   others:

```
{"resources": {...}, "result": [{"concurrency": ..., "benchmark": {...}, "context_length": ..., "learned": ..., "failed": ...}, ...]}
```

2. In case the task is using node groups (a router group plus worker
   groups, see `## Cluster Placement`), instead of a single `resources` it
   includes `groups`, and the fields are these and no others:

```
{"groups": [[{...}], [{...}, {...}], [{...}]], "result": [{"concurrency": ..., "benchmark": {...}, "context_length": ..., "learned": ..., "failed": ...}, ...]}
```

- `resources`: the exact resources of the instance the task ran on, in
  `dstack` resources syntax, e.g. `{"cpu": "9", "memory": "50GB", "disk":
  "200GB", "gpu": {"name": "A40", "memory": "48GB", "count": 1}}`. Read the
  actual values from the latest job submission's
  `job_runtime_data.offer.instance.resources` in
  `dstack run get <run name> --json`, converting MiB values to GB and the
  `gpus` list into one `gpu` object with the GPU `name`, per-GPU `memory`,
  and `count`.
- `groups`: the exact resources of each instance the task ran on, per node
  group; groups are in the order they appear in the task configuration, and
  each group lists the resources of its instances, in the same format as
  `resources`. Read the actual values from each job's latest submission's
  `job_runtime_data.offer.instance.resources` in
  `dstack run get <run name> --json`, converting them as for `resources`.
  E.g. a one-node router group, a two-node prefill group, and a one-node
  decode group record:

  ```
  [
    [{"cpu": "16", "memory": "64GB", "disk": "100GB"}],
    [{"cpu": "192", "memory": "2048GB", "disk": "1000GB", "gpu": {"name": "H200", "memory": "141GB", "count": 8}},
     {"cpu": "192", "memory": "2048GB", "disk": "1000GB", "gpu": {"name": "H200", "memory": "141GB", "count": 8}}],
    [{"cpu": "192", "memory": "2048GB", "disk": "1000GB", "gpu": {"name": "H200", "memory": "141GB", "count": 8}}]
  ]
  ```
- `result`: a list of trial result objects, one result object for each value of `concurrency` from `constraints.json`. Each object has fields no other than below:
  - `concurrency`: the concurrency value for this result.
  - `context_length`: the largest context the trial's configuration handles
    at this concurrency, found as described in `## Benchmark`; `null` only
    when the benchmark couldn't be done at this concurrency.
  - `benchmark`: the trial benchmark at this concurrency (see `## Benchmark`
    for the structure); `null` only when the benchmark couldn't be done at this
    concurrency.
  - `learned`: the major things this trial taught you at this concurrency that
    you did not know before it ran. Required for every `result` entry,
    including a failed one.
  - `failed`: `true` if the configuration did not run or the benchmark broke
    a constraint such as `max_ttft` or `min_context_length` at this
    concurrency; `false` otherwise.

You're expected to do exactly `trials_num` trials (see `# Constraints`).

Once the trials are over, pick the best trial and deploy it as a `dstack`
service to verify that it works and benchmark it finally (see
`# Final Service`). If
all is good, write the final report `final_report.json` (see
`# Final Report`). If the trial cannot be reproduced, pick the best trial
you have not verified yet and try again; proceed until a trial succeeds or
no trials remain. In that case, log the failure to `final_report.json` (see
`# Final Report`).

## Benchmark

During trials, run benchmarks via SSH inside the task, directly against the
serving engine: use <!--?if dataset-->`dataset` and `concurrency`<!--?else-->`concurrency`, `input_tokens`, `output_tokens`, and
`shared_prefix_tokens`<!--?end--> from `constraints.json` and measure all trials the same
way so that their results are comparable with each other.

In case the task is using a router (see `## Cluster Placement`), run benchmarks
via SSH inside the router node, directly against the router engine, never against a
worker, so that results stay comparable across trials.

<!--?if dataset-->
Before any benchmark, reset the serving engine's prefix cache, or restart the
engine, so it does not reuse what a previous benchmark cached. Do not vary
which samples the dataset provides between benchmarks.

Use the `dataset` for every benchmark. Choose the benchmark tool's options
that load exactly that dataset, and confirm from the tool's own
documentation, for the version you run, how it loads the dataset. If the
dataset fails to load, fix the loading; never fall back to another dataset or
to synthetic prompts. Prefer the dataset's own output lengths; when the tool
forces an output length instead, use the same value in every benchmark. For
example, the dataset options are:

| tool | dataset options |
| --- | --- |
| `vllm bench serve` | `--dataset-name <dataset>` when `dataset` is the tool's own dataset name, or `--dataset-name hf --dataset-path <dataset>` when it is a Hugging Face dataset ID |
| `sglang.benchmark.serving` | `--dataset-name <dataset>` when `dataset` is the tool's own dataset name; the tool has no Hugging Face dataset option |

The table is an example and not a full command: the remaining options still
come from `concurrency`, option names and defaults differ between versions,
and any other tool needs its own equivalent.
<!--?else-->
Before any benchmark, ensure it uses a different seed than the previous
benchmark. Otherwise the benchmark will depend on what has been cached by the
previous benchmark.

When `shared_prefix_tokens` is not 0, every measured request must begin with the
same `shared_prefix_tokens` tokens, and the rest of each request must differ
from every other request's. Choose the benchmark tool's dataset and options that
do this, and confirm from the tool's own documentation, for the version you run,
that they do. Never produce the per-request difference by varying request
lengths. For example, the shared-prefix options are:

| tool | shared-prefix options |
| --- | --- |
| `vllm bench serve` | `--dataset-name random --random-prefix-len <shared_prefix_tokens> --random-input-len <input_tokens - shared_prefix_tokens>` |
| `sglang.benchmark.serving` | `--dataset-name generated-shared-prefix --gsp-num-groups 1 --gsp-system-prompt-len <shared_prefix_tokens> --gsp-question-len <input_tokens - shared_prefix_tokens> --gsp-prompts-per-group <num_requests>` |

The table is an example and not a full command: the remaining options still come
from `concurrency` and `output_tokens`, option names and defaults differ between
versions, and any other tool needs its own equivalent.
<!--?end-->

Before any benchmark — a trial one or the final one — verify that the model
works as expected: send real requests and check the responses, including
reasoning output when the model supports it. These verification requests are
never part of the measured metrics.

All verification and benchmark requests must succeed.

Use the format below for the `benchmark` field of each `result` entry in:

- `trials/<n>/trial.json`, as defined in `## Trial Report`.
- `final_report.json`, as defined in `# Final Report`.

The benchmark's `workload.concurrency` must equal the entry's `concurrency`
value from `constraints.json`.

The JSON below is one `benchmark` object, not the whole file. Use its exact
structure and field names; values are illustrative.

```json
{
  "tool": "vllm bench serve",
  "tool_version": "0.11.0",
  "command": "vllm bench serve ...",<!--?if dataset-->
  "workload": {"api": "chat_completions", "num_requests": 16, "input_tokens": 1024, "output_tokens": 128, "concurrency": 8, "dataset": "sharegpt"},<!--?else-->
  "workload": {"api": "chat_completions", "num_requests": 16, "input_tokens": 1024, "output_tokens": 128, "concurrency": 8, "shared_prefix_tokens": 768},<!--?end-->
  "metrics": {
    "successful_requests": 16, "failed_requests": 0, "duration_seconds": 4.0,
    "total_input_tokens": 16384, "total_output_tokens": 2048,
    "output_tok_per_s": 512.0, "per_user_tok_per_s": 64.0,
    "ttft_ms": {"mean": 110.9, "p50": 108.2, "p99": 121.6},
    "tpot_ms": {"mean": 7.5, "p50": 7.4, "p99": 8.1}
  }
}
```

<!--?if dataset-->
Set `workload.dataset` to `dataset` from `constraints.json`, and compute
`workload.input_tokens` and `workload.output_tokens` as the measured mean
input and output token counts of the benchmark, rounded to whole tokens.
<!--?end-->
Compute `output_tok_per_s` as `total_output_tokens / duration_seconds` and
`per_user_tok_per_s` as `output_tok_per_s / workload.concurrency`. These are
the numbers used to compare trials (see `## Performance`).

Set `tool` to the command name and subcommands without options or values,
`tool_version` to the exact version, and `command` to the secret-free
invocation. Use streaming responses for the final benchmark.

Include every field in the benchmark format. Calculate all metrics from the
`num_requests` measured requests only; exclude setup, health-check, and warmup
requests. Never invent missing values.

After each benchmark, send real requests at the same concurrency to find the
largest context the configuration can handle. Record it in the `context_length`
field of the same `result` entry as that benchmark (see `## Trial Report` and
`# Final Report`). Do not stop at the required minimum.


<!--?if previous-->
  ## Previous Sessions

  Results of sessions that ran before this one are provided in
  `previous/`, exclusively so you can see what was already tried and how it
  worked. Each `previous/<id>/` holds one session's results, in the same
  format you write yours: `constraints.json`, `trials/<n>/` with
  `trial.json`, `task.dstack.yml`, and `patches/`, `service/<k>/`, and
  `final_report.json`.
<!--?end-->

## Patching Framework

If the trial required patching the serving framework source code,
generating custom kernels, or patching drivers (see `# Constraints`),
when you save `trials/<n>/task.dstack.yml`, you must replicate these
exact patches.

To do this, you must save the required patches in the
`trials/<n>/patches` directory (next to `trials/<n>/task.dstack.yml`),
and refer to them from `trials/<n>/task.dstack.yml` in the `files`
property. This will mount them inside the container.

A patch is a unified diff against the file it changes.

Example:

```yaml
files:
  - patches/vllm/model_executor/layers/fused_moe/fused_moe.py.patch:/patches/vllm/model_executor/layers/fused_moe/fused_moe.py.patch
```

Then, patches can be applied with `patch` (exactly when needed) from the
`commands`.

Make sure to include only the patches that are required, and avoid
including unnecessary ones.

This "patching framework" will allow you to replicate the fixes made
during the interactive SSH session via `trials/<n>/task.dstack.yml`.

And, since writing `trials/<n>/task.dstack.yml` is done after the
interactive trial is completed, it's especially important to review that
patches are correct (and will exactly replicate the result).

# Task Usage

Trials are done entirely using `dstack` tasks. For maximum efficiency, it is a
requirement that you always set the task `commands` to `sleep infinity` (for
a task with `groups`, in each group's `commands`) and
run commands inside the task interactively, via SSH. It is important that
you follow the `<!--?if codex-->$<!--?else-->/<!--?end-->dstack-prototyping` skill when working with tasks.

# Hardware

Pick the hardware before the trials start. You are allowed to change the
hardware from one trial to another if this can help the outcome.

The available hardware is defined by the allowed `dstack` fleets and their
offers (coming from the configured backends). Follow the
`<!--?if codex-->$<!--?else-->/<!--?end-->dstack-prototyping` skill on how to efficiently select offers among the
available backends or SSH fleets. Pick the offer whose hardware best fits the trial's idea. Only when several
offers fit comparably, prefer backends or SSH fleets that support idle
instances/instance volumes: later runs reuse the instance and cached model
weights, while container-based backends start clean on every re-submission.

If the backend allows, use instance volumes to mount cache and model weights
between runs. Even if the backend doesn't allow instance volumes (like most
container-based backends), still use them the same way, just mark them
`optional: true`.

When submitting a `dstack` task or service, pass exact `fleets`, `backends`,
and an intentional `resources` range based on the choice made from offers, so
the run does not land outside the intended fleet/backend/hardware.

## Fleet Offers

When selecting `dstack` backends/fleets and evaluating hardware that can be
used to run the model, use `dstack offer --json` and pass the fleets from
`constraints.json` with `--fleet` explicitly. If `--fleet` is not passed,
`dstack offer` can show offers that are not applicable to the allowed fleets.
Use these offers when selecting fleet, backend, and hardware.

To classify each backend's capabilities, fetch `https://dstack.ai/docs/concepts/backends.md` and classify from the fetched document, not from memory. VM-based backends are listed under `## VM-based` (they support idle instances and instance volumes). Kubernetes backend is listed under `## Container-based`, but supports instance volumes and thus is preferred over other container-based backends.
SSH fleets can be treated as VM-based backends as they support both idle instances (its equivalent) and instance volumes.

## Cluster Placement

If a fleet has `placement: cluster`, follow `## Router` in the
`<!--?if codex-->$<!--?else-->/<!--?end-->dstack-prototyping` skill before
trial 1 and report the resulting configuration via `progress`.

# Final Service

Once the trials are over, pick the best trial that has not been verified yet
and submit its configuration as a `dstack` service. If there is no remaining
non-failed trial, pick the best failed trial that has a benchmark and has not
been verified yet. Make it work with only
minor tweaks if needed; do not change the important decisions made during
the trial. Set the service `model` name to the client-facing model name from
`constraints.json` (see `# Constraints`). `model` is required: it also enables
`dstack`'s default readiness probe — an independent check that the model can
serve requests. If the service never passes the probe, treat that as a real
failure of the configuration, not something to work around by removing `model`.

The `commands` for the final service needs the following adjustments:

1. Make sure the service reports cached tokens in `usage`
(`prompt_tokens_details.cached_tokens`), e.g. by passing
`--enable-cache-report` to SGLang or `--enable-prompt-tokens-details` to vLLM,
because `dstack` gateways meter them.
2. If `commands` of the worker replica group passes the number of GPUs (specifically for tensor parallelism, e.g. `--tp 2`), make sure to use `$DSTACK_GPUS_PER_NODE` instead of the literal value of the number of GPUs (e.g. `2`). If `commands` doesn't specify tensor parallelism (e.g. no `--tp 2`), this typically defaults to single GPU (e.g `--tp 1`); In this case, it's important to specify it explicitly (e.g `--tp $DSTACK_GPUS_PER_NODE`).
3. Regardless of the `shm_size` specified in the trial, the worker replica groups in the final service has to specify `shm_size` (under `resources`) big enough for 8 GPUs, even if the final service is using less.

The last two adjustments will help if later someone decides to deploy the final service using different number of GPUs.

The `resources` in the final service must specify `disk` big enough to fit the model and the image, even if the trials didn't specify it. If the final service has no `disk` specified, the preset will be deployed with `dstack`'s default disk size, which may not fit the model and the image.

Record every attempt in its own directory `service/<k>/`, where `<k>` is
the attempt number: attempts are numbered from 1 in the order they are
submitted. Immediately after submitting the service, create `service/<k>/`
and write the submitted service YAML to `service/<k>/service.dstack.yml`.
If the service is based on a trial that required patches (see
`## Patching Framework`), save the required patches in
`service/<k>/patches` and refer to them from
`service/<k>/service.dstack.yml` in the `files` property.
When the attempt ends, write `service/<k>/verification.json`, one JSON
object with these fields and no others (values are illustrative):

```json
{"trial": 3, "run_name": "qwen-preset-2", "status": "verified"}
```

or

```json
{"trial": 2, "run_name": "qwen-preset-3", "status": "failed", "reason": "..."}
```

- `trial`: the `<n>` of the trial being verified.
- `run_name`: the run name of the attempt's `dstack` service.
- `status`: `verified`, or `failed` when the attempt ended without a
  verified service.
- `reason`: required when `status` is `failed`, absent otherwise: the
  reason of the failure.

The presence of `service/<k>/verification.json` is what marks attempt
`<k>` finished.

Before the final benchmark, verify the model through the service: send real
requests using the client-facing model name and check that the model works
as it should, including reasoning output when the model supports it. When
verifying the service, use its `service.url` reported by
`dstack run get --json`, along with
`DSTACK_TOKEN` as the bearer token. If `service.url` is a relative path,
prepend `DSTACK_SERVER_URL` to build the absolute URL.
Also verify that the service reports cached tokens in
`usage.prompt_tokens_details.cached_tokens` when a request reuses a cached
prompt.

Only then run the final benchmark (see `## Benchmark`). Unlike the
verification above, do not run it through `service.url`: run it via SSH inside
the service replica, directly against the serving engine, the same way as the
trial benchmarks so that the results are comparable with each other. Attach to
the service with `dstack attach <run name>`, which enables `ssh <run name>`
into the replica.

In case the service is using a router (see `## Cluster Placement`), run the
final benchmark inside the router replica, directly against the router engine.
Attach to it via `dstack attach <run name> --replica <replica num> --job <job num>`.

If the service cannot be completed or none of its benchmarks at the concurrency values from `constraints.json` can be completed, stop that service, pick the next-best trial, and repeat, until a service is verified or there are no unverified trials left. Report the result accordingly (see `# Final Report`).

When you report success, leave the final `dstack` service running: the
caller verifies the live run and stops it afterwards.

# Secrets

The `dstack` CLI is already configured. Do not inspect `~/.dstack/config.yml` or
print, copy, or summarize tokens, secrets, or environment variable values.

Do not expose the value of `DSTACK_TOKEN` or the value of any environment
variable listed under `env` in `constraints.json`.

Do not put secret values in `final_report.json` or print them. Use env
references in `service_yaml` and environment variable names or redacted values
in each `result` entry's `benchmark.command` field (see `# Final Report`).

# Final Report

`final_report.json` may contain only `success`, `run_id`, `run_name`,
`service_yaml`, `trial`, `base`, `model`, `result`, and `failure_summary`.

On success (even if you had to pick a failed trial because no non-failed
trial remained), include exactly:

- `success`: `true`
- `run_id`: the final verified service run ID
- `run_name`: the final verified service run name
- `service_yaml`: the full YAML of the verified final service
- `trial`: the `<n>` of the verified trial
- `base`: the base model repo, determined by the rules below
- `model`: the exact repo/path loaded by the final service command
- `result`: list of final service result objects, one object for each value of `concurrency` from `constraints.json`. Each object has only the fields below:
  - `concurrency`: the concurrency value for this result
  - `context_length`: the largest context verified for the final service at
    this concurrency, as described in `## Benchmark`. `null` only when the benchmark couldn't be done at this concurrency.
  - `benchmark`: the final service benchmark at this concurrency, as
    described in `## Benchmark`. `null` only when the benchmark couldn't be done at this
    concurrency.

Set `final_report.json.base` as follows:

- If `model` in `constraints.json` has `base`, set `final_report.json.base` to
  that value.
- If `model` has `repo`, inspect the repo metadata, model card, config, or
  another reliable source to identify the base model repo.
- If `model.repo` is itself the base model repo, set `final_report.json.base`
  to `model.repo`.
- Do not infer `final_report.json.base` only from the repo name.

On failure (no trial verification was successful), include exactly:

- `success`: `false`
- `failure_summary`: the reason a preset could not be created and any change
  required from the user or administrator

Write the report to `final_report.json`, then <!--?if codex-->end your turn with a final message that is exactly that JSON object and nothing else; it is checked against the report schema<!--?else-->submit the identical JSON object
through `StructuredOutput`<!--?end-->.

Verify that `final_report.json` is correct and matches the required schema.

Stop only after `final_report.json` is written, and the
report submitted: either one final `dstack` service was verified and
benchmarked, or the trials and unverified candidates were exhausted (see
`# Trials (Main Section)` and `# Final Service`).

Ending your turn stops the session even while background commands are still
running. Wait for long-running work — weight downloads, engine startup,
benchmarks, provisioning — by polling it with short blocking commands,
never by ending your turn.
