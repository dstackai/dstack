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

Today we're introducing dstack Factory, the open AI factory stack for operators of GPU data centers and inference providers. It takes raw GPU capacity to serverless inference on NVIDIA, AMD and Tenstorrent accelerators, on bare metal or Kubernetes, owned or rented.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory.png" width="630" />

<!-- more -->

dstack Factory has four parts: capacity management, production-grade inference, inference optimization, and multi-tenancy with metering and billing. Every token is metered per tenant and model, so it can be billed. For an inference provider, efficiency comes down to tokens per megawatt, how many tokens each megawatt of power produces; dstack Factory raises it with cache-aware routing, prefill-decode disaggregation and inference optimization for your hardware.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-1.png" width="750" />

dstack Factory runs on any silicon: NVIDIA, AMD and Tenstorrent accelerators side by side, and new accelerators through the agent-based toolkit, which adds support for them and optimizes inference.

dstack Factory is built for two use cases:

| | |
|---|---|
| **Serving tokens internally** | One inference service for the whole company: teams and products use frontier models on your GPUs, with tokens metered per team |
| **Selling tokens externally** | You become an inference provider: customers get serverless endpoints for frontier models, with every token metered and billed per customer |

## Capacity management

Bare-metal hosts and Kubernetes clusters, owned or rented, join one control plane, in one data center or across many. On bare metal or VMs, dstack Factory schedules on your hosts itself, with no Kubernetes to install or run: a host can be split into blocks that several runs share, and a multi-node run spans hosts over InfiniBand or RoCE. Where you already run Kubernetes, dstack Factory runs fully on top of your clusters.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-2.png" width="750" />

The control plane scales horizontally: each replica handles at least 1,000 active instances, and replicas share one Postgres database, up to hundreds of thousands of GPUs.

> *dstack's a modern, ground-up approach to running workloads at scale. If you're choosing an orchestration platform, dstack is the place to start.*
>
> *— Jon Stevens, CEO, Hot Aisle*

Observability is built in:

| | |
|---|---|
| **GPU health** | On every bare-metal host or VM, NVIDIA DCGM checks each GPU for ECC errors, PCIe faults and overheating; a host with a failing GPU gets no new work |
| **Cluster interconnectivity** | NCCL or RCCL tests, run as a task across the hosts of a cluster fleet, check the links over InfiniBand or RoCE |
| **Events** | Every state change and operation, with who made it, in the UI, CLI and API |
| **Metrics** | Built into the UI and CLI, and exported to Prometheus with NVIDIA DCGM telemetry |

On Kubernetes, GPU health stays with the cluster's own tooling.

## Production-grade inference

Each model runs as one [service](../../docs/concepts/services.md) on its [fleet](../../docs/concepts/fleets.md). The [gateway](../../docs/concepts/gateways.md) gives it an OpenAI-compatible endpoint over HTTPS on your domain, so applications reach it with any OpenAI-compatible client by changing one base URL. Requests go to a router, SMG or NVIDIA Dynamo, on CPU nodes, which picks the prefill and decode workers on GPU nodes; a model larger than a node runs across nodes.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-3.png" width="750" />

| | |
|---|---|
| **Cache-aware routing** | Each request goes to the worker whose KV cache already holds its prefix, with load kept balanced |
| **Prefill-decode disaggregation** | Prefill and decode run as separate replica groups and pass the KV cache over NIXL or Mooncake |
| **Fault recovery** | A failed replica is resubmitted while the others keep serving; a node with a failing GPU gets no new work |
| **Rolling updates and autoscaling** | Replicas update one at a time after probes pass; groups scale with requests per second, down to zero |

Serving is framework-agnostic, with open-source engines and routers: vLLM, SGLang and TensorRT-LLM run from their upstream images, so new models and engine releases are servable the day they ship, and SMG and NVIDIA Dynamo run as the model's router. The preset agent picks the engine and router for each model and hardware: GLM-5.3 on GB200 NVL72 runs SGLang behind SMG.

## Frontier models, day 0

dstack Factory provides a registry of [presets](../../docs/concepts/presets.md) for running frontier open models on your GPUs. Each preset is a serving setup tuned for one model on specific hardware and verified there, with its benchmark attached, so you know its speed before you deploy. A preset runs as a service on your fleets, bare metal or Kubernetes, and new frontier open models are ready to serve from the day they are released. The registry also holds your own presets, private or public.

Deploying a preset from the registry takes three commands:

<div class="termy">

```shell
$ dstack preset pull dstackai/glm53-gb200-nvl72-agentic-c48
$ dstack preset export dstackai/glm53-gb200-nvl72-agentic-c48 -f glm53-c48.dstack.yml
$ dstack apply -f glm53-c48.dstack.yml
```

</div>

For example, with the [GLM-5.3 preset](glm53-gb200-nvl72-coding-agents.md), GB200 NVL72 nodes serve 48 coding agents as fast as the three fastest GLM-5.3 endpoints on OpenRouter, with lower latency: the first token arrives about three times sooner, and the slowest replies are at least twice as fast. The benchmark replays real Claude Code sessions, not synthetic traffic.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-4.png" width="750" />

Self-hosting costs less than buying the same tokens: each GPU-hour of the GB200 NVL72 fleet produces 313k output tokens, which would cost $13.51 to $20.71 to buy from those three endpoints.

## Inference optimization

Beyond ready presets, dstack Factory provides an agent-based toolkit that optimizes the deployment of any model on your hardware, so the same GPUs produce more tokens. Agents tune each model for your hardware, your real traffic and your targets for latency and context length, from a single GPU to a whole rack. Each result is benchmarked and verified as a service before it is kept, so it can go straight into production or into the registry as your own preset.

| | |
|---|---|
| **Optimized baseline** | The best setup of existing engines for your workload, hardware and layout, with no code changes |
| **Optimization through patching** | More speed than configuration alone allows, from changes to the serving framework, kernels, libraries and drivers |
| **New hardware** | New accelerators made ready for production, with inference optimized on them |

A preset keeps improving from session to session: each session builds on what the previous ones found and spends its trials on what is left to gain, so performance climbs on the same hardware.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-5.png" width="750" />

For example, with GLM-5.3 on [Crusoe](https://crusoe.ai)'s GB200 NVL72, three sessions took output from 2,188 to 5,114 tokens per second (+134%) by optimizing the layout alone, without patching the engine or writing custom kernels, which the toolkit can also do for further gains.

> *We did not hand-tune the fleet. We gave a dstack preset agent the workload and let it design the deployment.*
>
> *— Martin Cala, Staff Solutions Engineer, [Crusoe](https://www.crusoe.ai/resources/blog/serving-glm-5-3-coding-agents-faster-on-nvidia-gb200-nvl72)*

## Multi-tenancy and metering

dstack Factory serves your models to many tenants, internal teams or external customers. Each tenant works in its own [project](../../docs/concepts/projects.md), with its own members, model endpoint and authentication keys. For a tenant, your models are serverless: it sends requests to its endpoint and never deploys or scales a model itself, while you make a model available to many tenants without deploying it again.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-fig-6.png" width="750" />

The gateway meters the input, cached input and output tokens of every request, per tenant, user and model. Admins see each tenant's tokens by day or month on a model's Metering tab and read them through the API. Quotas cap each tenant's requests and tokens per minute, hour or day.

Billing automation is optional and made for inference providers. You set each model's prices per million input, cached input and output tokens, with different terms for different groups of tenants, and dstack Factory charges each request's cost to the tenant's prepaid balance, stopping requests when it runs out. If you already have a billing system, metering feeds it through the API.

## What's next?

dstack Factory is self-hosted: it runs on your infrastructure, owned or rented, for serving tokens internally and to your own customers.

1. Read the [dstack Factory whitepaper](https://dstack.ai/static-assets/static-assets/docs/dstack-factory-whitepaper.pdf) and see the [dstack Factory](https://dstack.ai/products/factory/) page
2. [Book a demo](https://calendly.com/dstackai/discovery-call) to talk about your infrastructure, models and requirements, or write to [hello@dstack.ai](mailto:hello@dstack.ai)
3. See how the [GLM-5.3 preset](glm53-gb200-nvl72-coding-agents.md) was built and how the [presets](presets.md) toolkit works
4. Learn about [fleets](../../docs/concepts/fleets.md), [services](../../docs/concepts/services.md), [gateways](../../docs/concepts/gateways.md) and [presets](../../docs/concepts/presets.md) in the docs
