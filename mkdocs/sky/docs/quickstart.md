---
title: Quickstart
description: Quick guide to signing up for dstack Sky and setting up the CLI
---

# Quickstart

## Sign up { #sign-up }

Sign in to [`dstack` Sky](https://sky.dstack.ai) with your GitHub account.

## Create a project { #project }

Create a [project](/docs/concepts/projects/) and choose its billing:

* `Marketplace` &mdash; Use compute without your own cloud account and pay through your `dstack` Sky balance
* `BYOC` &mdash; Use your own cloud account and pay the cloud provider

## Billing { #billing }

To use `Marketplace` backends, top up your balance on the `Billing` page. Until then, `dstack apply` shows no marketplace offers.
To keep the balance from running out, enable automatic top-up on the same page.

> To learn how to work with `dstack`, see the open-source [documentation](/docs/).

## Install the CLI { #cli }

Once the project is created, you can access it via the `dstack` CLI.

> The CLI can be used on Linux, macOS, and Windows. It requires Git and OpenSSH.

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

!!! info "What's next?"
    1. Explore quickstart, concepts, guides, and examples in the open-source [documentation](/docs/)
    2. See [Backends](/docs/concepts/backends/) to configure your own cloud accounts
    3. Join [Discord](https://discord.gg/u8SmfwPpMd)
