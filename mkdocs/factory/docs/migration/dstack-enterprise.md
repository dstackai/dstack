---
title: Migrate from dstack Enterprise
description: How to migrate a dstack Enterprise server to dstack Factory
---

# Migrate from dstack Enterprise

This guide shows how to migrate a `dstack` Enterprise server to `dstack` Factory. After the migration, `dstack` Factory runs in place of the `dstack` Enterprise server, with its projects, users, fleets, and runs preserved.

## 1. Pull the dstack Factory image { #image }

Find the version of the `dstack` Enterprise server. The UI shows it at the bottom of the sidebar, e.g. `0.22.11`. The minimum supported version is `0.22.1`. If the `dstack` Enterprise server is older, [upgrade](/docs/guides/upgrade/) it first.

Then, log in to `ghcr.io` with the provided GitHub username and token, and pull the `dstack` Factory image of the same version. The image tag is the version followed by a build number, e.g. `0.22.11-v1`:

<div class="termy">

```shell
$ echo $GITHUB_TOKEN | docker login ghcr.io -u $GITHUB_USERNAME --password-stdin
$ docker pull ghcr.io/dstackai/dstack-factory:0.22.11-v1
```

</div>

## 2. Create the dstack Factory database { #database }

`dstack` Factory cannot use the database of the `dstack` Enterprise server, since it has additional tables. Create a new, empty PostgreSQL database for it, even if the `dstack` Enterprise server uses SQLite.

Then, create the `dstack` Factory tables in this database. This command creates the tables and exits:

<div class="termy">

```shell
$ docker run --rm \
    -e DSTACK_DATABASE_URL=postgresql+asyncpg://user:password@db-host:5432/factory \
    -e PYTHONPATH=/dstack \
    -w /dstack/dstack_factory \
    --entrypoint uv \
    ghcr.io/dstackai/dstack-factory:0.22.11-v1 \
    run --no-sync alembic upgrade head
```

</div>

## 3. Stop the dstack Enterprise server { #stop }

Stop the `dstack` Enterprise server. If it runs in multiple replicas, stop all of them.

> Backends with `default` credentials are not supported in `dstack` Factory. Reconfigure them with explicit credentials before stopping the `dstack` Enterprise server.

From now until `dstack` Factory starts in [step 6](#start), no server is running. Running dev environments, tasks, and services don't have to be stopped. See [Downtime](#downtime).

## 4. Copy the server data { #copy }

Copy the data from the database of the `dstack` Enterprise server to the `dstack` Factory database. The commands depend on which database the `dstack` Enterprise server uses:

=== "SQLite"

    Install [pgloader](https://github.com/dimitri/pgloader), and create the `sqlite_to_psql.load` file:

    <div editor-title="sqlite_to_psql.load">

    ```
    LOAD DATABASE
        FROM {{SOURCE_PATH}}
        INTO {{TARGET_PATH}}

    WITH preserve index names, data only, no foreign keys

    EXCLUDING TABLE NAMES LIKE 'alembic_version'

    SET session_replication_role to 'replica';
    ```

    </div>

    Then, run it. `SOURCE_PATH` is the SQLite file of the `dstack` Enterprise server, and `TARGET_PATH` is the `dstack` Factory database:

    <div class="termy">

    ```shell
    $ export SOURCE_PATH=sqlite://$HOME/.dstack/server/data/sqlite.db
    $ export TARGET_PATH=postgresql://user:password@db-host:5432/factory
    $ pgloader sqlite_to_psql.load
    ```

    </div>

    `pgloader` exits with code `0` even if it fails, so make sure the summary at the end reports no errors. Warnings are safe to ignore.

=== "PostgreSQL"

    Dump the data with `pg_dump`, and load it with `psql`. `SOURCE_URL` is the database of the `dstack` Enterprise server, and `TARGET_URL` is the `dstack` Factory database:

    <div class="termy">

    ```shell
    $ export SOURCE_URL=postgresql://user:password@db-host:5432/dstack
    $ export TARGET_URL=postgresql://user:password@db-host:5432/factory
    $ pg_dump --data-only --exclude-table=alembic_version "$SOURCE_URL" > dstack-data.sql
    $ PGOPTIONS='-c session_replication_role=replica' \
        psql -v ON_ERROR_STOP=1 --single-transaction "$TARGET_URL" -f dstack-data.sql
    ```

    </div>

    `pg_dump` must be of the same or a newer major version than the PostgreSQL server of `SOURCE_URL`, and not newer than the one of `TARGET_URL`. Its warnings about circular foreign-key constraints are expected.

    Delete `dstack-data.sql` afterwards, since it contains user tokens and secrets.

Setting `session_replication_role` to `replica` skips foreign-key checks while the data is loaded. It requires a superuser, or the master user on Amazon RDS.

## 5. Copy the server files { #files }

Copy `config.yml` from the directory of the `dstack` Enterprise server to the directory of `dstack` Factory. It holds the server configuration, including the [encryption](/docs/guides/server-deployment/#encryption) keys for the data in the database.

<div class="termy">

```shell
$ mkdir -p $HOME/.dstack-factory/server
$ cp $HOME/.dstack/server/config.yml $HOME/.dstack-factory/server/
```

</div>

If run logs are stored in files, which is the default, also copy the `projects` directory:

<div class="termy">

```shell
$ cp -r $HOME/.dstack/server/projects $HOME/.dstack-factory/server/
```

</div>

## 6. Start dstack Factory { #start }

Start `dstack` Factory with the directory from [step 5](#files) and the database from [step 2](#database):

<div class="termy">

```shell
$ docker run -p 3000:3000 \
    -v $HOME/.dstack-factory/server/:/root/.dstack/server \
    -e DSTACK_DATABASE_URL=postgresql+asyncpg://user:password@db-host:5432/factory \
    ghcr.io/dstackai/dstack-factory:0.22.11-v1
```

</div>

On startup, `dstack` Factory logs the admin token, which is the same as before. User tokens are preserved too, so if `dstack` Factory runs at the URL of the `dstack` Enterprise server, the CLI doesn't need to be reconfigured.

Pass the same environment variables as for the `dstack` Enterprise server, including the SSO settings (`DSTACK_OKTA_*`, `DSTACK_ENTRA_*`, and `DSTACK_GOOGLE_*`). Users keep their SSO identities.

> After this step, do not start the `dstack` Enterprise server. Both servers would manage the same instances.

## Downtime

From [step 3](#stop) to [step 6](#start), no server is running. During this time, the CLI, API, and UI are not available, and nothing new is provisioned.

### Runs

Running dev environments, tasks, and services keep running, and `dstack` Factory picks them up once it starts, with no gaps in their logs.

### Services

Requests to services fail during the downtime, except for services with a [gateway](/docs/concepts/gateways/) and with [authorization](/docs/concepts/services/#authorization) disabled.

### Starting and finishing runs

A run that finishes during the downtime waits 5 minutes for `dstack` Factory to collect its exit status and last logs. A run that is starting waits 5 minutes for `dstack` Factory to launch it. If `dstack` Factory starts later than that, the run fails.

!!! info "What's next?"
    1. Check the [Installation](../installation.md) guide for installing the `dstack` Factory server and CLI
    2. Check the [Server deployment](/docs/guides/server-deployment/) guide for production-grade deployment of the server
