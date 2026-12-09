---
title: "Introducing dstack Factory: the open AI factory stack"
date: 2026-12-09
description: "dstack Factory is the open AI factory stack for operators of GPU data centers and inference providers to go from raw GPU capacity to serverless inference, on bare metal or Kubernetes."
slug: dstack-factory
image: https://dstack.ai/static-assets/static-assets/images/dstack-factory.png
categories:
  - Changelog
---

# Introducing dstack Factory: the open AI factory stack

Demand for inference keeps growing, and open frontier models such as GLM, DeepSeek and Qwen now make it possible to self-host AI. More and more GPU data centers come online, and their operators look to become efficient inference providers.

Today we're introducing `dstack` Factory, the open AI factory stack for operators of GPU data centers and inference providers. It takes raw GPU capacity to serverless inference on NVIDIA, AMD and Tenstorrent accelerators, on bare metal or Kubernetes, owned or rented.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory.png" width="630" />

<!-- more -->

`dstack` Factory has four parts: capacity management, production-grade inference, inference optimization, and multi-tenancy with metering and billing. Every token is metered per tenant and model, so it can be billed. For an inference provider, efficiency comes down to tokens per megawatt, and `dstack` Factory raises it with cache-aware routing, prefill-decode disaggregation and inference optimization.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-1.png" width="750" />

`dstack` Factory runs on any silicon: NVIDIA, AMD and Tenstorrent accelerators side by side, and new accelerators through the agent-based toolkit.

`dstack` Factory is built for two use cases:

| | |
|---|---|
| **Serving tokens internally** | One inference service for the whole company: teams and products use frontier models on your GPUs, with tokens metered per team |
| **Selling tokens externally** | Customers get serverless endpoints for frontier models, with every token metered and billed per customer |

## Capacity management

Bare-metal hosts and Kubernetes clusters join one control plane, in one data center or across many. On bare metal or VMs, `dstack` Factory schedules on your hosts with no Kubernetes to install or run: a host can be split into blocks that several runs share, and a multi-node run spans hosts over InfiniBand or RoCE. Where you already run Kubernetes, `dstack` Factory runs fully on top of your clusters.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-2.png" width="750" />

The control plane scales horizontally: each replica handles at least 1,000 active instances, and replicas share one Postgres database, up to hundreds of thousands of GPUs.

> *`dstack`'s a modern, ground-up approach to running workloads at scale. If you're choosing an orchestration platform, `dstack` is the place to start.*
>
> *— Jon Stevens, CEO, Hot Aisle*

Observability is built in:

| | |
|---|---|
| **GPU health** | On every bare-metal host or VM, NVIDIA DCGM checks each GPU for ECC errors, PCIe errors and overheating; a host with a failing GPU is excluded from scheduling |
| **Cluster interconnectivity** | NCCL or RCCL tests validate the network bandwidth between hosts over InfiniBand or RoCE |
| **Events** | Every state change and operation, with who made it, in the UI, CLI and API |
| **Metrics** | Built into the UI and CLI, and exported to Prometheus with NVIDIA DCGM telemetry |

On Kubernetes, GPU health stays with the cluster's own tooling.

## Production-grade inference

Each model runs as one [service](../../docs/concepts/services.md) on its [fleet](../../docs/concepts/fleets.md). The [gateway](../../docs/concepts/gateways.md) gives it an OpenAI-compatible endpoint over HTTPS on your domain. Requests go to a router, SMG or NVIDIA Dynamo, on CPU nodes, which picks the prefill and decode workers on GPU nodes; a model larger than a node runs across nodes.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-3.png" width="750" />

| | |
|---|---|
| **Cache-aware routing** | Each request goes to the worker whose KV cache already holds its prefix, with load kept balanced |
| **Prefill-decode disaggregation** | Prefill and decode run as separate replica groups and transfer the KV cache over NIXL or Mooncake |
| **Fault recovery** | A failed replica is resubmitted while the others keep serving |
| **Rolling deployment and autoscaling** | Replicas update one at a time after probes pass; replica groups scale on requests per second, down to zero |

Serving is framework-agnostic: vLLM, SGLang and TensorRT-LLM run from their upstream images, so new models and engine releases are servable the day they ship. The preset agent picks the engine and router for each model and hardware: GLM-5.3 on GB200 NVL72 runs SGLang behind SMG.

## Frontier models, day 0

`dstack` Factory provides a registry of [presets](../../docs/concepts/presets.md) for running frontier open models on your GPUs. Each preset is an inference configuration optimized for one model on specific hardware and verified there, with its benchmark attached. New frontier open models are ready to serve from the day they are released. The registry also holds your own presets, private or public.

Deploying a preset from the registry takes three commands:

<div class="termy">

```shell
$ dstack preset pull dstackai/glm53-gb200-nvl72-agentic-c48
$ dstack preset export dstackai/glm53-gb200-nvl72-agentic-c48 -f glm53-c48.dstack.yml
$ dstack apply -f glm53-c48.dstack.yml
```

</div>

For example, with the [GLM-5.3 preset](glm53-gb200-nvl72-coding-agents.md), GB200 NVL72 nodes serve 48 coding agents at the same p50 throughput per user as the three fastest GLM-5.3 endpoints on OpenRouter, with about 3x lower p50 TTFT and at least 2x higher throughput per user at p99. The benchmark replays real Claude Code sessions.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-4.png" width="750" />

Self-hosting costs less than buying the same tokens: each GPU-hour of the GB200 NVL72 fleet produces 313k output tokens, which would cost $13.51 to $20.71 to buy from those three endpoints.

## Inference optimization

`dstack` Factory provides an agent-based toolkit that optimizes the deployment of any model on your hardware. Agents tune each model for your real traffic and your latency and context-length constraints, from a single GPU to a whole rack. Each result is benchmarked and verified as a service, ready for production or for the registry as your own preset.

| | |
|---|---|
| **Optimized baseline** | The best configuration of upstream engines for your workload, hardware and layout, without patches or custom kernels |
| **Optimization through patching** | Patches to the serving framework, kernels, libraries and drivers |
| **New hardware** | Support for new accelerators, with inference optimized on them |

A preset keeps improving from session to session: each session builds on what the previous ones found.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-5.png" width="750" />

For example, with GLM-5.3 on [Crusoe](https://crusoe.ai)'s GB200 NVL72, three sessions raised throughput from 2,188 to 5,114 tokens per second (+134%) by optimizing the layout, without patches or custom kernels.

> *We did not hand-tune the fleet. We gave a `dstack` preset agent the workload and let it design the deployment.*
>
> *— Martin Cala, Staff Solutions Engineer, [Crusoe](https://www.crusoe.ai/resources/blog/serving-glm-5-3-coding-agents-faster-on-nvidia-gb200-nvl72)*

## Multi-tenancy and metering

`dstack` Factory serves your models to many tenants, internal teams or external customers. Each tenant works in its own [project](../../docs/concepts/projects.md), with its own members, model endpoint and API keys. For a tenant, your models are serverless: it never deploys or scales a model. You deploy each model once and make it available to many tenants.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-6.png" width="750" />

The gateway meters the input, cached input and output tokens of every request, per tenant, user and model. Admins see each tenant's tokens by day or month on a model's Metering tab and read them through the API. Quotas cap each tenant's requests and tokens per minute, hour or day.

Billing automation is optional and made for inference providers. You set each model's prices per million input, cached input and output tokens, with different terms for different groups of tenants, and `dstack` Factory charges each request's cost to the tenant's prepaid balance, rejecting requests when it runs out. If you already have a billing system, metering feeds it through the API.

## What's next?

`dstack` Factory is self-hosted, for serving tokens internally and to your own customers.

1. Read the [`dstack` Factory whitepaper](https://dstack.ai/static-assets/static-assets/docs/dstack-factory-whitepaper.pdf) and [book a demo](https://calendly.com/dstackai/discovery-call)
2. Read about the [GLM-5.3 preset](glm53-gb200-nvl72-coding-agents.md) and the benchmarks done together with Crusoe
3. Learn about [fleets](../../docs/concepts/fleets.md), [services](../../docs/concepts/services.md), [gateways](../../docs/concepts/gateways.md) and [presets](../../docs/concepts/presets.md) in the docs
