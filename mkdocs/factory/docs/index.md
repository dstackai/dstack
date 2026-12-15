---
title: What is dstack Factory?
description: Introduction to dstack Factory and how it works
---

# What is dstack Factory?

`dstack` Factory extends the open-source [`dstack`](/docs/) with additional functionality such as fleet and model [exports](/docs/concepts/exports/), [preset](/docs/concepts/presets/) registry, and token metering. `dstack` Factory also automates billing for both compute and tokens, and supports SSO.

`dstack` Factory streamlines both training and inference end-to-end on rented or owned compute.

> Since `dstack` Factory comes with metering and billing, it allows you to go from bare-metal capacity to a full-fledged compute and inference provider in one day. You can serve compute and tokens internally or sell them externally.

<!-- Token factory diagram — prebuilt light/dark SVG pair shared with the landing
     (website/src/components/TokenFactoryDiagram.tsx), served from the
     dstackai/static-assets repo. The files are self-contained (embedded fonts + logos);
     the pair swaps with the docs theme via .arch-svg in
     mkdocs/assets/stylesheets/cloudscape-docs.css. -->
<img class="arch-svg arch-svg--light" src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-diagram-v1.svg" alt="dstack Factory diagram">
<img class="arch-svg arch-svg--dark" src="https://dstack.ai/static-assets/static-assets/images/dstack-factory-diagram-v1-dark.svg" alt="dstack Factory diagram">

`dstack` Factory extends the open-source `dstack` server with additional functionality, while keeping the open-source CLI fully compatible.

## How does it work?

`dstack` Factory has all the features of open-source `dstack` and, in addition, provides the following functionality:

* [Exports](/docs/concepts/exports/) &mdash; Make fleets, gateways, and models of one project available to other projects
* [Metering](/docs/concepts/gateways/#meter-tokens) &mdash; Meter tokens and set per-token prices and quotas for exported [models](/docs/concepts/exports/#export-models)
* [Registry](/docs/concepts/presets/#registry) &mdash; Access a registry of ready-to-deploy [presets](/docs/concepts/presets/)
* Billing &mdash; Automate billing for compute and token usage
* SSO &mdash; Sign in with Okta, Microsoft Entra ID, Google, or GitHub

To get access to `dstack` Factory, [contact us](https://calendly.com/dstackai/discovery-call).

!!! info "Where do I start?"
    1. Proceed to [installation](installation.md)
    2. Download the [whitepaper](/#whitepaper)
    3. [Book a demo](https://calendly.com/dstackai/discovery-call)
