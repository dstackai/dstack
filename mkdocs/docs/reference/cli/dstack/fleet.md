# dstack fleet

Fleets enable efficient provisioning and management of clusters and instances.

## dstack fleet list

The `dstack fleet list` command displays fleets and instances.

<div class="termy">

```shell
$ dstack fleet list --help
#GENERATE#
```

</div>

## dstack fleet delete

The `dstack fleet delete` deletes fleets and instances.
Cloud instances are terminated upon deletion.

<div class="termy">

```shell
$ dstack fleet delete --help
#GENERATE#
```

</div>

## dstack fleet drain

The `dstack fleet drain` command interrupts the jobs on instances of an SSH fleet, and runs no new ones there until the instances are resumed.

<div class="termy">

```shell
$ dstack fleet drain --help
#GENERATE#
```

</div>

## dstack fleet resume

The `dstack fleet resume` command resumes drained instances.

<div class="termy">

```shell
$ dstack fleet resume --help
#GENERATE#
```

</div>

[//]: # (TODO: Provide examples)
