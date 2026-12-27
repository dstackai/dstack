---
title: Quickstart
description: Quick guide to signing up for dstack Sky, creating a project, and setting up the CLI
---

# Quickstart

## Sign up { #sign-up }

Sign in to [`dstack` Sky](https://sky.dstack.ai) with your GitHub account.

## Create a project { #project }

Create a [project](/docs/concepts/projects/) on the `Projects` page and choose its billing:

* `Marketplace` &mdash; On-demand and spot GPUs from a variety of providers, paid through your `dstack` Sky balance
* `BYOC` &mdash; Your own cloud accounts, configured as [backends](/docs/concepts/backends/) and paid to the cloud provider

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-sky-project-wizard-settings.png" width="750px" />

### Create a fleet

Before you can submit runs, the project needs a [fleet](/docs/concepts/fleets/).
Keep `Default fleet` enabled in the wizard's `Fleets` step to create one with the project.
With `Min number of instances` set to `0`, the fleet provisions instances only when runs need them.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-sky-project-wizard-fleets.png" width="750px" />

Once the project is created, you can create other fleets as needed, on the `Fleets` page or with `dstack apply`.
For your own servers, use [SSH fleets](/docs/concepts/fleets/#ssh-fleets).

> Unlike open-source `dstack`, `dstack` Sky requires each run to specify its fleets, via `fleets` in the configuration, e.g. `fleets: [default]`, or via `--fleet`, and limits a run to two fleets.

## Backends { #backends }

The project's backends are listed on its `Settings` page, with `Marketplace` or `BYOC` in the `Billing` column.

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-sky-project-backends.png" width="500px" />

To use `Marketplace` backends, top up your balance on the `Billing` page.
If the balance runs out, `dstack` Sky stops the instances on `Marketplace` backends.
To avoid that, enable automatic top-up on the same page: when the balance falls below the threshold you set, your payment method is charged.

### BYOC { #byoc }

To use your own cloud account or Kubernetes cluster, add it as a `BYOC` backend on the project's `Settings` page, or switch an existing backend's `Billing` to `BYOC`, and specify its `Backend config`:

<img src="https://dstack.ai/static-assets/static-assets/images/dstack-sky-project-backend-config.png" width="500px" />

The `Backend config` holds a single backend.
To use an example from [Backends](/docs/concepts/backends/), copy the item under `backends`, without the `projects` and `backends` keys around it.

`default` credentials aren't supported. Specify `creds` explicitly.

When you switch a backend to `BYOC`, its running instances are billed through your `dstack` Sky balance until they're terminated.
Switching back to `Marketplace` deletes the stored credentials.

## Install the CLI { #cli }

Once the project is created, you can access it via the open-source `dstack` CLI.
The CLI can be used on Linux, macOS, and Windows. It requires Git and OpenSSH.

=== "uv"

    <div class="termy">

    ```shell
    $ uv tool install dstack -U
    ```

    </div>

=== "pip"

    <div class="termy">

    ```shell
    $ pip install dstack -U
    ```

    </div>

For Windows and shell autocompletion, see [Installation](/docs/installation/#cli) in the `dstack` docs.

### Configure the project

To point the CLI to your `dstack` Sky project, run the `dstack project add` command from the project's `Settings` page.
It includes the server address, your user token, and the project name:

<div class="termy">

```shell
$ dstack project add \
    --url https://sky.dstack.ai \
    --name my-project \
    --token bbae0f28-d3dd-4820-bf61-8f4bb40815da

Configuration is updated at ~/.dstack/config.yml
```

</div>

This configuration is stored in `~/.dstack/config.yml`.

### Use CLI or API

Once the project is configured, you can use the `dstack` CLI or API.

> See the [CLI & API](/docs/guides/cli-api/) guide for using the CLI and HTTP API.

## Install agent skills { #skills }

If you'd like to use `dstack` with AI agents like Claude, Codex, and Cursor,
install [`dstack` skills](https://skills.sh/dstackai/dstack/dstack) to help
them use the CLI and edit configuration files.

<div class="termy">

```shell
$ npx skills add dstackai/dstack
```

</div>

We're actively improving Skills and would love your feedback in [GitHub issues](https://github.com/dstackai/dstack/issues).

## Get started with `dstack` { #get-started }

> To learn how to use `dstack`, explore the open-source [documentation](/docs/) and see the quickstart, concepts, guides, and examples.

!!! info "What's next?"
    1. Explore the open-source [documentation](/docs/) and see the quickstart, concepts, guides, and examples
    2. See [Backends](/docs/concepts/backends/) to configure your own cloud accounts
    3. Install agent [skills](#skills)
    4. Join [Discord](https://discord.gg/u8SmfwPpMd)
