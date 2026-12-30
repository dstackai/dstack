---
title: Fleets
description: Managing pools of compute instances
---

# Fleets

Before submitting runs, you must create a fleet. Fleets act as both pools of instances and templates for how those instances are provisioned.

> `dstack` supports two fleet types: [backend fleets](#backend-fleets) (which are provisioned dynamically in the cloud or on Kubernetes), and [SSH fleets](#ssh-fleets) (which use existing on-prem servers).

## Apply a configuration

To create a fleet, define its configuration in a YAML file. The filename must end with `.dstack.yml` (e.g. `.dstack.yml` or `fleet.dstack.yml`), regardless of fleet type.

=== "Backend fleets"
    If you're using cloud providers or Kubernetes clusters and have configured the corresponding [backends](backends.md), create a backend fleet as follows:

    <div editor-title="fleet.dstack.yml"> 

    ```yaml
    type: fleet
    name: my-fleet

    # Allow to provision of up to 2 instances
    nodes: 0..2

    # Uncomment to ensure instances are inter-connected
    #placement: cluster

    # Deprovision instances above the minimum if they remain idle
    idle_duration: 1h

    resources:
      # Allow to provision up to 8 GPUs
      gpu: 0..8
    ```

    </div>

    > To explore matching offers from configured backends before creating the fleet, use
    > [`dstack offer`](../reference/cli/dstack/offer.md) without `--fleet`.
    > Use `--gpu`, `--backend`, and [other arguments](../reference/cli/dstack/offer.md#usage) to filter offers.

    Pass the fleet configuration to `dstack apply`:

    <div class="termy">

    ```shell
    $ dstack apply -f fleet.dstack.yml
        
      #  BACKEND  REGION           RESOURCES                 SPOT  PRICE
      1  gcp      us-west4         2xCPU, 8GB, 100GB (disk)  yes   $0.010052
      2  azure    westeurope       2xCPU, 8GB, 100GB (disk)  yes   $0.0132
      3  gcp      europe-central2  2xCPU, 8GB, 100GB (disk)  yes   $0.013248

    Create the fleet? [y/n]: y

      FLEET     INSTANCE  BACKEND              GPU             PRICE    STATUS  CREATED 
      my-fleet  0         gcp (europe-west-1)  L4:24GB (spot)  $0.1624  idle    3 mins ago      
                1         gcp (europe-west-1)  L4:24GB (spot)  $0.1624  idle    3 mins ago    
    ```

    </div>

    If the `nodes` range starts with `0`, `dstack apply` creates only a template. Instances are provisioned only when you submit runs.

=== "SSH fleets"
    If you have a group of on-prem servers accessible via SSH, you can create an SSH fleet as follows:

    <div editor-title="fleet.dstack.yml"> 
    
    ```yaml
    type: fleet
    name: my-fleet
    
    # Uncomment if instances are interconnected
    #placement: cluster

    ssh_config:
      user: ubuntu
      identity_file: ~/.ssh/id_rsa
      hosts:
        - 3.255.177.51
        - 3.255.177.52
    ```
      
    </div>

    Pass the fleet configuration to `dstack apply`:

    <div class="termy">

    ```shell
    $ dstack apply -f fleet.dstack.yml
        
    Provisioning...
    ---> 100%

      FLEET     INSTANCE  BACKEND       GPU      PRICE  STATUS  CREATED 
      my-fleet  0         ssh (remote)  L4:24GB  $0     idle    3 mins ago      
                1         ssh (remote)  L4:24GB  $0     idle    3 mins ago    
    ```

    </div>

    `dstack apply` automatically connects to on-prem servers, installs the required dependencies, and adds them to the created fleet.

    ??? info "Host requirements"
        1.&nbsp;Hosts must be Linux-based with systemd, have a 64-bit x86 or ARM CPU, and have Docker pre-installed.

        === "NVIDIA"
            2.&nbsp;Hosts with NVIDIA GPUs must also be pre-installed with NVIDIA drivers that support CUDA 13.0 and
            [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).

        === "AMD"
            2.&nbsp;Hosts with AMD GPUs must also be pre-installed with AMDGPU-DKMS kernel driver (e.g. via
            [native package manager](https://rocm.docs.amd.com/projects/install-on-linux/en/latest/install/native-install/index.html)
            or [AMDGPU installer](https://rocm.docs.amd.com/projects/install-on-linux/en/latest/install/amdgpu-install.html).)

        === "Tenstorrent"
            2.&nbsp;Hosts with Tenstorrent accelerators must be pre-installed with [Tenstorrent software](https://docs.tenstorrent.com/getting-started/README.html#software-installation).
            This must include the drivers and HugePages.

        3.&nbsp;The user specified must have passwordless `sudo` access.

        4.&nbsp;The SSH server must be running and configured with `AllowTcpForwarding yes` in `/etc/ssh/sshd_config`. The SSH key must be RSA, ECDSA, or Ed25519.

        5.&nbsp;The firewall must allow SSH and should forbid any other connections from external networks.

        6.&nbsp;If `placement` is set to `cluster`, hosts must be able to communicate with each other.

> Once the fleet is created, you can run [dev environments](dev-environments.md), [tasks](tasks.md), and [services](services.md).

## Configuration options

Backend fleets support [many options](../reference/dstack.yml/fleet.md); see some major configuration examples below.

### Cluster placement

Both [backend fleets](#backend-fleets) and [SSH fleets](#ssh-fleets) allow the `placement` property to be set to `cluster`. 

This property ensures that instances are interconnected. This is required for running [multi-node tasks](tasks.md#nodes).

=== "Backend fleets"
    Backend fleets allow to provision interconnected clusters across supported backends.

    <div editor-title="fleet.dstack.yml">
        
    ```yaml
    type: fleet
    name: my-fleet
    
    nodes: 2
    placement: cluster
    
    resources:
      gpu: H100:8
    ```
        
    </div>

    #### Backends

    Fast interconnect is supported on the `aws`, `gcp`, `nebius`, `crusoe`, and `kubernetes` backends. Some backends may require additional configuration.

    === "GCP"
        On GCP, you may need to configure `extra_vpcs` and `roce_vpcs` in the `gcp` backend configuration.
        Refer to the [GCP](../examples/clusters/gcp.md) examples for more details.

    === "Nebius"
        On [Nebius](https://docs.nebius.com/compute/clusters/gpu), `dstack` automatically configures InfiniBand networking if it is supported by the selected instance type.

    === "Crusoe"
        On [Crusoe](https://docs.crusoecloud.com/networking/infiniband/managing-infiniband-networks), `dstack` automatically configures InfiniBand networking if it is supported by the selected instance type.
        Refer to the [Crusoe](../examples/clusters/crusoe.md#vms) example for more details.

    === "Kubernetes"
        If the Kubernetes cluster has interconnect configured, `dstack` can use it without additional setup.
        See the [Lambda](../examples/clusters/lambda.md#kubernetes) or [Crusoe](../examples/clusters/crusoe.md#kubernetes) examples.

=== "SSH fleets"
    If the hosts in the SSH fleet have interconnect configured, you only need to set `placement` to `cluster`.

    <div editor-title="fleet.dstack.yml"> 
        
    ```yaml
    type: fleet
    name: my-fleet

    placement: cluster

    ssh_config:
      user: ubuntu
      identity_file: ~/.ssh/id_rsa
      hosts:
        - 3.255.177.51
        - 3.255.177.52
    ```
      
    </div>

    !!! info "Network"
        By default, `dstack` automatically detects the network shared by the hosts. However, it's possible to configure it explicitly via the [`network`](../reference/dstack.yml/fleet.md#network) property.

        <!-- TODO: Add network configuration example -->

!!! info "Examples"
    See the cluster examples for [AWS](../examples/clusters/aws.md), [GCP](../examples/clusters/gcp.md), [Lambda](../examples/clusters/lambda.md), [Crusoe](../examples/clusters/crusoe.md), [Nebius](../examples/clusters/nebius.md), and [NCCL/RCCL tests](../examples/clusters/nccl-rccl-tests.md).

### Nodes

The `nodes` property is supported only by backend fleets and specifies how many nodes `dstack` must or can provision.

<div editor-title="fleet.dstack.yml"> 

```yaml
type: fleet
name: my-fleet

# Allow to provision of up to 2 instances
nodes: 0..2

# Uncomment to ensure instances are inter-connected
#placement: cluster

# Deprovision instances above the minimum if they remain idle
idle_duration: 1h

resources:
  # Allow to provision up to 8 GPUs
  gpu: 0..8
```

</div>

#### Pre-provisioning

If the `nodes` range starts with `0`, `dstack apply` creates only a template, and instances are provisioned when you submit runs.

To provision instances up front, set the `nodes` range to start above `0`. This pre-creates the initial number of instances; additional instances (if any) are provisioned on demand.


<div editor-title="fleet.dstack.yml">
        
    ```yaml
    type: fleet
    name: my-fleet
    
    nodes: 2..10

    # Uncomment to ensure instances are inter-connected
    #placement: cluster
    
    resources:
      gpu: H100:8
    ```
        
    </div>

Pre-provisioning is supported only for [VM-based backends](backends.md#vm-based).

??? info "Target number"
    To pre-provision more than the minimum number of instances, set the `target` parameter.

    <div editor-title="fleet.dstack.yml"> 

    ```yaml
    type: fleet
    name: my-fleet

    nodes:
      min: 2
      max: 10
      target: 6

    # Deprovision instances above the minimum if they remain idle
    idle_duration: 1h
    ```

    </div>

    `dstack apply` pre-provisions up to `target` and scales back to `min` after `idle_duration`.

### Resources

Backend fleets allow you to specify the resource requirements for the instances to be provisioned. The `resources` property syntax is the same as for [run configurations](dev-environments.md#resources).

### Spot policy

Backend fleets allow you to specify a `spot policy`. By default, it is set to `on-demand`. If you want to use spot instances, you must set it to `auto` if you plan to use both on-demand and spot instances, or to `spot` if only spot instances are allowed.

<div editor-title="fleet.dstack.yml"> 

```yaml
type: fleet
name: my-fleet

nodes: 0..2

# Uncomment to ensure instances are inter-connected
#placement: cluster

# Allows both on-demand and spot
spot_policy: auto

idle_duration: 1h

resources:
  gpu: 0..8
```

</div>

Note that run configurations must specify their own `spot policy` which is also set to `on-demand` by default.

On `aws` and `nebius`, the price of a spot instance can change while it runs. Set [`max_price`](../reference/dstack.yml/fleet.md#max_price) if you want to limit it: the instance is interrupted if its price grows above it.

### Backends

Backend fleets allow you to set `backends` to specify which backends are allowed to be used.

### Idle duration

Instances of a backend fleet that aren't running any jobs are `idle` and can be reused by new runs.
`dstack` terminates idle instances above [`nodes.min`](#nodes) after
[`idle_duration`](../reference/dstack.yml/fleet.md#idle_duration). If `idle_duration` is not set,
it defaults to 3 days for pre-provisioned instances and to 5 minutes for instances provisioned
when you submit runs. Instances of [container-based](backends.md#container-based) backends are
terminated as soon as they become idle.

For `idle_duration` to have an effect, `nodes` must be a range. Set `min` to `0` and `target` to
the number of instances to pre-provision:

<div editor-title="fleet.dstack.yml">
    
```yaml
type: fleet
name: my-fleet

nodes:
  min: 0
  target: 2

# Terminate instances idle for more than 1 hour
idle_duration: 1h

resources:
  gpu: 24GB
```

</div>

`dstack apply` provisions `target` instances, and every instance that stays idle for
`idle_duration` is terminated until the fleet is down to `min`. Set `idle_duration` to `0s` to
terminate instances as soon as they become idle, or to `off` to never terminate them.

!!! info "Fixed number of nodes"
    Instances are never terminated on idle duration if the fleet is already at `nodes.min`, since
    `dstack` would immediately provision new ones to maintain `min`. A fleet with a fixed size,
    e.g. `nodes: 2`, has `min` equal to `2`, so it keeps its instances regardless of
    `idle_duration`.

### Blocks

By default, a job uses the entire instance—e.g., all 8 GPUs. To allow multiple jobs on the same instance, set the `blocks` property to divide the instance. Each job can then use one or more blocks, up to the full instance.

=== "Backend fleets"
    <div editor-title=".dstack.yml">

    ```yaml
    type: fleet
    name: my-fleet

    nodes: 0..2

    resources:
      gpu: H100:8

    # Split into 4 blocks, each with 2 GPUs
    blocks: 4
    ```

    </div>

=== "SSH fleets"
    <div editor-title=".dstack.yml">

    ```yaml
    type: fleet
    name: my-fleet

    ssh_config:
      user: ubuntu
      identity_file: ~/.ssh/id_rsa
      hosts:
        - hostname: 3.255.177.51
          blocks: 4
        - hostname: 3.255.177.52
          # As many as possible, according to numbers of GPUs and CPUs
          blocks: auto
        - hostname: 3.255.177.53
          # Do not slice. This is the default value, may be omitted
          blocks: 1
    ```

    </div>

All resources (GPU, CPU, memory) are split evenly across blocks, while disk is shared.

For example, with 8 GPUs, 128 CPUs, and 2TB RAM, setting `blocks` to `8` gives each block 1 GPU, 16 CPUs, and 256 GB RAM.

Set `blocks` to `auto` to match the number of blocks to the number of GPUs.

!!! info "Multi-node tasks"
    Multi-node tasks require exclusive access to all host resources and therefore must use all blocks on each node.

### SSH config

<!-- TODO: add more detail -->

#### Proxy jump

If hosts are behind a head node (aka "login node"), configure [`proxy_jump`](../reference/dstack.yml/fleet.md#proxy_jump):

<div editor-title="fleet.dstack.yml">

    ```yaml
    type: fleet
    name: my-fleet

    ssh_config:
      user: ubuntu
      identity_file: ~/.ssh/worker_node_key
      hosts:
        - 3.255.177.51
        - 3.255.177.52
      proxy_jump:
        hostname: 3.255.177.50
        user: ubuntu
        identity_file: ~/.ssh/head_node_key
    ```

</div>

!!! info "SSH proxy"
    If the server does not use the [SSH proxy](../guides/server-deployment.md#ssh-proxy), attaching to runs with `dstack apply` or `dstack attach` requires the head-node key to be loaded into an SSH agent or configured for the head node in `~/.ssh/config`:

    <div editor-title="~/.ssh/config">

    ```
    Host 3.255.177.50
        IdentityFile ~/.ssh/head_node_key
    ```

    </div>

    `Host` must match `ssh_config.proxy_jump.hostname` or `ssh_config.hosts[n].proxy_jump.hostname` for per-host overrides.

    With the SSH proxy (recommended), users do not need the head-node key to attach to runs.

### Environment variables

If needed, you can specify environment variables that will be automatically passed to any jobs running on this fleet.

For example, these variables can be used to configure a proxy:

```yaml
type: fleet
name: my-fleet

env:
  - HTTP_PROXY=http://proxy.example.com:80
  - HTTPS_PROXY=http://proxy.example.com:80
  - NO_PROXY=localhost,127.0.0.1

ssh_config:
  user: ubuntu
  identity_file: ~/.ssh/id_rsa
  hosts:
    - 3.255.177.51
    - 3.255.177.52
```

!!! info "Reference"
    The fleet configuration file supports additional options, including [`instance_types`](../reference/dstack.yml/fleet.md#instance_types), [`max_price`](../reference/dstack.yml/fleet.md#max_price), [`regions`](../reference/dstack.yml/fleet.md#max_price), among others. For the complete list, see the [reference](../reference/dstack.yml/fleet.md).

## Export fleets

Fleets can be exported to other projects, allowing those projects to use the exported fleets
for running dev environments, tasks, and services. See [Exports](exports.md) for more details.

## Manage fleets

### List fleets

The [`dstack fleet`](../reference/cli/dstack/fleet.md#dstack-fleet-list) command lists fleet instances and their status:

<div class="termy">

```shell
$ dstack fleet

 FLEET     INSTANCE  BACKEND              GPU             PRICE    STATUS  CREATED 
 my-fleet  0         gcp (europe-west-1)  L4:24GB (spot)  $0.1624  idle    3 mins ago      
           1         gcp (europe-west-1)  L4:24GB (spot)  $0.1624  idle    3 mins ago    
```

</div>

### Update fleets

To update a fleet, change its configuration and pass it to `dstack apply`. `dstack` will automatically detect changes and suggest an in-place update.

<div class="termy">

```shell
$ dstack apply -f fleet.dstack.yml

Found fleet my-fleet. Detected changes that can be updated in-place:
- Configuration properties:
  - nodes
  - max_price

Update the fleet in-place? [y/n]:
```

</div>

If approved, `dstack` updates the fleet without re-creating it. For example, if `nodes.min` is increased, `dstack` provisions the missing instances, and if `nodes.max` is decreased, `dstack` terminates idle instances above it.

??? info "Supported properties"
    Backend fleets support in-place changes to `nodes`, `resources`, `backends`, `regions`, `availability_zones`, `instance_types`, `spot_policy`, `max_price`, `reservation`, and `tags`. `dstack` terminates existing instances that no longer match once they're idle. Changes to `reservation` and `tags` only apply to instances provisioned after the update.

    SSH fleets support adding and removing `hosts`. Added hosts are provisioned, and removed hosts are terminated.

    SSH fleets also support updating `identity_file` and `proxy_jump.identity_file`, including per-host overrides.

    Changes to other properties require re-creating the fleet. In this case, `dstack apply` offers to delete the fleet and create it again.

??? info "SSH key rotation"
    Updating `identity_file` and `proxy_jump.identity_file` does not require stopping runs. Allow about 20 seconds for changes to propagate before removing the old public key from the host.

### Drain instances

To work on a host of an SSH fleet, for example to update its driver, drain the instance. `dstack` interrupts its jobs and runs no new ones there until you resume it:

<div class="termy">

```shell
$ dstack fleet drain my-fleet -i 0
Instance 0 is busy. Its jobs will be interrupted. Continue? [y/n]: y
Instance 0 is draining

$ dstack fleet resume my-fleet -i 0
Instance 0 resumed
```

</div>

Once `dstack fleet` shows the instance as `drained`, no jobs run on it. If the host can't be reached, its jobs may still run there until `(unreachable)` disappears. Without `-i`, the commands apply to all instances of the fleet.

As on a spot instance, the jobs are interrupted at once, without `stop_commands` or `stop_duration`. With [`retry: true`](tasks.md#retry-policy), a run continues when another instance is free. Otherwise, it fails, including services that have other replicas.

### Delete fleets

When a fleet isn't used by a run, you can delete it by passing the fleet configuration to `dstack delete`:

<div class="termy">

```shell
$ dstack delete -f cluster.dstack.yaml
Delete the fleet my-gcp-fleet? [y/n]: y
Fleet my-gcp-fleet deleted
```

</div>

Alternatively, you can delete a fleet by passing the fleet name  to `dstack fleet delete`.
To terminate and delete specific instances from a fleet, pass `-i INSTANCE_NUM`.

### List offers

To inspect offers available through a fleet, pass `--fleet` to `dstack offer`.

<div class="termy">

```shell
$ dstack offer --gpu H100 --fleet my-fleet
```

</div>

Repeat `--fleet` to include multiple fleets. Use `--group-by gpu,backend` to aggregate offers.

!!! info "What's next?"
    1. Check [dev environments](dev-environments.md), [tasks](tasks.md), and
    [services](services.md)
    2. Read about [Backends](backends.md) guide
    3. Learn how to [export fleets](exports.md) to other projects
    4. Explore the [`.dstack.yml` reference](../reference/dstack.yml/fleet.md)
    5. See the cluster examples for [AWS](../examples/clusters/aws.md), [GCP](../examples/clusters/gcp.md), [Lambda](../examples/clusters/lambda.md), [Crusoe](../examples/clusters/crusoe.md), [Nebius](../examples/clusters/nebius.md), and [NCCL/RCCL tests](../examples/clusters/nccl-rccl-tests.md)
