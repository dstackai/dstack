---
title: "Serve Fastest Qwen4-35B-A3B on RTX PRO 6000"
date: 2026-12-24
description: "Optimized with dstack presets, a single RTX PRO 6000 serves Qwen4-35B-A3B up to 2x faster than the fastest FP4 provider on OpenRouter. With about 27 coding agents it matches that provider's speed, and self-hosting costs less than buying the same tokens."
slug: qwen4-35b-a3b-rtx-pro-6000-coding-agents
image: https://dstack.ai/static-assets/static-assets/images/dstack-qwen4-35b-a3b.png
categories:
  - Benchmarks
---

# Serve Fastest Qwen4-35B-A3B on RTX PRO 6000

With `dstack` [presets](../../docs/concepts/presets.md), the preset agent optimized a single RTX PRO 6000 to serve Qwen4-35B-A3B up to 2x faster than the fastest FP4 provider on OpenRouter. With about 27 coding agents, it still matches that provider's speed, and self-hosting costs less than buying the same tokens. By a coding agent we mean one session of a tool like Claude Code: a multi-turn conversation that resends its whole context on every request and pauses between requests.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-qwen4-35b-a3b.png" width="630" />

> The model optimized this way is now available to every project on [dstack Sky](https://sky.dstack.ai), hosted in the EU with zero data retention.

<!-- more -->

Starting from the SGLang cookbook recipe, the preset agent doubled the output speed in five sessions, from 161 to 316 tok/s/user.

The fastest FP4 provider of Qwen4-35B-A3B on [OpenRouter](https://openrouter.ai/qwen/qwen4-35b-a3b?quantization=fp4#providers) averages 159 tok/s/user at 385 ms p50 TTFT. The optimized preset gives 316 tok/s/user to about 5 agents and 166 tok/s/user to about 27, at 116–134 ms p50 TTFT. From about 12 agents, self-hosting costs less than buying the same tokens from that provider.

=== "tok/s/user p50"
    <img src="https://dstack.ai/static-assets/static-assets/images/qwen4-35b-a3b-rtx-pro-6000-coding-agents-fig-1.png" width="750" />

=== "TTFT p50"
    <img src="https://dstack.ai/static-assets/static-assets/images/qwen4-35b-a3b-rtx-pro-6000-coding-agents-fig-2.png" width="750" />

=== "Cost per hour"
    <img src="https://dstack.ai/static-assets/static-assets/images/qwen4-35b-a3b-rtx-pro-6000-coding-agents-fig-3.png" width="750" />

> Output speed follows OpenRouter's definition: output tokens per second from sending the request to the end of the response, TTFT included. Provider figures are averages of OpenRouter's readings on 22–23 December 2026. The cost of buying applies the provider's list prices, including the cache-read price, to our exact token counts. The GPU costs $1.80 per hour, the on-demand price of an RTX PRO 6000 on Nebius.

## Purpose

We want to optimize a single RTX PRO 6000 for Qwen4-35B-A3B coding agents with `dstack` presets and find out three things: how far the preset agent can take it beyond the SGLang cookbook recipe, how many coding agents the GPU serves, and from how many agents self-hosting costs less than buying the same tokens.

The number of agents has to be measured, because tok/s/user depends on how many agents share the GPU.

## Setup

* Model: Qwen4-35B-A3B, NVFP4 checkpoint (`RadixArk/Qwen4-35B-A3B-NVFP4`)
* Inference worker: 1xRTX PRO 6000 (96 GB), 28 vCPU, 160 GB RAM
* Router: CPU node, 8 vCPU, 32 GB RAM
* Inference engine: SGLang (`lmsysorg/sglang:qwen4`)
* Orchestration: `dstack`
* Optimization: `dstack` presets with model: Claude Opus 5.5

The SMG router and the inference worker run on separate nodes in the same private network.

## Methodology

We used `dstack` [presets](../../docs/concepts/presets.md), an agent-based inference optimization toolkit, to find the fastest configuration for serving Qwen4-35B-A3B coding agents on a single RTX PRO 6000.

### Workload

The agents are replayed from SemiAnalysis's AgentX benchmark, built from recorded Claude Code sessions. In the [original dataset](https://huggingface.co/datasets/semianalysisai/cc-traces-weka-062126), prompts grow to about 990k tokens, while requests to Qwen4-35B-A3B on OpenRouter average about 18k. So we cut each session at the first turn that exceeds 64k tokens.

In the [resulting dataset](https://huggingface.co/datasets/sjbbihan/cc-traces-weka-062126-64k), a request carries about 37k input tokens, about 90% of them a prefix the server has already seen, and returns about 0.6k tokens.

Each benchmark run lasts 900 seconds at concurrency 2, 4 or 8, the number of sessions replayed at a time. We capped the pauses between a session's requests at 5 seconds to keep the runs short, so a replayed session is busier than a real coding agent.

To count coding agents, we compare requests in flight. A session with its recorded pauses keeps 0.23 requests in flight on average. Our runs kept 1.24, 2.66 and 6.22, which is the load of about 5, 12 and 27 coding agents.

### Preset configuration

`dstack` presets use a locally installed Claude or Codex CLI as the preset agent. We used Claude Opus 5.5 at medium effort.

Each session starts from a preset configuration. Ours defines the model, the workload, the concurrency (2, 4 and 8), the number of trials, and the constraints: a 1M-token context and a p50 TTFT of at most 2 s, tightened to 200 ms in the last two sessions.

Presets then give the preset agent a harness: it runs every candidate configuration as a benchmarked trial and verifies the winner as a deployable service.

> In the configuration, we also asked the preset agent for a target: 300 tok/s/user at concurrency 4 without TTFT, about 240 tok/s/user with TTFT included.

### Chained sessions

We ran five sessions with 31 trials in total: five in each of the first two and seven in each of the last three.

The sessions are chained, so each inherits the trial records of the earlier ones and the preset agent builds on what was already tried. Between sessions, we also gave it feedback.

The first trial of the first session ran the SGLang cookbook recipe as is. It is the baseline for the results below.

### OpenRouter reference

We read OpenRouter's metrics of all FP4 providers of Qwen4-35B-A3B 64 times, about every 15 minutes, on 22–23 December 2026. As OpenRouter does, we count only responses with more than 50 output tokens in our own tok/s/user.

| tok/s/user | DeepInfra | NextBit | Chutes |
|---|---|---|---|
| Average | 159 | 158 | 90 |
| Median | 153 | 146 | 90 |
| Lowest reading | 111 | 100 | 56 |
| Highest reading | 226 | 242 | 127 |

The fastest provider is the one with the highest average: DeepInfra, at 159 tok/s/user and 385 ms p50 TTFT. The highest single reading of any provider is NextBit's 242 tok/s/user. The readings are on [GitHub](https://github.com/dstackai/benchmarks/tree/main/presets/qwen4-35B-A3B-FP4).

## Results

### Preset agent doubled the speed in five sessions

Starting from the SGLang cookbook recipe, the preset agent raised p50 tok/s/user from 161 to 316 at concurrency 2, from 127 to 247 at concurrency 4, and from 92 to 166 at concurrency 8.

It got most of the gain from the decode phase, where the model writes the answer, and by patching SGLang's source code. The optimized preset applies 15 of its patches.

=== "Concurrency 2"
    <img src="https://dstack.ai/static-assets/static-assets/images/qwen4-35b-a3b-rtx-pro-6000-coding-agents-fig-4.png" width="750" />

=== "Concurrency 4"
    <img src="https://dstack.ai/static-assets/static-assets/images/qwen4-35b-a3b-rtx-pro-6000-coding-agents-fig-5.png" width="750" />

=== "Concurrency 8"
    <img src="https://dstack.ai/static-assets/static-assets/images/qwen4-35b-a3b-rtx-pro-6000-coding-agents-fig-6.png" width="750" />

1. In session 1, the preset agent patched the engine to convert the checkpoint's 16-bit layers to FP8, so each decode step moves less data.
2. In session 2, it patched speculative decoding to let the draft pick from the 32k most common tokens, and switched to a faster MoE kernel.
3. In session 3, it patched the engine to merge many small GPU kernels into fewer, larger ones, which shortened the decode step. It also held new prompts back to keep decoding uninterrupted, which raised p50 TTFT from 129 to 513 ms at concurrency 4.
4. In session 4, the first under the 200 ms TTFT budget, it removed that delay with an engine setting.
5. In session 5, it pointed the draft at a token list rebuilt from real answers, so fewer draft tokens are rejected.

### Up to 2x the fastest provider

The optimized preset gives about 5 coding agents 316 tok/s/user, 2x the fastest provider's average and 1.3x the highest reading of any provider.

About 12 agents get 247 tok/s/user, and about 27 still get 166 tok/s/user, 4% above that average.

Adding agents barely moves TTFT. p50 stays at 116–134 ms against the provider's 385 ms, and p99 is about 2 s, between the provider's best reading (1.06 s) and its average (3.04 s).

No request failed at any concurrency. 27 agents is the highest load we tested, not the limit of the GPU. The full AgentX reports are on [GitHub](https://github.com/dstackai/benchmarks/tree/main/presets/qwen4-35B-A3B-FP4/agentx-reports).

### Self-hosting costs less from 12 agents

An RTX PRO 6000 costs $1.80 per hour. With about 5 agents, buying the same tokens from the fastest provider costs $1.24 per hour, less than the GPU. With about 12 agents it costs $2.15 and with about 27 agents $3.20, so self-hosting costs 16% and 44% less.

## Conclusion

### Optimizing beyond the cookbook recipe

The SGLang cookbook recipe is a starting point, not the end. With `dstack` presets, the preset agent doubled the recipe's speed in five chained sessions, mostly with patches to SGLang's source code rather than engine settings.

### One GPU beats the fastest provider

On a single RTX PRO 6000, the optimized preset serves Qwen4-35B-A3B coding agents at up to 2x the tok/s/user of the fastest FP4 provider on OpenRouter, and at about a third of its p50 TTFT.

### Agents per GPU depend on the target speed

How many coding agents a GPU serves depends on the speed each should get: about 5 at 2x the provider's speed, or about 27 at the provider's speed. It has to be measured, because tok/s/user says little without the number of agents sharing the GPU.

### Self-hosting is economically viable

With a few agents, self-hosting buys speed, while buying the tokens costs less. From about 12 agents, self-hosting costs less than buying the same tokens, and each agent still gets at least the provider's speed.

## Limitations

1. Provider figures are OpenRouter's measurements of its users' requests, not of our workload, and cover about 16 hours on 22–23 December 2026.
2. The recorded sessions are replayed with pauses capped at 5 s and generated prompt text, so production traffic will differ in cache reuse, timing and concurrency. For production, give presets your own traffic as the workload.
3. The number of coding agents is derived from requests in flight, not measured by replaying that many sessions with their recorded pauses.
4. The results come from one benchmark run per concurrency and can vary slightly between runs.
5. The cost comparison sets the GPU's hourly price against the list price of the same tokens. It assumes the GPU serves that many agents every rented hour, and leaves out the router node, storage and operations.

## Deploy via dstack

Both presets are public: [dedicated router](https://sky.dstack.ai/presets/dstackai/qwen4-35b-a3b-nvfp4-pro6000), which the results in this post are for, and [colocated](https://sky.dstack.ai/presets/dstackai/qwen4-35b-a3b-nvfp4-rtx-pro6000-colocate), which runs the router and the worker on the same instance.

A preset is portable. With `dstack`, you can deploy it to any cloud or your own data center, whether on VMs, bare metal or Kubernetes. All it needs is a fleet with an RTX PRO 6000.

The dedicated-router preset also needs a CPU instance for the router, so its fleet needs cluster placement. For example, on [Nebius](../../docs/concepts/backends.md#nebius):

<div editor-title="fleet.dstack.yml">

```yaml
type: fleet
name: nebius-rtxpro6000

# Provision instances only on Nebius
backends: [nebius]
# A region with both RTX PRO 6000 and CPU instances
regions: [uk-south2]
# The worker and the router share a private network
placement: cluster

# Provision instances when the service is submitted
nodes: 0..2

resources:
  gpu: 0..1
```

</div>

Pass the fleet configuration to `dstack apply`:

<div class="termy">

```shell
$ dstack apply -f fleet.dstack.yml
```

</div>

The colocated preset needs no cluster placement. Its p99 TTFT is higher: 3.4–4.9 s against about 2 s.

In your own data center, create an [SSH fleet](../../docs/concepts/fleets.md) from your bare-metal servers or VMs instead, or use your cluster through the [Kubernetes](../../docs/concepts/backends.md#kubernetes) backend.

Once the fleet is created, pull a preset, export it as a service configuration, and apply it:

=== "Dedicated router"

    <div class="termy">

    ```shell
    $ dstack preset pull dstackai/qwen4-35b-a3b-nvfp4-pro6000
    $ dstack preset export dstackai/qwen4-35b-a3b-nvfp4-pro6000 -f qwen4-35b-a3b.dstack.yml
    $ dstack apply -f qwen4-35b-a3b.dstack.yml
    ```

    </div>

=== "Colocated"

    <div class="termy">

    ```shell
    $ dstack preset pull dstackai/qwen4-35b-a3b-nvfp4-rtx-pro6000-colocate
    $ dstack preset export dstackai/qwen4-35b-a3b-nvfp4-rtx-pro6000-colocate -f qwen4-35b-a3b-colocate.dstack.yml
    $ dstack apply -f qwen4-35b-a3b-colocate.dstack.yml
    ```

    </div>

## Managed inference

Qwen4-35B-A3B is the first model available to every project on [dstack Sky](https://sky.dstack.ai). It is served with the colocated preset on an RTX PRO 6000, only in the EU and with zero data retention.

The model and its prices are on the [Models](https://sky.dstack.ai/models) page:

<img src="https://dstack.ai/static-assets/static-assets/images/qwen4-35b-a3b-rtx-pro-6000-coding-agents-sky.png" width="750" />

> If you'd like to use the model without deploying it, every dstack Sky project gets it at an OpenAI-compatible [model endpoint](../../docs/concepts/exports.md#imported-models), billed per token.
