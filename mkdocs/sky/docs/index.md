---
title: What is dstack Sky?
description: Introduction to dstack Sky and how it works
---

# What is dstack Sky?

`dstack` Sky is the hosted version of [`dstack`](/docs/) with a GPU marketplace. It lets you use GPUs from multiple
clouds with one billing, along with your own cloud accounts and clusters, without hosting the server.

> `dstack` Sky is built on [`dstack` Factory](/docs/factory/) and works with the open-source `dstack` CLI and API.

## How does it work?

`dstack` Sky has all the features of open-source `dstack` and, in addition, provides the following functionality:

* Marketplace &mdash; Use on-demand and spot GPUs from AWS, GCP, Nebius, Lambda, Runpod, Verda, and MassedCompute without your own cloud account
* Billing &mdash; Pay for the marketplace from your balance, topped up with a card manually or automatically
* [Exports](/docs/concepts/exports/) &mdash; Make fleets, gateways, and models of one project available to other projects
* [Metering](/docs/concepts/gateways/#meter-tokens) &mdash; Meter tokens and set per-token prices and quotas for exported [models](/docs/concepts/exports/#export-models)
* [Registry](/docs/concepts/presets/#registry) &mdash; Access a registry of ready-to-deploy [presets](/docs/concepts/presets/)

### Backends

In `dstack` Sky, [backends](/docs/concepts/backends/) are of two kinds, shown in the `Billing` column on the project settings page:

* `Marketplace` &mdash; Backends included by default, paid through your `dstack` Sky balance
* `BYOC` &mdash; Backends configured with your own cloud credentials, including Kubernetes, paid to the cloud provider

A project can use `Marketplace` backends, `BYOC` backends, or both.
For your own servers, no backend configuration is required. Use [SSH fleets](/docs/concepts/fleets/#ssh-fleets) instead.

> To learn how to work with `dstack`, see the open-source [documentation](/docs/).

!!! info "Where do I start?"
    1. Sign up for [`dstack` Sky](https://sky.dstack.ai)
    2. Follow [Quickstart](quickstart.md)
    3. Install agent [skills](quickstart.md#skills)
    4. Explore quickstart, concepts, guides, and examples in the open-source [documentation](/docs/)
    5. Join [Discord](https://discord.gg/u8SmfwPpMd)
