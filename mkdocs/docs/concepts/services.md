---
title: Services
description: Deploying models and web apps as endpoints
---

# Services

Services allow you to deploy models as secure and scalable inference endpoints, with support for replica groups, routers, and PD disaggregation.

??? info "Prerequisites"
    Before running a service, make sure you’ve [installed](../installation.md) the server and CLI, and created a [fleet](fleets.md).

> To optimize model inference with an agent, it's recommended to use [presets](presets.md).

## Apply a configuration

First, define a service configuration as a YAML file in your project folder.
The filename must end with `.dstack.yml` (e.g. `.dstack.yml` or `dev.dstack.yml` are both acceptable).

=== "NVIDIA"

    <div editor-title=".dstack.yml">

    ```yaml
    type: service
    name: qwen4
    fleets: [my-fleet]

    image: lmsysorg/sglang:v1.0.1
    commands:
      - |
        sglang serve \
          --model-path Qwen/Qwen4-35B-A3B-FP8 \
          --trust-remote-code \
          --host 0.0.0.0 \
          --port 30000 \
          --reasoning-parser auto \
          --tool-call-parser auto

    port: 30000
    model: Qwen/Qwen4-35B-A3B-FP8

    volumes:
      # Optional instance volume for model and runtime caches
      - instance_path: /root/.cache
        path: /root/.cache
        optional: true

    # Number of replicas, or a range to enable scaling
    replicas: 1

    resources:
      shm_size: 16GB
      disk: 200GB..
      gpu: RTXPRO6000:1
    ```

    </div>

=== "AMD"

    <div editor-title=".dstack.yml">

    ```yaml
    type: service
    name: qwen4
    fleets: [my-fleet]

    image: lmsysorg/sglang-rocm:v1.0.1-rocm720-mi30x

    commands:
      - |
        sglang serve \
          --model-path Qwen/Qwen4-35B-A3B-FP8 \
          --trust-remote-code \
          --host 0.0.0.0 \
          --port 30000 \
          --reasoning-parser auto \
          --tool-call-parser auto

    port: 30000
    model: Qwen/Qwen4-35B-A3B-FP8

    volumes:
      # Optional instance volume for model and runtime caches
      - instance_path: /root/.cache
        path: /root/.cache
        optional: true

    # Number of replicas, or a range to enable scaling
    replicas: 1

    resources:
      shm_size: 16GB
      disk: 250GB..
      gpu: MI300X:1
    ```

    </div>

    The first startup on MI300X can take longer while SGLang compiles ROCm
    kernels.

> Explicitly specify the fleets to consider for the run, either with `fleets` in the configuration
> or `--fleet` in `dstack apply` (see [Fleets](#fleets)).

<span id="replicas"></span>
<span id="replicas-and-scaling"></span>
!!! info "Replicas"
    [`replicas`](../reference/dstack.yml/service.md#replicas) can be a number or, if you use a [gateway](#gateway), a range to enable [scaling](#scaling). If omitted, it defaults to `1`.

To run a service, pass the configuration to [`dstack apply`](../reference/cli/dstack/apply.md):

<div class="termy">

```shell
$ dstack apply -f .dstack.yml

Submit the run qwen4? [y/n]: y

Provisioning...
---> 100%

Service is published at:
  http://localhost:3000/proxy/services/main/qwen4/
Model Qwen/Qwen4-35B-A3B-FP8 is published at:
  http://localhost:3000/proxy/services/main/qwen4/v1
```

</div>

`dstack apply` automatically provisions instances and runs the service.

If you do not have a [gateway](gateways.md) created, the service endpoint will be accessible at
`<dstack server URL>/proxy/services/<project name>/<run name>/`.

<div class="termy">

```shell
$ curl http://localhost:3000/proxy/services/main/qwen4/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -H 'Authorization: Bearer &lt;user token&gt;' \
    -d '{
        "model": "Qwen/Qwen4-35B-A3B-FP8",
        "messages": [
            {
                "role": "user",
                "content": "Compose a poem that explains the concept of recursion in programming."
            }
        ]
    }'
```

</div>

The request and response format depends on the serving framework used by the
service. Even for OpenAI-compatible endpoints, the format may vary slightly
across frameworks.

??? info "Authorization"
    If [authorization](#authorization) is not disabled, the service endpoint requires the `Authorization` header with `Bearer <user token>`.

## Replica groups

A service can define multiple replica groups. Each group has its own `replicas` count (or range),
`resources`, `commands`, and `scaling` rules.

With replica groups, you can define an inference service with separate router and worker
groups: the router can have CPU-only `resources` and different `commands` than the workers, since
both are set per group.

### Router

Router sits in front of inference backend workers and decides
which worker serves each request based on routing policy.

> With the `smg` router, you can use SGLang and vLLM workers. With the `dynamo` router, you can use SGLang, vLLM, TensorRT-LLM, and TokenSpeed workers.

Below are examples for running `Qwen/Qwen3.8-Flash-Next` with SMG and `Qwen/Qwen3.8-Flash-Next-FP8` with Dynamo on `H200`:

=== "SMG"

    <div editor-title="service.dstack.yml">

    ```yaml
    type: service
    name: qwen38-flash-next

    env:
      - HF_TOKEN
      - MODEL_ID=Qwen/Qwen3.8-Flash-Next

    groups:
      - replicas: 1
        python: 3.12
        commands:
          - pip install smg==1.17.1
          - |
            smg launch \
              --host 0.0.0.0 \
              --port 8000 \
              --policy cache_aware
        resources:
          cpu: 4
        router:
          type: smg

      - replicas: 2
        image: lmsysorg/sglang:v1.0.1
        commands:
          - |
            exec python -m sglang.launch_server \
              --model-path $MODEL_ID \
              --tp $DSTACK_GPUS_NUM \
              --ep $DSTACK_GPUS_NUM \
              --mem-fraction-static 0.85 \
              --chunked-prefill-size 8192 \
              --linear-attn-prefill-backend flashinfer \
              --linear-attn-decode-backend flashinfer \
              --mamba-ssm-dtype bfloat16 \
              --reasoning-parser auto \
              --host 0.0.0.0 \
              --port 8000
        stop_commands: kill -TERM $DSTACK_JOB_PID
        stop_duration: 1m
        resources:
          gpu: H200:4
          disk: 500GB..

    port: 8000
    model: Qwen/Qwen3.8-Flash-Next

    probes:
      - type: http
        url: /health
        interval: 15s
    ```

    </div>

=== "Dynamo"

    <div editor-title="service.dstack.yml">

    ```yaml
    type: service
    name: qwen38-flash-next-dynamo

    env:
      - HF_TOKEN
      - MODEL_ID=Qwen/Qwen3.8-Flash-Next-FP8

    groups:
      # The frontend and the workers discover each other via etcd
      - name: etcd
        replicas: 1
        commands:
          - |
            curl -fsSL https://github.com/etcd-io/etcd/releases/download/v3.5.33/etcd-v3.5.33-linux-amd64.tar.gz \
              | tar -xz -C /usr/local/bin --strip-components=1 etcd-v3.5.33-linux-amd64/etcd
          - |
            etcd \
              --data-dir /tmp/etcd \
              --listen-client-urls http://0.0.0.0:2379 \
              --advertise-client-urls http://$DSTACK_MASTER_NODE_IP:2379
        resources:
          cpu: 2

      - name: frontend
        replicas: 1
        # The vLLM image provides vLLM's Qwen tool call and reasoning parsers
        image: nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0
        commands:
          - export ETCD_ENDPOINTS=http://${{ groups[0].replicas[0].IP_ADDRESS }}:2379
          - |
            python3 -m dynamo.frontend \
              --http-port 8000 \
              --router-mode kv \
              --dyn-chat-processor vllm \
              --enable-auto-tool-choice \
              --tool-call-parser qwen3_coder \
              --reasoning-parser qwen3
        router:
          type: dynamo
        resources:
          cpu: 4

      - name: worker
        replicas: 2
        image: nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0
        commands:
          - export ETCD_ENDPOINTS=http://${{ groups[0].replicas[0].IP_ADDRESS }}:2379
          # vLLM binds the KV events endpoint only if it's a wildcard address, otherwise it connects
          - |
            exec python3 -m dynamo.vllm \
              --model $MODEL_ID \
              --tensor-parallel-size $DSTACK_GPUS_NUM \
              --enable-expert-parallel \
              --moe-backend triton \
              --gpu-memory-utilization 0.85 \
              --kv-cache-dtype fp8 \
              --attention-config.indexer_kv_dtype fp8 \
              --kv-events-config '{"publisher":"zmq","topic":"kv-events","endpoint":"tcp://*:20080","enable_kv_cache_events":true}'
        stop_commands: kill -TERM $DSTACK_JOB_PID
        stop_duration: 1m
        worker: true
        resources:
          gpu: H200:4
          disk: 300GB..

    port: 8000
    model: Qwen/Qwen3.8-Flash-Next-FP8

    # Resubmit a failed replica, such as etcd, instead of failing the whole run
    retry:
      on_events: [error, interruption]
    ```

    </div>

Worker groups set `stop_commands` and `stop_duration`, so that workers stop gracefully, for example, when a [rolling deployment](#rolling-deployment) replaces them. See [Stop commands](#stop-commands).

??? info "No CPU-node fleets"
    When your fleet does not have a dedicated CPU-only node to host a standalone router, you can co-locate the router with
    a worker in a GPU replica group. If you are using the SMG router and the router and a worker are in the same replica
    group, that worker must be registered with the router manually using `--worker-urls`. To register the worker manually,
    pass its URL when launching the router:

    ```yaml
    groups:
      - replicas: 1
        image: lmsysorg/sglang:v1.0.1
        commands:
          - pip install smg==1.17.1
          # Worker
          - |
            python -m sglang.launch_server \
              --model-path $MODEL_ID \
              --host 0.0.0.0 \
              --port 30000 &
          # Router
          - |
            smg launch \
              --worker-urls http://localhost:30000 \
              --host 0.0.0.0 \
              --port 8000
        router:
          type: smg

      - replicas: 2
        # ...

    port: 8000
    ```

??? info "SMG workers"
    With the SMG router, `dstack` registers replicas of the other groups with every router replica as workers, and unregisters them once they stop.
    A worker replica is ready only once every router replica routes requests to it, so a [rolling deployment](#rolling-deployment) stops an old worker only after the router routes requests to its replacement.

    If some groups don't run workers, for example a cache, set `worker: true` on the groups that do. `dstack` then registers only these groups:

    ```yaml
    groups:
      - name: router
        router:
          type: smg
        # ...

      - name: worker
        worker: true
        # ...

      - name: cache
        # ...
    ```

    A rolling deployment cannot change whether an existing group is a worker. Note that setting `worker` on any group, including a new one, makes the groups that don't set it non-workers.

??? info "Dynamo workers"
    With the Dynamo router, set `worker: true` on the groups that run workers. A worker replica is then ready only once every router replica routes requests to it, so a [rolling deployment](#rolling-deployment) stops an old worker only after the router routes requests to its replacement. This requires Dynamo 1.7.0 or later. With earlier versions, a worker replica is ready once every router replica discovers it.

    ```yaml
    groups:
      - name: etcd
        # ...

      - name: frontend
        router:
          type: dynamo
        # ...

      - name: worker
        worker: true
        # ...
    ```

    To match router workers to replicas, `dstack` reads the worker ID from the metrics of the Dynamo system server, so it sets `DYN_SYSTEM_PORT` to the service `port` in worker groups. Dynamo rejects system ports above 32767, so the service `port` must be 32767 or lower.

    If a new worker's model configuration differs from that of the current workers, for example, in `--max-model-len`, the router routes requests to it only once all current workers are gone. `dstack` considers such a worker ready right away, so that the rolling deployment can replace the current workers, and reports it with an event. Until the last current worker stops, only the current workers serve requests. Once it stops, requests fail until the router switches to the new workers. The router switches once the worker has shut down, which Dynamo delays by a grace period, 5 seconds by default. If the worker exits without shutting down, for example, because it is killed after [`stop_duration`](../reference/dstack.yml/service.md#stop_duration), its model configuration stays registered until its lease expires, up to 30 seconds later. A vLLM worker that gets `SIGINT` can also exit that way during the grace period, because `SIGINT` stops its engine process too. [`stop_commands`](#stop-commands) that send `SIGTERM` to the worker alone, as in the example above, avoid that. To make the switch almost immediate, add `export DYN_GRACEFUL_SHUTDOWN_GRACE_PERIOD_SECS=0` to the `commands` of worker groups. Each worker group, such as prefill or decode workers, switches separately, so with several groups requests can fail for longer, until the last group switches.

    A rolling deployment can set `worker` on an existing group, but cannot unset it.

[`groups`](../reference/dstack.yml/service.md#groups) and top-level [`replicas`](../reference/dstack.yml/service.md#replicas) are mutually exclusive. If `groups` is set, top-level `resources` is ignored. Set `resources` in each group.

> Properties such as `regions`, `port`, `env` and some other cannot be configured per replica group. This support is coming soon.

??? info "Internal replica IPs"
    Commands in any group can reference the internal IP address of any replica in the run via
    `${{ groups[i].replicas[j].IP_ADDRESS }}`, where `i` is the index of the group in `groups` and `j` is
    the index of the replica within that group.

    > Only replicas guaranteed at start can be referenced:
    >
    > - `replicas: 2` → replica indexes `0` and `1` can be referenced
    > - `replicas: 1..4` → replica index `0` can be referenced
    > - `replicas: 0..4` → no replica indexes can be referenced

### PD disaggregation

<!-- NOTE: this section is referenced from pre-0.21.0 CLIs. Prefer to keep the URL unchanged -->

Since 0.20.17, `dstack` supports serving a model using Prefill-Decode disaggregation. To use it, configure three [replica groups](#replica-groups): one for the router, one for prefill workers, and one for decode workers.

`dstack` integrates with two routers for PD disaggregation: [Shepherd Model Gateway (SMG)](https://docs.sglang.io/advanced_features/sgl_model_gateway.html) and [NVIDIA Dynamo](https://github.com/ai-dynamo/dynamo).

#### NVIDIA

Below are examples for running `Qwen/Qwen4-35B-A3B-FP8` with SMG and `Qwen/Qwen3.8-Flash-Next-FP8` with Dynamo on `H200`:

=== "SMG"

    <div editor-title="pd.dstack.yml">

    ```yaml
    type: service
    name: prefill-decode

    env:
      - HF_TOKEN
      - MODEL_ID=Qwen/Qwen4-35B-A3B-FP8

    groups:
      - replicas: 1
        python: 3.12
        commands:
          - pip install smg==1.17.1
          - |
            smg launch \
              --host 0.0.0.0 \
              --port 8000 \
              --pd-disaggregation \
              --prefill-policy cache_aware
        resources:
          cpu: 4
        router:
          type: smg

      - replicas: 4
        image: lmsysorg/sglang:v1.0.1
        commands:
          - |
            exec python -m sglang.launch_server \
              --model-path $MODEL_ID \
              --trust-remote-code \
              --disaggregation-mode prefill \
              --disaggregation-transfer-backend nixl \
              --host 0.0.0.0 \
              --port 8000 \
              --disaggregation-bootstrap-port 8998
        stop_commands: kill -TERM $DSTACK_JOB_PID
        stop_duration: 1m
        resources:
          gpu: H200
          disk: 200GB..

      - replicas: 8
        image: lmsysorg/sglang:v1.0.1
        commands:
          - |
            exec python -m sglang.launch_server \
              --model-path $MODEL_ID \
              --trust-remote-code \
              --disaggregation-mode decode \
              --disaggregation-transfer-backend nixl \
              --host 0.0.0.0 \
              --port 8000
        stop_commands: kill -TERM $DSTACK_JOB_PID
        stop_duration: 1m
        resources:
          gpu: H200
          disk: 200GB..

    port: 8000
    model: Qwen/Qwen4-35B-A3B-FP8
    ```

    </div>

    > SMG workers connect to the router over HTTP or gRPC. The example above uses HTTP. SGLang workers support both modes; vLLM workers support gRPC only.

    ??? info "gRPC mode"
        Over gRPC, workers run from SMG images that bundle a specific backend version (SGLang or vLLM), and `smg launch` needs `--enable-igw` and `--model-path` so the router can register the workers. Below is an example with vLLM workers running `Qwen/Qwen3.8-Flash-Next-FP8`:

        <div editor-title="pd-grpc.dstack.yml">

        ```yaml
        type: service
        name: prefill-decode

        env:
          - HF_TOKEN
          - MODEL_ID=Qwen/Qwen3.8-Flash-Next-FP8

        groups:
          - replicas: 1
            python: 3.12
            commands:
              - pip install smg==1.17.1
              - |
                smg launch \
                  --pd-disaggregation \
                  --model-path $MODEL_ID \
                  --enable-igw \
                  --host 0.0.0.0 \
                  --port 8000 \
                  --prefill-policy cache_aware
            resources:
              cpu: 4
            router:
              type: smg

          - replicas: 4
            image: ghcr.io/smg-project/smg:1.17.1-vllm-v0.35.0
            commands:
              - export VLLM_NIXL_SIDE_CHANNEL_HOST=$DSTACK_MASTER_NODE_IP
              - |
                exec python3 -m vllm.entrypoints.grpc_server \
                  --model $MODEL_ID \
                  --host 0.0.0.0 \
                  --port 8000 \
                  --shutdown-timeout 45 \
                  --tensor-parallel-size $DSTACK_GPUS_NUM \
                  --enable-expert-parallel \
                  --moe-backend triton \
                  --gpu-memory-utilization 0.85 \
                  --kv-cache-dtype fp8 \
                  --attention-config.indexer_kv_dtype fp8 \
                  --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_producer"}'
            stop_commands: kill -TERM $DSTACK_JOB_PID
            stop_duration: 1m
            resources:
              gpu: H200:4
              disk: 300GB..

          - replicas: 8
            image: ghcr.io/smg-project/smg:1.17.1-vllm-v0.35.0
            commands:
              - export VLLM_NIXL_SIDE_CHANNEL_HOST=$DSTACK_MASTER_NODE_IP
              - |
                exec python3 -m vllm.entrypoints.grpc_server \
                  --model $MODEL_ID \
                  --host 0.0.0.0 \
                  --port 8000 \
                  --shutdown-timeout 45 \
                  --tensor-parallel-size $DSTACK_GPUS_NUM \
                  --enable-expert-parallel \
                  --moe-backend triton \
                  --gpu-memory-utilization 0.85 \
                  --kv-cache-dtype fp8 \
                  --attention-config.indexer_kv_dtype fp8 \
                  --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_consumer"}'
            stop_commands: kill -TERM $DSTACK_JOB_PID
            stop_duration: 1m
            resources:
              gpu: H200:4
              disk: 300GB..

        port: 8000
        model: Qwen/Qwen3.8-Flash-Next-FP8
        ```

        </div>

        Use the same SMG version for the router and the worker images: the worker image bundles the SMG gRPC servicer, which must return the KV transfer parameters that the router relays from prefill to decode.

        > To use the [Mooncake Transfer](https://github.com/kvcache-ai/Mooncake) backend, set `"kv_connector": "MooncakeConnector"` in `--kv-transfer-config`.

=== "Dynamo"

    <div editor-title="pd.dstack.yml">

    ```yaml
    type: service
    name: dynamo-pd

    env:
      - HF_TOKEN
      - MODEL_ID=Qwen/Qwen3.8-Flash-Next-FP8

    groups:
      # The frontend and the workers discover each other via etcd
      - name: etcd
        replicas: 1
        commands:
          - |
            curl -fsSL https://github.com/etcd-io/etcd/releases/download/v3.5.33/etcd-v3.5.33-linux-amd64.tar.gz \
              | tar -xz -C /usr/local/bin --strip-components=1 etcd-v3.5.33-linux-amd64/etcd
          - |
            etcd \
              --data-dir /tmp/etcd \
              --listen-client-urls http://0.0.0.0:2379 \
              --advertise-client-urls http://$DSTACK_MASTER_NODE_IP:2379
        resources:
          cpu: 2

      - name: frontend
        replicas: 1
        # The vLLM image provides vLLM's Qwen tool call and reasoning parsers
        image: nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0
        commands:
          - export ETCD_ENDPOINTS=http://${{ groups[0].replicas[0].IP_ADDRESS }}:2379
          - |
            python3 -m dynamo.frontend \
              --http-port 8000 \
              --router-mode kv \
              --dyn-chat-processor vllm \
              --enable-auto-tool-choice \
              --tool-call-parser qwen3_coder \
              --reasoning-parser qwen3
        router:
          type: dynamo
        resources:
          cpu: 4

      # Only prefill workers publish KV events, as Dynamo's decode routing ignores prefix overlap
      - name: prefill-worker
        replicas: 4
        image: nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0
        commands:
          - export ETCD_ENDPOINTS=http://${{ groups[0].replicas[0].IP_ADDRESS }}:2379
          - export VLLM_NIXL_SIDE_CHANNEL_HOST=$DSTACK_MASTER_NODE_IP
          # vLLM binds the KV events endpoint only if it's a wildcard address, otherwise it connects
          - |
            exec python3 -m dynamo.vllm \
              --model $MODEL_ID \
              --tensor-parallel-size $DSTACK_GPUS_NUM \
              --enable-expert-parallel \
              --moe-backend triton \
              --gpu-memory-utilization 0.85 \
              --kv-cache-dtype fp8 \
              --attention-config.indexer_kv_dtype fp8 \
              --disaggregation-mode prefill \
              --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_producer"}' \
              --kv-events-config '{"publisher":"zmq","topic":"kv-events","endpoint":"tcp://*:20080","enable_kv_cache_events":true}'
        stop_commands: kill -TERM $DSTACK_JOB_PID
        stop_duration: 1m
        worker: true
        resources:
          gpu: H200:4
          disk: 300GB..

      - name: decode-worker
        replicas: 8
        image: nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0
        commands:
          - export ETCD_ENDPOINTS=http://${{ groups[0].replicas[0].IP_ADDRESS }}:2379
          - export VLLM_NIXL_SIDE_CHANNEL_HOST=$DSTACK_MASTER_NODE_IP
          - |
            exec python3 -m dynamo.vllm \
              --model $MODEL_ID \
              --tensor-parallel-size $DSTACK_GPUS_NUM \
              --enable-expert-parallel \
              --moe-backend triton \
              --gpu-memory-utilization 0.85 \
              --kv-cache-dtype fp8 \
              --attention-config.indexer_kv_dtype fp8 \
              --disaggregation-mode decode \
              --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_consumer"}'
        stop_commands: kill -TERM $DSTACK_JOB_PID
        stop_duration: 1m
        worker: true
        resources:
          gpu: H200:4
          disk: 300GB..

    port: 8000
    model: Qwen/Qwen3.8-Flash-Next-FP8

    # Resubmit a failed replica, such as etcd, instead of failing the whole run
    retry:
      on_events: [error, interruption]
    ```

    </div>

    > With the `dynamo` router, you can use SGLang, vLLM, TensorRT-LLM, and TokenSpeed prefill and decode workers.

??? info "vLLM workers"
    `VLLM_NIXL_SIDE_CHANNEL_HOST` sets the address of the NIXL handshake listener, which the prefill worker also passes to the decode worker. It defaults to `localhost`, in which case the decode worker connects to itself instead of the prefill worker. `DSTACK_MASTER_NODE_IP` is the internal IP of the replica's instance.

#### AMD

The example below deploys `Qwen/Qwen4-35B-A3B-FP8` on a multi-node cluster with AMD MI300X GPUs:

<div editor-title="amd-pd.dstack.yml">

```yaml
type: service
name: amd-sglang-pd-service

privileged: true

env:
  - MODEL_ID=Qwen/Qwen4-35B-A3B-FP8
  - HF_TOKEN
  - SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT=600
  - SGLANG_DISAGGREGATION_WAITING_TIMEOUT=600
  - RDMA_DEVICES=bnxt_re0,bnxt_re1,bnxt_re2,bnxt_re3,bnxt_re4,bnxt_re5,bnxt_re6,bnxt_re7

groups:
  - replicas: 1
    python: 3.12
    commands:
      - pip install smg==1.17.1
      - |
        smg launch \
          --pd-disaggregation \
          --host 0.0.0.0 \
          --port 30000
    resources:
      cpu: 4..
    router:
      type: smg

  - replicas: 2
    image: lmsysorg/sglang-rocm:v1.0.1-rocm720-mi30x
    commands:
      - |
        exec python3 -m sglang.launch_server \
          --model $MODEL_ID \
          --disaggregation-mode prefill \
          --disaggregation-transfer-backend mooncake \
          --host 0.0.0.0 \
          --port 30000 \
          --trust-remote-code \
          --disaggregation-ib-device $RDMA_DEVICES \
          --disaggregation-bootstrap-port 8998
    stop_commands: kill -TERM $DSTACK_JOB_PID
    stop_duration: 1m
    resources:
      gpu: MI300X
      disk: 250GB..

  - replicas: 4
    image: lmsysorg/sglang-rocm:v1.0.1-rocm720-mi30x
    commands:
      - |
        exec python3 -m sglang.launch_server \
          --model $MODEL_ID \
          --disaggregation-mode decode \
          --disaggregation-transfer-backend mooncake \
          --host 0.0.0.0 \
          --port 30000 \
          --trust-remote-code \
          --disaggregation-ib-device $RDMA_DEVICES
    stop_commands: kill -TERM $DSTACK_JOB_PID
    stop_duration: 1m
    resources:
      gpu: MI300X
      disk: 250GB..

port: 30000
model: Qwen/Qwen4-35B-A3B-FP8

volumes:
  - /usr/lib64/libibverbs/libbnxt_re-rdmav34.so:/usr/lib/x86_64-linux-gnu/libibverbs/libbnxt_re-rdmav34.so
```

</div>

!!! info "RoCE library"
    Mooncake uses the RDMA/RoCE interconnect for KV Cache transfer. To use the RDMA/RoCE interconnect on Broadcom `bnxt_re` devices, Mooncake requires the Broadcom-specific userspace provider library `libbnxt_re-rdmav34.so` to be available inside the container at `/usr/lib/x86_64-linux-gnu/libibverbs/libbnxt_re-rdmav34.so`. We make this library available by mounting the host provider library from `/usr/lib64/libibverbs/libbnxt_re-rdmav34.so`.



!!! info "Cluster"
    PD disaggregation requires the service to run in a fleet with `placement` set to `cluster`, because the replicas require an interconnect between instances.

    While the prefill and decode replicas run on GPUs, the router replica requires a CPU instance in the same cluster.

    For production, use instances with RDMA (InfiniBand or RoCE). Without RDMA, NIXL transfers the KV cache over TCP, which works but may be slower than recomputing the prompt on the decode worker.

??? info "Instances without RDMA"
    If an instance has both a private and a public network interface and no RDMA, UCX (the default NIXL transport) may advertise the public address, which may be unreachable from other instances. In this case, restrict UCX to the interface that has the instance's internal IP by adding the following command before starting the worker:

    ```yaml
    - |
      export UCX_NET_DEVICES=$(python3 -c '
      import os, psutil
      ip = os.environ["DSTACK_MASTER_NODE_IP"]
      ifaces = psutil.net_if_addrs().items()
      print(next(name for name, addrs in ifaces if any(a.address == ip for a in addrs)))
      ')
    ```

    Don't use this on instances with RDMA, as it prevents UCX from using RDMA devices.

## Gateway

Here are cases where a service may need a [gateway](gateways.md):

* To use [auto-scaling](#scaling) or [rate limits](#rate-limits)
* To enable HTTPS for the endpoint and map it to your domain
* To [export](exports.md#export-models) models to other projects or [meter tokens](gateways.md#meter-tokens)
* If your service requires WebSockets
* If your service cannot work with a [path prefix](#path-prefix)

<!-- Note, if you're using [dstack Sky](https://sky.dstack.ai),
a gateway is already pre-configured for you. -->

If you want `dstack` to explicitly validate that a gateway is used, you can set the [`gateway`](../reference/dstack.yml/service.md#_gateway) property in the service configuration to `true`. In this case, `dstack` will raise an error during `dstack apply` if a default gateway is not created.

You can also set the `gateway` property to the name of a specific gateway, if required.

If you have a [gateway](gateways.md) created, the service endpoint will be accessible at `https://<run name>.<gateway domain>/`:

<div class="termy">

```shell
$ curl https://qwen4.example.com/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -H 'Authorization: Bearer &lt;user token&gt;' \
    -d '{
        "model": "Qwen/Qwen4-35B-A3B-FP8",
        "messages": [
            {
                "role": "user",
                "content": "Compose a poem that explains the concept of recursion in programming."
            }
        ]
    }'
```

</div>

## Configuration options

### Commands

`commands` can be a list or a single string. List items run one after another, and if one fails, the rest don't run.

Within a multi-line string, a failing line doesn't stop the lines after it. To stop at the first failure, start the string with `set -e`:

<div editor-title=".dstack.yml">

```yaml
type: service
name: my-service

python: 3.12

commands: |
  set -e
  uv pip install -r requirements.txt
  python app.py

port: 8000
```

</div>

The same applies to multi-line list items.

??? info "Entrypoint"
    If `entrypoint` is set, `commands` are passed to it as arguments, one per list item. A single string is passed as one argument and is not split on spaces.

### Stop commands

When a replica is stopped, its processes get `SIGINT`. To stop it another way, set `stop_commands`. They run instead of sending `SIGINT`, with the same shell, user, and environment variables as `commands`, plus `DSTACK_JOB_PID`, the PID of the process that runs `commands`.

<div editor-title=".dstack.yml">

```yaml
type: service
name: my-service

python: 3.12

commands:
  - uv pip install -r requirements.txt
  - exec python app.py
stop_commands: kill -TERM $DSTACK_JOB_PID

port: 8000
```

</div>

`commands` run in a shell, so `DSTACK_JOB_PID` is the PID of that shell. `exec` replaces the shell with the last command, so that `DSTACK_JOB_PID` is the PID of the app.

If `stop_commands` fail, the processes get `SIGINT` after all. Processes still running after [`stop_duration`](../reference/dstack.yml/service.md#stop_duration) get `SIGKILL`, and so do `stop_commands` that are still running. Variables that `commands` set with `export` are not visible to `stop_commands`.

With [replica groups](#replica-groups), set `stop_commands` in each group. A group can also set its own `stop_duration`, which takes precedence over the top-level one.

??? info "Inference engines"
    `SIGINT` reaches every process that `commands` start, so an engine's child processes may stop before the engine lets requests in progress finish. For example, with tensor parallelism, vLLM's GPU worker processes exit right away. Engines expect `SIGTERM` sent to their main process only, as Kubernetes does. To stop an engine this way, start it with `exec` and set `stop_commands: kill -TERM $DSTACK_JOB_PID`, as the [router](#router) examples do. On `SIGTERM`:

    * SGLang waits for the requests in progress to finish.
    * vLLM waits for the requests in progress for up to `--shutdown-timeout` seconds, `0` by default.
    * Dynamo workers unregister from the router right away and shut down after a grace period, `DYN_GRACEFUL_SHUTDOWN_GRACE_PERIOD_SECS`, 5 seconds by default.

    Set `stop_duration` to cover that and the engine's own shutdown, with 5 seconds to spare: processes still running 5 seconds before `stop_duration` ends get `SIGHUP`, which stops most engines.

### Environment variables

<div editor-title=".dstack.yml">

```yaml
type: service
name: qwen38-service

python: 3.12

env:
  - HF_TOKEN
  - MODEL=Qwen/Qwen3.8-27B-FP8
commands:
  - uv pip install vllm==0.35.0
  - |
    vllm serve $MODEL \
      --port 8000
port: 8000

resources:
  gpu: RTXPRO6000
```

</div>

> If you don't assign a value to an environment variable (see `HF_TOKEN` above),
`dstack` will require the value to be passed via the CLI or set in the current process.

??? info "System environment variables"
    The following environment variables are available in any run by default:

    | Name                    | Description                                      |
    |-------------------------|--------------------------------------------------|
    | `DSTACK_RUN_NAME`       | The name of the run                              |
    | `DSTACK_REPO_ID`        | The ID of the repo                               |
    | `DSTACK_GPUS_NUM`       | The total number of GPUs in the run              |
    | `DSTACK_WORKING_DIR`    | The working directory of the run                 |
    | `DSTACK_REPO_DIR`       | The directory where the repo is mounted (if any) |

<!-- TODO: Ellaborate on using environment variables in `registry_auth` -->

### Probes

Configure one or more HTTP probes to periodically check the health of the service.

<div editor-title="service.dstack.yml">

```yaml
type: service
name: my-service
port: 80
image: my-app:1.0
probes:
- type: http
  url: /health
  interval: 15s
```

</div>

You can track probe statuses in `dstack ps --verbose`.

<div class="termy">

```shell
$ dstack ps --verbose

 NAME                            BACKEND          STATUS   PROBES  SUBMITTED
 my-service deployment=1                          running          11 mins ago
   replica=0 job=0 deployment=0  aws (us-west-2)  running  ✓       11 mins ago
   replica=1 job=0 deployment=1  aws (us-west-2)  running  ×       1 min ago
```

</div>

??? info "Status"
    The following symbols are used for probe statuses:

    - `×` &mdash; the last probe execution failed.
    - `~` &mdash; the last probe execution succeeded, but the [`ready_after`](../reference/dstack.yml/service.md#ready_after) threshold is not yet reached.
    - `✓` &mdash; the last `ready_after` probe executions succeeded.

    If multiple probes are configured for the service, their statuses are displayed in the order in which the probes appear in the configuration.

Probes are executed for each service replica while the replica is `running`. A probe execution is considered successful if the replica responds with a `2xx` status code. A replica starts receiving requests only after each of its probes succeeds [`ready_after`](../reference/dstack.yml/service.md#ready_after) times in a row. After that, probe statuses do not affect how `dstack` handles the replica, except during [rolling deployments](#rolling-deployment).

??? info "HTTP request configuration"
    You can configure the HTTP request method, headers, and other properties. To include secret values in probe requests, use environment variable interpolation, which is enabled for the `url`, `headers[i].value`, and `body` properties.

    <div editor-title="service.dstack.yml">

    ```yaml
    type: service
    name: my-service
    port: 80
    image: my-app:1.0
    env:
    - PROBES_API_KEY
    probes:
    - type: http
      method: post
      url: /check-health
      headers:
      - name: X-API-Key
        value: ${{ env.PROBES_API_KEY }}
      - name: Content-Type
        value: application/json
      body: '{"level": 2}'
      timeout: 20s
    ```

    </div>

??? info "Model"
    If you set the [`model`](#model) property but don't explicitly configure `probes`,
    `dstack` automatically configures a default probe that tests the model using the `/v1/chat/completions` API.
    To disable probes entirely when `model` is set, explicitly set `probes` to an empty list.

See the [reference](../reference/dstack.yml/service.md#probes) for more probe configuration options.

### Model

If the service runs a model with an OpenAI-compatible interface, you can set the [`model`](#model) property to make the model accessible through `dstack`'s chat UI on the `Models` page.
In this case, `dstack` will use the service's `/v1/chat/completions` service.

If you have a [gateway](gateways.md) created, the model is also accessible at the project's OpenAI-compatible model endpoint, `https://gateway.<gateway domain>/<project name>`, with a `dstack` user token as the API key.

??? info "Limitations"
    The model endpoint supports only `/models` and `/chat/completions`, and requests of up to 64MB.
    For other routes, use the service endpoint.

When `model` is set, `dstack` automatically configures [`probes`](#probes) to verify model health.
To customize or disable this, set `probes` explicitly.

> The `model` property is optional. Services can run any kind of web application.

### Scaling

To scale a service automatically, set [`replicas`](#replicas) to a range and configure
[`scaling`](../reference/dstack.yml/service.md#scaling). `dstack` then adjusts the number of
replicas within that range based on the load.

<div editor-title="service.dstack.yml">

```yaml
type: service
image: my-app:1.0
port: 80

replicas: 1..4
scaling:
  metric: rps
  target: 3
```

</div>

[`metric`](../reference/dstack.yml/service.md#metric) currently supports only `rps` (requests per
second). `target` is the RPS a single replica should handle, so with `target: 3`, a load of 12 RPS
scales the service to 4 replicas.

Setting the minimum number of replicas to `0` allows the service to scale down to zero when there are no requests.

When scaling down, `dstack` stops replicas gracefully, the same way as in a [rolling deployment](#rolling-deployment).

Each [replica group](#replica-groups) can set its own `replicas` range and `scaling` rules, so
the router and worker groups scale independently.

> The `scaling` property requires creating a [gateway](gateways.md).

### Rate limits

If you have a [gateway](gateways.md), you can configure rate limits for your service
using the [`rate_limits`](../reference/dstack.yml/service.md#rate_limits) property.

<div editor-title="service.dstack.yml">

```yaml
type: service
image: my-app:1.0
port: 80

rate_limits:
# For /api/auth/* - 1 request per second, no bursts
- prefix: /api/auth/
  rps: 1
# For other URLs - 4 requests per second + bursts of up to 9 requests
- rps: 4
  burst: 9
```

</div>

The rps limit sets the max requests per second, tracked in milliseconds (e.g., `rps: 4` means 1 request every 250 ms). Use `burst` to allow short spikes while keeping the average within `rps`.

Limits apply to the whole service (all replicas) and per client (by IP). Clients exceeding the limit get a 429 error.

Requests to the project's [model endpoint](#model) are not limited per client.

??? info "Partitioning key"
    Instead of partitioning requests by client IP address,
    you can choose to partition by the value of a header.

    <div editor-title="service.dstack.yml">

    ```yaml
    type: service
    image: my-app:1.0
    port: 80

    rate_limits:
    - rps: 4
      burst: 9
      # Apply to each user, as determined by the `Authorization` header
      key:
        type: header
        header: Authorization
    ```

    </div>

### Authorization

By default, the service enables authorization, meaning the service endpoint requires a `dstack` user token.
This can be disabled by setting `auth` to `false`.

<div editor-title="examples/misc/http.server/service.dstack.yml">

```yaml
type: service
name: http-server-service

# Disable authorization
auth: false

python: 3.12

commands:
  - python3 -m http.server
port: 8000
```

</div>

### Docker

#### Default image

If you don't specify `image`, `dstack` uses its [base](https://github.com/dstackai/dstack/tree/master/docker/base) Docker image pre-configured with
    `uv`, `python`, `pip`, essential CUDA drivers, `mpirun`, and NCCL tests (under `/opt/nccl-tests/build`).

Set the `python` property to pre-install a specific version of Python.

<!-- TODO: Add a relevant example -->

<div editor-title=".dstack.yml">

```yaml
type: service
name: http-server-service

python: 3.12

commands:
  - python3 -m http.server
port: 8000
```

</div>

??? info "NVCC"
    By default, the base Docker image doesn’t include `nvcc`, which is required for building custom CUDA kernels.
    If you need `nvcc`, set the [`nvcc`](../reference/dstack.yml/dev-environment.md#nvcc) property to true.

    <!-- TODO: Add a relevant example -->

    <div editor-title="service.dstack.yml">

    ```yaml
    type: service
    name: http-server-service

    python: 3.12
    nvcc: true

    commands:
      - python3 -m http.server
    port: 8000
    ```

    </div>

#### Custom image

If you want, you can specify your own Docker image via `image`.

<div editor-title=".dstack.yml">

    ```yaml
    type: service
    name: http-server-service

    image: python

    commands:
      - python3 -m http.server
    port: 8000
    ```

</div>

!!! info "No commands"
    If `commands` are not specified, `dstack` runs `image`’s entrypoint (or fails if none is set).

#### Docker in Docker

Set `docker` to `true` to enable the `docker` CLI in your service, e.g., to run Docker images or use Docker Compose.

<div editor-title="service.dstack.yml">

```yaml
type: service
name: compose-service

auth: false

docker: true

commands:
  - |
    cat > compose.yaml <<'EOF'
    services:
      web:
        image: python:3.11-slim
        command: python -m http.server 9000
        ports:
          - "9000:9000"
    EOF
  - docker compose up
port: 9000
```

</div>

Cannot be used with `python` or `image`. Not supported on `daytona`, `lium`, `runpod`, `slurm`, or `vastai`.

#### Privileged mode

To enable privileged mode, set [`privileged`](../reference/dstack.yml/dev-environment.md#privileged) to `true`.

Not supported with `daytona`, `lium`, `runpod`, `slurm`, and `vastai`.

#### Private registry

Use the [`registry_auth`](../reference/dstack.yml/dev-environment.md#registry_auth) property to provide credentials for a private Docker registry.

```yaml
type: service
name: qwen38-nim

env:
  - NGC_API_KEY

image: nvcr.io/nim/qwen/qwen3.8-27b:2.2.0
registry_auth:
  username: $oauthtoken
  password: ${{ env.NGC_API_KEY }}
port: 8000

model: qwen/qwen3.8-27b

resources:
  gpu: RTXPRO6000
  disk: 200GB..
```

??? info "Registry rate limits"
    The `dstack` server queries the Docker registry for details about your custom image, such as its default user and entrypoint. If you are submitting many jobs and hitting the registry’s rate limit, try setting [`registry_auth`](../reference/dstack.yml/service.md#registry_auth), as many registries offer higher rate limits for authenticated users.

### Working directory

If `working_dir` is not specified, it defaults to the working directory set in the Docker image. For example, the [default image](#default-image) uses `/dstack/run` as its working directory.

If the Docker image does not have a working directory set, `dstack` uses `/` as the `working_dir`.

The `working_dir` must be an absolute path. The tilde (`~`) is supported (e.g., `~/my-working-dir`).

<!-- TODO: Elaborate on `entrypoint` -->

### Files

Sometimes, when you run a service, you may want to mount local files. This is possible via the [`files`](../reference/dstack.yml/task.md#_files) property. Each entry maps a local directory or file to a path inside the container.

<!-- TODO: Add a more relevant example -->

<div editor-title="examples/.dstack.yml">

```yaml
type: service
name: qwen38-service

files:
  - .:examples  # Maps the directory with `.dstack.yml` to `<working dir>/examples`
  - ~/.ssh/id_rsa:/root/.ssh/id_rsa  # Maps `~/.ssh/id_rsa` to `/root/.ssh/id_rsa`

python: 3.12

env:
  - HF_TOKEN
  - MODEL=Qwen/Qwen3.8-27B-FP8
commands:
  - uv pip install vllm==0.35.0
  - |
    vllm serve $MODEL \
      --port 8000
port: 8000

resources:
  gpu: RTXPRO6000
```

</div>

If the local path is relative, it’s resolved relative to the configuration file.
If the container path is relative, it’s resolved relative to the [working directory](#working-directory).

The container path is optional. If not specified, it will be automatically calculated:

<!-- TODO: Add a more relevant example -->

<div editor-title="examples/.dstack.yml">

```yaml
type: service
name: qwen38-service

files:
  - ../examples  # Maps the parent directory of `.dstack.yml` to `<working dir>/../examples`
  - ~/.ssh/id_rsa  # Maps `~/.ssh/id_rsa` to `/root/.ssh/id_rsa`

python: 3.12

env:
  - HF_TOKEN
  - MODEL=Qwen/Qwen3.8-27B-FP8
commands:
  - uv pip install vllm==0.35.0
  - |
    vllm serve $MODEL \
      --port 8000
port: 8000

resources:
  gpu: RTXPRO6000
```

</div>

??? info "File size"
    Whether its a file or folder, each entry is limited to 2MB. To avoid exceeding this limit, make sure to exclude unnecessary files
    by listing it via `.gitignore` or `.dstackignore`.
    The 2MB upload limit can be increased by setting the `DSTACK_SERVER_CODE_UPLOAD_LIMIT` environment variable.

### Repos

Sometimes, you may want to clone an entire Git repo inside the container.

Imagine you have a Git repo (clonned locally) containing an `examples` subdirectory with a `.dstack.yml` file:

<!-- TODO: Add a more relevant example -->

<div editor-title="examples/.dstack.yml">

```yaml
type: service
name: qwen38-service

repos:
  # Clones the repo from the parent directory (`examples/..`) to `<working dir>`
  - ..

python: 3.12

env:
  - HF_TOKEN
  - MODEL=Qwen/Qwen3.8-27B-FP8
commands:
  - uv pip install vllm==0.35.0
  - |
    vllm serve $MODEL \
      --port 8000
port: 8000

resources:
  gpu: RTXPRO6000
```

</div>

When you run it, `dstack` clones the repo on the instance, applies your local changes, and mounts it—so the container matches your local repo.

The local path can be either relative to the configuration file or absolute.

??? info "Repo directory"
    By default, `dstack` clones the repo to the [working directory](#working-directory).

    <!-- TODO: In a future version, the default working directory will come from the image, so this should be revisited. -->

    You can override the repo directory using either a relative or an absolute path:

    <div editor-title="examples/.dstack.yml">

    ```yaml
    type: service
    name: qwen38-service

    repos:
      # Clones the repo in the parent directory (`examples/..`) to `/my-repo`
      - ..:/my-repo

    python: 3.12

    env:
      - HF_TOKEN
      - MODEL=Qwen/Qwen3.8-27B-FP8
    commands:
      - uv pip install vllm==0.35.0
      - |
        vllm serve $MODEL \
          --port 8000
    port: 8000

    resources:
      gpu: RTXPRO6000
    ```

    </div>

    > If the repo directory is relative, it is resolved against [working directory](#working-directory).

    If the repo directory is not empty, the run will fail with a runner error.
    To override this behavior, you can set `if_exists` to `skip`:

    ```yaml
    type: service
    name: qwen38-service

    repos:
      - local_path: ..
        path: /my-repo
        if_exists: skip

    python: 3.12

    env:
      - HF_TOKEN
      - MODEL=Qwen/Qwen3.8-27B-FP8
    commands:
      - uv pip install vllm==0.35.0
      - |
        vllm serve $MODEL \
          --port 8000
    port: 8000

    resources:
      gpu: RTXPRO6000
    ```

??? info "Repo size"
    The repo size is not limited. However, local changes are limited to 2MB.
    To avoid exceeding this limit, exclude unnecessary files using `.gitignore` or `.dstackignore`.
    You can increase the 2MB limit by setting the `DSTACK_SERVER_CODE_UPLOAD_LIMIT` environment variable.

??? info "Repo URL"
    Sometimes you may want to clone a Git repo within the container without cloning it locally. In this case, simply provide a URL in `repos`:

    <!-- TODO: Add a more relevant example -->

    <div editor-title="examples/.dstack.yml">

    ```yaml
    type: service
    name: qwen38-service

    repos:
      # Clone the repo to `<working dir>`
      - https://github.com/dstackai/dstack

    python: 3.12

    env:
      - HF_TOKEN
      - MODEL=Qwen/Qwen3.8-27B-FP8
    commands:
      - uv pip install vllm==0.35.0
      - |
        vllm serve $MODEL \
          --port 8000
    port: 8000

    resources:
      gpu: RTXPRO6000
    ```

    </div>

??? info "Private repos"
    If a Git repo is private, `dstack` will automatically try to use your default Git credentials (from
    `~/.ssh/config` or `~/.config/gh/hosts.yml`).

    > If you want to use custom credentials, you can provide them with [`dstack init`](../reference/cli/dstack/init.md).

Currently, you can configure up to one repo per run configuration.

### Resources

If you specify memory size, you can either specify an explicit size (e.g. `24GB`) or a
range (e.g. `24GB..`, or `24GB..80GB`, or `..80GB`).

<div editor-title=".dstack.yml">

```yaml
type: service
name: qwen4-service

image: lmsysorg/sglang:v1.0.1
env:
  - HF_TOKEN
  - MODEL_ID=Qwen/Qwen4-35B-A3B
commands:
  - |
    sglang serve \
      --model-path $MODEL_ID \
      --trust-remote-code \
      --tp $DSTACK_GPUS_NUM \
      --host 0.0.0.0 \
      --port 8000
port: 8000

resources:
  # 16 or more x86_64 cores
  cpu: 16..
  # 2 RTX PRO 6000 GPUs
  gpu: RTXPRO6000:2
  # Shared memory size
  shm_size: 16GB

  # Minimum disk size
  disk: 300GB..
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
    type: service
    name: llama31-service-optimum-tpu

    image: dstackai/optimum-tpu:llama31
    env:
      - HF_TOKEN
      - MODEL_ID=meta-llama/Meta-Llama-3.1-8B-Instruct
      - MAX_TOTAL_TOKENS=4096
      - MAX_BATCH_PREFILL_TOKENS=4095
    commands:
      - text-generation-launcher --port 8000
    port: 8000
    # Register the model
    model: meta-llama/Meta-Llama-3.1-8B-Instruct

    resources:
      gpu: v5litepod-4
    ```

    Currently, only 8 TPU cores can be specified, supporting single TPU device workloads. Multi-TPU support is coming soon. -->

??? info "Shared memory"
    If you are using parallel communicating processes (e.g., dataloaders in PyTorch), you may need to configure
    `shm_size`, e.g. set it to `16GB`.

> To inspect offers (hardware configurations) available through the fleets you are considering for the run,
> use [`dstack offer`](../reference/cli/dstack/offer.md#fleet-offers) with `--fleet NAME` (repeatable).


### Spot policy

By default, `dstack` uses on-demand instances. However, you can change that
via the [`spot_policy`](../reference/dstack.yml/service.md#spot_policy) property. It accepts `spot`, `on-demand`, and `auto`.

On `aws` and `nebius`, the price of a spot instance can change while it runs.
Set [`max_price`](../reference/dstack.yml/service.md#max_price) if you want to limit it: the instance is interrupted if its price grows above it.

### `dstack` inside `dstack`

Set `dstack` to `true` when a service needs to use the dstack CLI. dstack configures the server and
current project automatically. To run authenticated commands, pass `DSTACK_TOKEN` explicitly.

<div editor-title=".dstack.yml">

```yaml
type: service
image: dstackai/dstack
dstack: true
port: 8000
env:
  - DSTACK_TOKEN
commands:
  - dstack ps
  - python -m http.server 8000
```

</div>

> Besides inspecting runs, you can submit new runs with `dstack apply` and attach to them with `dstack attach`.

### Path prefix { #path-prefix }

If your `dstack` project doesn't have a [gateway](gateways.md), services are hosted with the
`/proxy/services/<project name>/<run name>/` path prefix in the URL.
When running web apps, you may need to set some app-specific settings
so that browser-side scripts and CSS work correctly with the path prefix.

<div editor-title="dash.dstack.yml">

```yaml
type: service
name: dash
gateway: false

auth: false
# Do not strip the path prefix
strip_prefix: false

repos:
  - .

env:
  # Configure Dash to work with a path prefix
  # Replace `main` with your dstack project name
  - DASH_ROUTES_PATHNAME_PREFIX=/proxy/services/main/dash/

commands:
  - uv pip install dash
  # Assuming the Dash app is in your repo at app.py
  - python app.py

port: 8050
```

</div>

By default, `dstack` strips the prefix before forwarding requests to your service,
so to the service it appears as if the prefix isn't there. This allows some apps
to work out of the box. If your app doesn't expect the prefix to be stripped,
set [`strip_prefix`](../reference/dstack.yml/service.md#strip_prefix) to `false`.

If your app cannot be configured to work with a path prefix, you can host it
on a dedicated domain name by setting up a [gateway](gateways.md).

### Retry policy

By default, if `dstack` can't find capacity, or the service exits with an error, or the instance is interrupted, the run will fail.

A service runs until it's stopped. If a replica exits with `0`, `dstack` restarts it regardless of the retry policy.

If you'd like `dstack` to automatically retry, configure the
[retry](../reference/dstack.yml/service.md#retry) property accordingly:
<!-- TODO: Add a relevant example -->

<div editor-title=".dstack.yml">

```yaml
type: service
image: my-app:1.0
port: 80

retry:
  on_events: [no-capacity, error, interruption]
  # Retry for up to 1 hour
  duration: 1h
```

</div>

If one replica of a multi-replica service fails with retry enabled,
`dstack` will resubmit only the failed replica while keeping active replicas running.

!!! info "Retry duration"
    The duration period is calculated as a run age for `no-capacity` event and as a time passed since the last `interruption` and `error` for `interruption` and `error` events.

### Utilization policy

Sometimes it’s useful to track whether a service is fully utilizing all GPUs. While you can check this with
[`dstack metrics`](../reference/cli/dstack/metrics.md), `dstack` also lets you set a policy to auto-terminate the run if any GPU is underutilized.

Below is an example of a service that auto-terminate if any GPU stays below 10% utilization for 1 hour.

<!-- TODO: Add a relevant example -->

<div editor-title=".dstack.yml">

```yaml
type: service
name: qwen38-service

python: 3.12
env:
  - HF_TOKEN
  - MODEL=Qwen/Qwen3.8-27B-FP8
commands:
  - uv pip install vllm==0.35.0
  - |
    vllm serve $MODEL \
      --port 8000
port: 8000

resources:
  gpu: RTXPRO6000

utilization_policy:
  min_gpu_utilization: 10
  time_window: 1h
```

</div>

### Schedule

Specify `schedule` to start a service periodically at specific UTC times using the cron syntax:

<div editor-title=".dstack.yml">

```yaml
type: service
name: qwen38-service

python: 3.12
env:
  - HF_TOKEN
  - MODEL=Qwen/Qwen3.8-27B-FP8
commands:
  - uv pip install vllm==0.35.0
  - |
    vllm serve $MODEL \
      --port 8000
port: 8000

resources:
  gpu: RTXPRO6000

schedule:
  cron: "0 8 * * mon-fri" # at 8:00 UTC from Monday through Friday
```

</div>

The `schedule` property can be combined with `max_duration` or `utilization_policy` to shutdown the service automatically when it's not needed.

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
    Services support many more configuration options,
    incl. [`backends`](../reference/dstack.yml/service.md#backends),
    [`regions`](../reference/dstack.yml/service.md#regions),
    [`max_price`](../reference/dstack.yml/service.md#max_price), and
    among [others](../reference/dstack.yml/service.md).

## Rolling deployment

To deploy a new version of a service that is already `running`, use `dstack apply`. `dstack` will automatically detect changes and suggest a rolling deployment update.

<div class="termy">

```shell
$ dstack apply -f my-service.dstack.yml

Active run my-service already exists. Detected changes that can be updated in-place:
- Repo state (branch, commit, or other)
- File archives
- Configuration properties:
  - env
  - files

Update the run? [y/n]:
```

</div>

If approved, `dstack` gradually updates the service replicas. To update a replica, `dstack` starts a new replica, waits for it to become `running` and for all of its [probes](#probes) to pass, then terminates the old replica. For a [worker](#router) behind an SMG or Dynamo router, `dstack` also waits until every router replica routes requests to the new replica. This process is repeated for each replica, one at a time.

`dstack` stops the old replica gracefully, the same way [`dstack stop`](#manage-runs) stops a run: once the replica no longer gets new requests, its processes get `SIGINT`, or its [`stop_commands`](#stop-commands) run, and those still running after [`stop_duration`](../reference/dstack.yml/service.md#stop_duration) get `SIGKILL`. To let requests in progress finish, set `stop_duration` to the time they may take.

You can track the progress of rolling deployment in both `dstack apply` and `dstack ps`.
Older replicas have lower `deployment` numbers; newer ones have higher.

<!--
    Not using termy for this example, since the example shows an intermediate CLI state,
    not a completed command.
-->

```shell
$ dstack apply -f my-service.dstack.yml

⠋ Launching my-service...
 NAME                            BACKEND          PRICE    STATUS       SUBMITTED
 my-service deployment=1                                   running      11 mins ago
   replica=0 job=0 deployment=0  aws (us-west-2)  $0.0026  terminating  11 mins ago
   replica=1 job=0 deployment=1  aws (us-west-2)  $0.0026  running      1 min ago
```

The rolling deployment stops when all replicas are updated or when a new deployment is submitted.

??? info "Supported properties"
    <!-- NOTE: should be in sync with constants in server/services/runs.py -->

    Rolling deployment supports changes to the following properties: `port`, `probes`, `resources`, `volumes`, `docker`, `files`, `image`, `user`, `privileged`, `entrypoint`, `working_dir`, `python`, `nvcc`, `single_branch`, `env`, `shell`, `commands`, `stop_commands`, as well as changes to [repo](#repos) or [file](#files) contents.

    Changes to `priority`, `stop_duration`, `replicas`, `scaling`, and `gateway` can be applied without redeploying replicas.

    Changes to other properties require a full service restart.

    To trigger a rolling deployment when no properties have changed (e.g., after updating [secrets](secrets.md) or to restart all replicas),
    make a minor config change, such as adding a dummy [environment variable](#environment-variables).

--8<-- "docs/concepts/snippets/manage-runs.ext"

!!! info "What's next?"
    1. Read about [dev environments](dev-environments.md) and [tasks](tasks.md)
    2. Learn how to use [presets](presets.md) to optimize inference
    3. See how to manage [fleets](fleets.md) and set up [gateways](gateways.md)
