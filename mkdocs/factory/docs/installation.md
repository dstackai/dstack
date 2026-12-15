---
title: Installation
description: How to install the dstack Factory server and CLI
---

# Installation

## Launch the server { #server }

The `dstack` Factory server is distributed as the `ghcr.io/dstackai/dstack-factory` Docker image.

> The image is private. To get access to `dstack` Factory, [contact us](https://calendly.com/dstackai/discovery-call).

=== "Docker"

    Log in to `ghcr.io` with the provided GitHub username and token, and run the image:

    <div class="termy">

    ```shell
    $ echo $GITHUB_TOKEN | docker login ghcr.io -u $GITHUB_USERNAME --password-stdin
    $ docker run -p 3000:3000 \
        -v $HOME/.dstack-factory/server/:/root/.dstack/server \
        ghcr.io/dstackai/dstack-factory
    ```

    </div>

On startup, the server logs the admin token and the server URL.

For production-grade deployment of the server, see the open-source [Server deployment](/docs/guides/server-deployment/) guide, which applies to `dstack` Factory as well.

> If you have an existing open-source `dstack` or `dstack` Enterprise server that you'd like to migrate to `dstack` Factory and keep its state, see the [`dstack`](migration/dstack.md) or [`dstack` Enterprise](migration/dstack-enterprise.md) migration guide.

??? info "Backends"

    To orchestrate compute across GPU clouds or Kubernetes clusters, you need to configure [backends](/docs/concepts/backends/).
    For on-prem servers, no backend configuration is required. Use [SSH fleets](/docs/concepts/fleets/#ssh-fleets) instead.

    Backends with `default` credentials are not supported in `dstack` Factory. Configure AWS, Azure, GCP, and OCI with explicit credentials.

> To learn how to work with `dstack`, see the open-source [documentation](/docs/).

## Install the CLI { #cli }

Once the server is up, you can access it via the open-source `dstack` CLI. The CLI can be used on Linux, macOS, and Windows. It requires Git and OpenSSH.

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

When the server is started, by default, it creates the `main` project and the `admin` user.

To point the CLI to the `dstack` Factory server, configure it
with the server address, user token, and project name:

<div class="termy">

```shell
$ dstack project add \
    --name main \
    --url http://127.0.0.1:3000 \
    --token bbae0f28-d3dd-4820-bf61-8f4bb40815da

Configuration is updated at ~/.dstack/config.yml
```

</div>

This configuration is stored in `~/.dstack/config.yml`.

### Use CLI or API

Once the project is configured, you can use the `dstack` CLI or API. See the [CLI & API](/docs/guides/cli-api/) guide for using the CLI and HTTP API.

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
    2. Check the [Server deployment](/docs/guides/server-deployment/) guide for production-grade deployment of the server
    3. Check the [`dstack`](migration/dstack.md) or [`dstack` Enterprise](migration/dstack-enterprise.md) migration guide for migrating an existing server to `dstack` Factory
    4. Learn how to use [exports](/docs/concepts/exports/) to make fleets and models available across projects, with per-token prices and quotas for models
