---
title: What is dstack Sky?
description: Introduction to dstack Sky and how it works
---

# What is dstack Sky?

`dstack` Sky is the hosted version of [`dstack`](/docs/): on-demand and spot GPUs from a variety of providers via unified billing,
along with your own cloud accounts and clusters, without hosting the server.

> `dstack` Sky is built on [`dstack` Factory](/docs/factory/). You access it via the open-source `dstack` CLI and API.

## How does it work?

`dstack` Sky has all the features of open-source `dstack` and, in addition, provides the following functionality:

* Marketplace &mdash; Access on-demand and spot GPUs from a variety of providers via unified billing, and combine them with your own cloud accounts
* [Exports](/docs/concepts/exports/) &mdash; Make fleets, gateways, and models of one project available to other projects
* [Metering](/docs/concepts/gateways/#meter-tokens) &mdash; Meter tokens and set per-token prices and quotas for exported [models](/docs/concepts/exports/#export-models)
* [Registry](/docs/concepts/presets/#registry) &mdash; Access a registry of ready-to-deploy [presets](/docs/concepts/presets/)

### Billing

In `dstack` Sky, backends are billed in one of two ways, shown in the `Billing` column on the project settings page:

* `Marketplace` &mdash; Backends from the marketplace, paid through your `dstack` Sky balance
* `BYOC` &mdash; [Backends](/docs/concepts/backends/) configured with your own cloud credentials, including Kubernetes, paid to the cloud provider

A project can use `Marketplace` backends, `BYOC` backends, or both.
For your own servers, no backend configuration is required. Use [SSH fleets](/docs/concepts/fleets/#ssh-fleets) instead.

> To learn how to use `dstack`, see the open-source [documentation](/docs/).

!!! info "Where do I start?"
    1. Sign up for [`dstack` Sky](https://sky.dstack.ai)
    2. Check [Quickstart](quickstart.md)
    3. Join [Discord](https://discord.gg/u8SmfwPpMd)
