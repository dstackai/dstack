---
title: Tasks
description: Running commands for training and batch processing
---

# Tasks

A task allows you to run arbitrary commands on one or more nodes. They are best suited for jobs like training or batch processing.

??? info "Prerequisites"
    Before running a task, make sure you’ve [installed](../installation.md) the server and CLI, and created a [fleet](fleets.md).

## Apply a configuration

First, define a task configuration as a YAML file.
The filename must end with `.dstack.yml` (e.g. `.dstack.yml` or `dev.dstack.yml` are both acceptable).

[//]: # (TODO: Make tabs - single machine & multi-node tasks & web app)

<div editor-title=".dstack.yml"> 

```yaml
type: task
# The name is optional, if not specified, generated randomly
name: trl-sft
fleets: [my-fleet]

python: 3.12

# Uncomment to use a custom Docker image
#image: huggingface/trl-latest-gpu

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - | 
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  # One to two H100 GPUs
  gpu: H100:1..2
  shm_size: 24GB
```

</div>

> Explicitly specify the fleets to consider for the run, either with `fleets` in the configuration
> or `--fleet` in `dstack apply` (see [Fleets](#fleets)).

To run a task, pass the configuration to [`dstack apply`](../reference/cli/dstack/apply.md):

<div class="termy">

```shell
$ dstack apply -f .dstack.yml

 #  BACKEND  REGION    RESOURCES                    SPOT  PRICE
 1  runpod   CA-MTL-1  18xCPU, 100GB, A5000:24GB:2  yes   $0.22
 2  runpod   EU-SE-1   18xCPU, 100GB, A5000:24GB:2  yes   $0.22
 3  gcp      us-west4  27xCPU, 150GB, A5000:24GB:3  yes   $0.33

Submit the run trl-sft? [y/n]: y

Launching `axolotl-train`...
---> 100%

{'loss': 1.4967, 'grad_norm': 1.2734375, 'learning_rate': 1.0000000000000002e-06, 'epoch': 0.0}
  0% 1/24680 [00:13<95:34:17, 13.94s/it]
  6% 73/1300 [00:48<13:57,  1.47it/s]
```

</div>

`dstack apply` automatically provisions instances and runs the task.

<span id="distributed-tasks"></span>

## Nodes

By default, a task runs on a single node.
However, you can run it on a cluster of nodes by specifying `nodes`.

<div editor-title="examples/distributed-training/torchrun/.dstack.yml">

```yaml
type: task
name: train-distrib

nodes: 2

python: 3.12
env:
  - NCCL_DEBUG=INFO
commands:
  - git clone https://github.com/pytorch/examples.git pytorch-examples
  - cd pytorch-examples/distributed/ddp-tutorial-series
  - uv pip install -r requirements.txt
  - |
    torchrun \
      --nproc-per-node=$DSTACK_GPUS_PER_NODE \
      --node-rank=$DSTACK_NODE_RANK \
      --nnodes=$DSTACK_NODES_NUM \
      --master-addr=$DSTACK_MASTER_NODE_IP \
      --master-port=12345 \
      multinode.py 50 10

resources:
  gpu: 24GB:1..2
  shm_size: 24GB
```

</div>

!!! info "Cluster placement"
    To submit a multi-node task, you must create at least one fleet with a [cluster placement](fleets.md#cluster-placement).
    <!-- TODO: Update the link once fleets.md is refactored. -->

Jobs on each node communicate using their private IP addresses. Use `DSTACK_MASTER_NODE_IP`, `DSTACK_NODES_IPS`, `DSTACK_NODE_RANK`, and other [system environment variables](#system-environment-variables) for inter-node communication.

<!-- TODO: explain `startup_order` and `stop_criteria` / MPI -->

`dstack` is easy to use with `accelerate`, `torchrun`, Ray, Spark, and any other distributed frameworks.
    
!!! info "Examples"
    See the training examples for [TRL](../examples/training/trl.md#distributed-training), [Axolotl](../examples/training/axolotl.md#distributed-training), [Ray+RAGEN](../examples/training/ray-ragen.md), and [Miles](../examples/training/miles.md).

    See the cluster examples for [AWS](../examples/clusters/aws.md), [GCP](../examples/clusters/gcp.md), [Lambda](../examples/clusters/lambda.md), [Crusoe](../examples/clusters/crusoe.md), [Nebius](../examples/clusters/nebius.md), and [NCCL/RCCL tests](../examples/clusters/nccl-rccl-tests.md).

??? info "Network interface"
    Distributed frameworks usually detect the correct network interface automatically,
    but sometimes you need to specify it explicitly.

    For example, with PyTorch and the NCCL backend, you may need
    to add these commands to tell NCCL to use the private interface:

    ```yaml
    commands:
      - apt-get install -y iproute2
      - >
        if [[ $DSTACK_NODE_RANK == 0 ]]; then
          export NCCL_SOCKET_IFNAME=$(ip -4 -o addr show | fgrep $DSTACK_MASTER_NODE_IP | awk '{print $2}')
        else
          export NCCL_SOCKET_IFNAME=$(ip route get $DSTACK_MASTER_NODE_IP | sed -E 's/.*?dev (\S+) .*/\1/;t;d')
        fi
      # ... The rest of the commands
    ```

??? info "SSH"
    You can log in to any node from any node via SSH on port 10022 using the `~/.ssh/dstack_job` private key.
    For convenience, `~/.ssh/config` is preconfigured with these options, so a simple `ssh <node_ip>` is enough.
    For a list of nodes IPs check the `DSTACK_NODES_IPS` environment variable.

### Node groups

A task can define multiple node groups. Each group has its own `nodes` count,
`resources`, `commands`, and `ports`.

<div editor-title=".dstack.yml"> 

```yaml
type: task
name: ray-cluster

python: 3.12

groups:
  - name: head
    nodes: 1
    commands:
      - pip uninstall -y ray && pip install -U "ray[default]"
      - ray start --head --port=6379 --block
    resources:
      cpu: 2
      memory: 4GB..
    ports:
      - 8265

  - name: workers
    nodes: 2
    commands:
      - pip uninstall -y ray && pip install -U "ray[default]"
      - ray start --address=${{ groups[0].nodes[0].IP_ADDRESS }}:6379 --block
    resources:
      gpu: H100:8
```

</div>

Commands in any group can reference the internal IP address of any node in the run via
`${{ groups[i].nodes[j].IP_ADDRESS }}`, where `i` is the index of the group in `groups` and `j` is
the index of the node within that group.

> `groups[0].nodes[0]` is the run's master node — it is what `DSTACK_MASTER_NODE_IP` resolves to.

Currently, only `resources`, `commands`, `stop_commands`, `stop_duration`, and `ports` can be configured per node group. [`groups`](../reference/dstack.yml/task.md#_groups) and top-level `nodes` are mutually exclusive. Support for other properties is coming soon. If `groups` is set, top-level `resources` is ignored. Set `resources` in each group.

> See the [Ray+RAGEN](../examples/training/ray-ragen.md) example for running a Ray cluster,
and the [NCCL/RCCL tests](../examples/clusters/nccl-rccl-tests.md) example for running `mpirun` with node groups.

??? info "Prototyping services"
    Node groups are the task-level equivalent of a service's [replica groups](services.md#replica-groups):
    as with replica groups, each node group defines its own resources, commands, and ports.

    The example below uses node groups to prototype a service. One group runs a router node and the
    other group runs two worker nodes. The workers are registered with the router by referencing
    their IP addresses. Since the router needs its workers to be listening before it can register
    them, `startup_order: workers-first` instructs `dstack` to start the worker groups before the
    master node.

    > In a service, worker registration happens automatically when the router group sets
    > [`router`](services.md#router) to `type: smg`.

    <div editor-title=".dstack.yml">

    ```yaml
    type: task
    name: qwen38-flash-next
    image: lmsysorg/sglang:qwen38flashnext

    env:
      - HF_TOKEN
      - MODEL_ID=Qwen/Qwen3.8-Flash-Next

    startup_order: workers-first
    groups:
      # Router
      - nodes: 1
        commands:
          - pip install smg
          - |
            smg launch \
              --worker-urls \
                http://${{ groups[1].nodes[0].IP_ADDRESS }}:8000 \
                http://${{ groups[1].nodes[1].IP_ADDRESS }}:8000 \
              --policy cache_aware \
              --host 0.0.0.0 \
              --port 8000
        ports:
          - 8000
        resources:
          cpu: 4
      
      # Workers
      - nodes: 2
        commands:
          - |
            python -m sglang.launch_server \
              --model-path $MODEL_ID \
              --tp $DSTACK_GPUS_PER_NODE \
              --ep $DSTACK_GPUS_PER_NODE \
              --mem-fraction-static 0.85 \
              --chunked-prefill-size 8192 \
              --linear-attn-prefill-backend flashinfer \
              --linear-attn-decode-backend flashinfer \
              --mamba-ssm-dtype bfloat16 \
              --reasoning-parser auto \
              --host 0.0.0.0 \
              --port 8000
        resources:
          gpu: H200:4
    ```

    </div>

    > The [`dstack-prototyping`](https://skills.sh/dstackai/dstack/dstack-prototyping) skill is designed specifically to help agents use tasks when prototyping a service.
    > Install it along with the [`dstack`](https://skills.sh/dstackai/dstack/dstack) skill via `npx skills add dstackai/dstack`.

## Retry policy

By default, if `dstack` can't find capacity, or the task exits with an error, or the instance is interrupted, 
the run will fail.

If you'd like `dstack` to automatically retry, configure the 
[retry](../reference/dstack.yml/task.md#retry) property accordingly:

<!-- TODO: Add a relevant example -->

<div editor-title=".dstack.yml">

```yaml
type: task
name: trl-sft

python: 3.12

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - |
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

retry:
  on_events: [no-capacity, error, interruption]
  # Retry for up to 1 hour
  duration: 1h
```

</div>

If one job of a multi-node task fails with retry enabled,
`dstack` will stop all the jobs and resubmit the run.

!!! info "Retry duration"
    The duration period is calculated as a run age for `no-capacity` event and as a time passed since the last `interruption` and `error` for `interruption` and `error` events.

#### Priority

Be default, submitted runs are scheduled in the order they were submitted.
When compute resources are limited, you may want to prioritize some runs over others.
This can be done by specifying the [`priority`](../reference/dstack.yml/task.md) property in the run configuration:

<!-- TODO: Add a relevant example -->

<div editor-title=".dstack.yml">

```yaml
type: task
name: trl-sft

python: 3.12

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - |
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

priority: 50
```

</div>

`dstack` tries to provision runs with higher priority first.
While a run is retrying on `no-capacity`, runs with lower priority are not given the idle
instances, or idle `blocks` of instances, that the retrying run could use itself: those with
the `resources` it requests, among the fleets and instances it may use (`fleets`, `instances`).
Runs with lower priority can still use all other idle instances and provision new instances.

## Ports

A task can configure ports. In this case, if the task is running an application on a port, `dstack apply` 
will securely allow you to access this port from your local machine through port forwarding.

<div editor-title=".dstack.yml"> 

```yaml
type: task
name: streamlit-hello

python: 3.12

commands:
  - uv pip install streamlit
  - streamlit hello
ports: 
  - 8501
```

</div>

When running it, `dstack apply` forwards `8501` port to `localhost:8501`, enabling secure access to the running
application.

## Configuration options

### Commands

`commands` can be a list or a single string. List items run one after another, and if one fails, the rest don't run.

Within a multi-line string, a failing line doesn't stop the lines after it. To stop at the first failure, start the string with `set -e`:

<div editor-title=".dstack.yml">

```yaml
type: task
name: train

python: 3.12

commands: |
  set -e
  uv pip install -r requirements.txt
  python train.py
```

</div>

The same applies to multi-line list items.

??? info "Entrypoint"
    If `entrypoint` is set, `commands` are passed to it as arguments, one per list item. A single string is passed as one argument and is not split on spaces.

### Stop commands

When a task is stopped, for example, with [`dstack stop`](#manage-runs), its processes get `SIGINT`. To stop it another way, set `stop_commands`. They run instead of sending `SIGINT`, with the same shell, user, and environment variables as `commands`, plus `DSTACK_JOB_PID`, the PID of the process that runs `commands`.

For example, to stop a training script that saves a checkpoint on `SIGTERM`:

<div editor-title=".dstack.yml">

```yaml
type: task
name: train

python: 3.12

commands:
  - uv pip install -r requirements.txt
  - exec python train.py
stop_commands: kill -TERM $DSTACK_JOB_PID
stop_duration: 2m
```

</div>

`commands` run in a shell, so `DSTACK_JOB_PID` is the PID of that shell. `exec` replaces the shell with the last command, so that `DSTACK_JOB_PID` is the PID of the script.

If `stop_commands` fail, the processes get `SIGINT` after all. Processes still running after [`stop_duration`](../reference/dstack.yml/task.md#stop_duration) get `SIGKILL`, and so do `stop_commands` that are still running. Variables that `commands` set with `export` are not visible to `stop_commands`.

With [node groups](#node-groups), set `stop_commands` in each group. A group can also set its own `stop_duration`, which takes precedence over the top-level one.

### Environment variables

<div editor-title=".dstack.yml"> 

```yaml
type: task
name: trl-sft

python: 3.12

env:
  - HF_TOKEN
  - HF_HUB_ENABLE_HF_TRANSFER=1
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - | 
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  gpu: H100:1
```

</div>

If you don't assign a value to an environment variable (see `HF_TOKEN` above), 
`dstack` will require the value to be passed via the CLI or set in the current process.

<span id="system-environment-variables"></span>
??? info "System environment variables"
    The following environment variables are available in any run by default:
    
    | Name                    | Description                                                      |
    |-------------------------|------------------------------------------------------------------|
    | `DSTACK_RUN_NAME`       | The name of the run                                              |
    | `DSTACK_REPO_ID`        | The ID of the repo                                               |
    | `DSTACK_GPUS_NUM`       | The total number of GPUs in the run                              |
    | `DSTACK_NODES_NUM`      | The number of nodes in the run                                   |
    | `DSTACK_GPUS_PER_NODE`  | The number of GPUs per node                                      |
    | `DSTACK_NODE_RANK`      | The rank of the node                                             |
    | `DSTACK_MASTER_NODE_IP` | The internal IP address of the master node                       |
    | `DSTACK_NODES_IPS`      | The list of internal IP addresses of all nodes delimited by "\n" |
    | `DSTACK_MPI_HOSTFILE`   | The path to a pre-populated MPI hostfile. The file lists GPU nodes as `<ip> slots=<gpus>` and CPU nodes as `<ip>` |
    | `DSTACK_WORKING_DIR`    | The working directory of the run                                 |
    | `DSTACK_REPO_DIR`       | The directory where the repo is mounted (if any)                 |

### Docker

#### Default image

If you don't specify `image`, `dstack` uses its [base](https://github.com/dstackai/dstack/tree/master/docker/base) Docker image pre-configured with 
    `uv`, `python`, `pip`, essential CUDA drivers, `mpirun`, and NCCL tests (under `/opt/nccl-tests/build`). 

Set the `python` property to pre-install a specific version of Python.

<div editor-title=".dstack.yml"> 

```yaml
type: task
name: train    

python: 3.12

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - | 
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  gpu: H100:1..2
  shm_size: 24GB
```

</div>

??? info "NVCC"
    By default, the base Docker image doesn’t include `nvcc`, which is required for building custom CUDA kernels. 
    If you need `nvcc`, set the [`nvcc`](../reference/dstack.yml/dev-environment.md#nvcc) property to true.

    ```yaml
    type: task
    name: train    

    python: 3.12
    nvcc: true

    env:
      - MODEL=Qwen/Qwen2.5-0.5B
      - DATASET=stanfordnlp/imdb

    commands:
      - uv pip install trl
      - uv pip install flash_attn --no-build-isolation
      - |
        trl sft \
          --model_name_or_path $MODEL --dataset_name $DATASET \
          --attn_implementation=flash_attention_2 \
          --num_processes $DSTACK_GPUS_PER_NODE

    resources:
      gpu: H100:1
    ```

#### Custom image

If you want, you can specify your own Docker image via `image`.

<!-- TODO: Automatically detect the shell -->

<div editor-title=".dstack.yml"> 

```yaml
type: task
name: trl-sft

image: huggingface/trl-latest-gpu

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

# if shell is not specified, `sh` is used for custom images
shell: bash

commands:
  - source activate trl
  - |
    trl sft --model_name_or_path $MODEL \
        --dataset_name $DATASET \
        --output_dir /output \
        --torch_dtype bfloat16 \
        --use_peft true

resources:
  gpu: H100:1
```

</div>

!!! info "No commands"
    If `commands` are not specified, `dstack` runs `image`’s entrypoint (or fails if none is set).

??? info "Registry rate limits"
    The `dstack` server queries the Docker registry for details about your custom image, such as its default user and entrypoint. If you are submitting many jobs and hitting the registry’s rate limit, try setting [`registry_auth`](../reference/dstack.yml/task.md#registry_auth), as many registries offer higher rate limits for authenticated users.

#### Docker in Docker

Set `docker` to `true` to enable the `docker` CLI in your task, e.g., to run or build Docker images, or use Docker Compose.

<div editor-title=".dstack.yml"> 

```yaml
type: task
name: docker-nvidia-smi

docker: true

commands:
  - docker run --gpus all nvidia/cuda:12.3.0-base-ubuntu22.04 nvidia-smi

resources:
  gpu: 1
```

</div>

Cannot be used with `python` or `image`. Not supported on `daytona`, `lium`, `runpod`, `slurm`, or `vastai`.

#### Privileged mode

To enable privileged mode, set [`privileged`](../reference/dstack.yml/dev-environment.md#privileged) to `true`.

Not supported with `daytona`, `lium`, `runpod`, `slurm`, and `vastai`.

#### Private registry
    
Use the [`registry_auth`](../reference/dstack.yml/dev-environment.md#registry_auth) property to provide credentials for a private Docker registry. 

```yaml
type: task
name: train

env:
  - NGC_API_KEY

image: nvcr.io/nvidia/pytorch:25.05-py3
registry_auth:
  username: $oauthtoken
  password: ${{ env.NGC_API_KEY }}

commands:
  - git clone https://github.com/pytorch/examples.git pytorch-examples
  - cd pytorch-examples/distributed/ddp-tutorial-series
  - pip install -r requirements.txt
  - |
    torchrun \
      --nproc-per-node=$DSTACK_GPUS_PER_NODE \
      --nnodes=$DSTACK_NODES_NUM \
      multinode.py 50 10

resources:
  gpu: H100:1..2
  shm_size: 24GB
```

### Working directory

If `working_dir` is not specified, it defaults to the working directory set in the Docker image. For example, the [default image](#default-image) uses `/dstack/run` as its working directory.

If the Docker image does not have a working directory set, `dstack` uses `/` as the `working_dir`.

The `working_dir` must be an absolute path. The tilde (`~`) is supported (e.g., `~/my-working-dir`).

<!-- TODO: Elaborate on `entrypoint` -->

### Files

Sometimes, when you run a task, you may want to mount local files. This is possible via the [`files`](../reference/dstack.yml/task.md#_files) property. Each entry maps a local directory or file to a path inside the container.

<div editor-title="examples/.dstack.yml"> 

```yaml
type: task
name: trl-sft

files:
  - .:examples  # Maps the directory with `.dstack.yml` to `<working dir>/examples`
  - ~/.ssh/id_rsa:/root/.ssh/id_rsa  # Maps `~/.ssh/id_rsa` to `/root/.ssh/id_rs

python: 3.12

env:
  - HF_TOKEN
  - HF_HUB_ENABLE_HF_TRANSFER=1
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - | 
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  gpu: H100:1
```

</div>

If the local path is relative, it’s resolved relative to the configuration file.
If the container path is relative, it’s resolved relative to the [working directory](#working-directory).

The container path is optional. If not specified, it will be automatically calculated:

<!-- TODO: Add a more elevant example -->

<div editor-title="examples/.dstack.yml"> 

```yaml
type: task
name: trl-sft

files:
  - ../examples  # Maps the parent directory of `.dstack.yml` to `<working dir>/../examples`
  - ~/.cache/huggingface/token  # Maps `~/.cache/huggingface/token` to `/root/.cache/huggingface/token`

python: 3.12

env:
  - HF_TOKEN
  - HF_HUB_ENABLE_HF_TRANSFER=1
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - | 
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  gpu: H100:1
```

</div>

??? info "File size"
    Whether its a file or folder, each entry is limited to 2MB. To avoid exceeding this limit, make sure to exclude unnecessary files
    by listing it via `.gitignore` or `.dstackignore`.
    The 2MB upload limit can be increased by setting the `DSTACK_SERVER_CODE_UPLOAD_LIMIT` environment variable.

### Repos

Sometimes, you may want to clone an entire Git repo inside the container.

Imagine you have a Git repo (clonned locally) containing an `examples` subdirectory with a `.dstack.yml` file:

<!-- TODO: Add a more elevant example -->

<div editor-title="examples/.dstack.yml"> 

```yaml
type: task
name: trl-sft

repos:
  # Clones the repo from the parent directory (`examples/..`) to `<working dir>`
  - ..

python: 3.12

env:
  - HF_TOKEN
  - HF_HUB_ENABLE_HF_TRANSFER=1
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - | 
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  gpu: H100:1
```

</div>

When you run it, `dstack` clones the repo on the instance, applies your local changes, and mounts it—so the container matches your local repo.

The local path can be either relative to the configuration file or absolute.

??? info "Repo directory"
    By default, `dstack` clones the repo to the [working directory](#working-directory).

    You can override the repo directory using either a relative or an absolute path:

    <div editor-title="examples/.dstack.yml"> 

    ```yaml
    type: task
    name: trl-sft

    repos:
      # Clones the repo in the parent directory (`examples/..`) to `/my-repo`
      - ..:/my-repo

    python: 3.12

    env:
      - HF_TOKEN
      - HF_HUB_ENABLE_HF_TRANSFER=1
      - MODEL=Qwen/Qwen2.5-0.5B
      - DATASET=stanfordnlp/imdb

    commands:
      - uv pip install trl
      - | 
        trl sft \
          --model_name_or_path $MODEL --dataset_name $DATASET \
          --num_processes $DSTACK_GPUS_PER_NODE

    resources:
      gpu: H100:1
    ```

    </div>

    > If the repo directory is relative, it is resolved against [working directory](#working-directory).

    If the repo directory is not empty, the run will fail with a runner error.  
    To override this behavior, you can set `if_exists` to `skip`:

    ```yaml
    type: task
    name: trl-sft   
  
    repos:
      - local_path: ..
        path: /my-repo
        if_exists: skip
  
    python: 3.12

    env:
      - HF_TOKEN
      - HF_HUB_ENABLE_HF_TRANSFER=1
      - MODEL=Qwen/Qwen2.5-0.5B
      - DATASET=stanfordnlp/imdb

    commands:
      - uv pip install trl
      - | 
        trl sft \
          --model_name_or_path $MODEL --dataset_name $DATASET \
          --num_processes $DSTACK_GPUS_PER_NODE

    resources:
      gpu: H100:1
    ```

??? info "Repo size"
    The repo size is not limited. However, local changes are limited to 2MB. 
    To avoid exceeding this limit, exclude unnecessary files using `.gitignore` or `.dstackignore`.
    You can increase the 2MB limit by setting the `DSTACK_SERVER_CODE_UPLOAD_LIMIT` environment variable.

??? info "Repo URL"
    Sometimes you may want to clone a Git repo within the container without cloning it locally. In this case, simply provide a URL in `repos`:

    <!-- TODO: Add a more elevant example -->

    <div editor-title="examples/.dstack.yml"> 

    ```yaml
    type: task
    name: trl-sft    

    repos:
      # Clone the repo to `<working dir>`
      - https://github.com/dstackai/dstack

    python: 3.12

    env:
      - HF_TOKEN
      - HF_HUB_ENABLE_HF_TRANSFER=1
      - MODEL=Qwen/Qwen2.5-0.5B
      - DATASET=stanfordnlp/imdb

    commands:
      - uv pip install trl
      - | 
        trl sft \
          --model_name_or_path $MODEL --dataset_name $DATASET \
          --num_processes $DSTACK_GPUS_PER_NODE

    resources:
      gpu: H100:1
    ```

    </div>

??? info "Private repos"
    If a Git repo is private, `dstack` will automatically try to use your default Git credentials (from
    `~/.ssh/config` or `~/.config/gh/hosts.yml`).

    > If you want to use custom credentials, you can provide them with [`dstack init`](../reference/cli/dstack/init.md).

Currently, you can configure up to one repo per run configuration.

### Resources

When you specify a resource value like `cpu` or `memory`,
you can either use an exact value (e.g. `24GB`) or a 
range (e.g. `24GB..`, or `24GB..80GB`, or `..80GB`).

<div editor-title=".dstack.yml"> 

```yaml
type: task
name: trl-sft    

python: 3.12

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - | 
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE
  
resources:
  # 16 or more x86_64 cores
  cpu: 16..
  # 200GB or more RAM
  memory: 200GB..
  # 4 GPUs from 40GB to 80GB
  gpu: 40GB..80GB:4
  # Shared memory (required by multi-gpu)
  shm_size: 24GB
  # Disk size
  disk: 500GB
```

</div>

The `cpu` property lets you set the architecture (`x86` or `arm`) and core count — e.g., `x86:16` (16 x86 cores), `arm:8..` (at least 8 ARM cores). 
If the architecture is not set, `dstack` allows any architecture supported by the `image`, or `x86` if no `image` is set.
Since the default `dstack` image only supports `x86`, requesting `arm` requires setting `image` and is not compatible with `docker: true`.

The `gpu` property lets you specify vendor, model, memory, and count — e.g., `nvidia` (one NVIDIA GPU), `A100` (one A100), `A10G,A100` (either), `A100:80GB` (one 80GB A100), `A100:2` (two A100), `24GB..40GB:2` (two GPUs with 24–40GB), `A100:40GB:2` (two 40GB A100s). 

If vendor is omitted, `dstack` infers it from the model or defaults to `nvidia`.

<!-- ??? info "Google Cloud TPU"
    To use TPUs, specify its architecture via the `gpu` property.

    ```yaml
    type: task
    name: train    
    
    python: 3.12
    
    commands:
      - pip install -r requirements.txt
      - python train.py
    
    resources:
      gpu: v2-8
    ```

    Currently, only 8 TPU cores can be specified, supporting single TPU device workloads. Multi-TPU support is coming soon. -->

??? info "Shared memory"
    If you are using parallel communicating processes (e.g., dataloaders in PyTorch), you may need to configure 
    `shm_size`, e.g. set it to `24GB`.

> To inspect offers (hardware configurations) available through the fleets you are considering for the run,
> use [`dstack offer`](../reference/cli/dstack/offer.md#fleet-offers) with `--fleet NAME` (repeatable).


### Spot policy

By default, `dstack` uses on-demand instances. However, you can change that
via the [`spot_policy`](../reference/dstack.yml/task.md#spot_policy) property. It accepts `spot`, `on-demand`, and `auto`.

On `aws` and `nebius`, the price of a spot instance can change while it runs.
Set [`max_price`](../reference/dstack.yml/task.md#max_price) if you want to limit it: the instance is interrupted if its price grows above it.

### `dstack` inside `dstack`

Set `dstack` to `true` when a task needs to use the dstack CLI. dstack configures the server and
current project automatically. To run authenticated commands, pass `DSTACK_TOKEN` explicitly.

<div editor-title=".dstack.yml">

```yaml
type: task
image: dstackai/dstack
dstack: true
env:
  - DSTACK_TOKEN
commands:
  - dstack ps
```

</div>

> Besides inspecting runs, you can submit new runs with `dstack apply` and attach to them with `dstack attach`.

### Utilization policy

Sometimes it’s useful to track whether a task is fully utilizing all GPUs. While you can check this with
[`dstack metrics`](../reference/cli/dstack/metrics.md), `dstack` also lets you set a policy to auto-terminate the run if any GPU is underutilized.

Below is an example of a task that auto-terminate if any GPU stays below 10% utilization for 1 hour.

<!-- TODO: Add a relevant example -->

<div editor-title=".dstack.yml">

```yaml
type: task
name: trl-sft

python: 3.12

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - |
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  gpu: H100:8

utilization_policy:
  min_gpu_utilization: 10
  time_window: 1h
```

</div>

### Schedule

Specify `schedule` to start a task periodically at specific UTC times using the cron syntax:

<div editor-title=".dstack.yml">

```yaml
type: task
name: trl-sft

python: 3.12

env:
  - MODEL=Qwen/Qwen2.5-0.5B
  - DATASET=stanfordnlp/imdb

commands:
  - uv pip install trl
  - |
    trl sft \
      --model_name_or_path $MODEL --dataset_name $DATASET \
      --num_processes $DSTACK_GPUS_PER_NODE

resources:
  gpu: H100:8

schedule:
  cron: "15 23 * * *" # everyday at 23:15 UTC
```

</div>

??? info "Cron syntax"
    `dstack` supports [POSIX cron syntax](https://pubs.opengroup.org/onlinepubs/9699919799/utilities/crontab.html#tag_20_25_07). One exception is that days of the week are started from Monday instead of Sunday so `0` corresponds to Monday.
    
    The month and day of week fields accept abbreviated English month and weekday names (`jan–dec` and `mon–sun`) respectively.

    A cron expression consists of five fields:

    ```
    ┌───────────── minute (0-59)
    │ ┌───────────── hour (0-23)
    │ │ ┌───────────── day of the month (1-31)
    │ │ │ ┌───────────── month (1-12 or jan-dec)
    │ │ │ │ ┌───────────── day of the week (0-6 or mon-sun)
    │ │ │ │ │
    │ │ │ │ │
    │ │ │ │ │
    * * * * *
    ```

    The following operators can be used in any of the fields:

    | Operator | Description           | Example                                                                 |
    |----------|-----------------------|-------------------------------------------------------------------------|
    | `*`      | Any value             | `0 * * * *` runs every hour at minute 0                                 |
    | `,`      | Value list separator  | `15,45 10 * * *` runs at 10:15 and 10:45 every day.                     |
    | `-`      | Range of values       | `0 1-3 * * *` runs at 1:00, 2:00, and 3:00 every day.                   |
    | `/`      | Step values           | `*/10 8-10 * * *` runs every 10 minutes during the hours 8:00 to 10:59. |

--8<-- "docs/concepts/snippets/manage-fleets.ext"

!!! info "Reference"
    Tasks support many more configuration options,
    incl. [`backends`](../reference/dstack.yml/task.md#backends), 
    [`regions`](../reference/dstack.yml/task.md#regions), 
    [`max_price`](../reference/dstack.yml/task.md#max_price), and
    [`max_duration`](../reference/dstack.yml/task.md#max_duration), 
    among [others](../reference/dstack.yml/task.md).

--8<-- "docs/concepts/snippets/manage-runs.ext"

!!! info "What's next?"
    1. Read about [dev environments](dev-environments.md) and [services](services.md)
    2. Learn how to manage [fleets](fleets.md)
    3. Check the [Axolotl](../examples/training/axolotl.md) example
