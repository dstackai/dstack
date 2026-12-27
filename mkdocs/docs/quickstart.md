---
title: Quickstart
description: Quick guide to creating fleets and submitting runs
---

# Quickstart

!!! info "Prerequisites"
    Ensure the server and CLI are [installed](installation.md). To use `dstack` with AI agents, install [skills](installation.md#skills).

## Create a fleet

Before you submit runs, you have to create [fleets](concepts/fleets.md).

=== "Backend fleet"
    If you're using cloud providers or Kubernetes clusters, create a fleet as follows:

    <div editor-title="fleet.dstack.yml"> 

    ```yaml
    type: fleet
    name: default

    # Allow to provision of up to 2 instances
    nodes: 0..2

    # Deprovision instances above the minimum if they remain idle
    idle_duration: 1h

    resources:
      # Allow to provision up to 8 GPUs
      gpu: 0..8
    ```

    </div>

    > To use backend fleets, ensure you have configured [backends](concepts/backends.md).

    Pass the fleet configuration to `dstack apply`:

    <div class="termy">

    ```shell
    $ dstack apply -f fleet.dstack.yml
        
      #  BACKEND  REGION           RESOURCES                 SPOT  PRICE
      1  gcp      us-west4         2xCPU, 8GB, 100GB (disk)  yes   $0.010052
      2  azure    westeurope       2xCPU, 8GB, 100GB (disk)  yes   $0.0132
      3  gcp      europe-central2  2xCPU, 8GB, 100GB (disk)  yes   $0.013248

    Create the fleet? [y/n]: y

      FLEET    INSTANCE  BACKEND  RESOURCES  PRICE  STATUS  CREATED 
      default  -         -        -          -      -       10:36
    ```

    </div>

    If the `nodes` range starts with `0`, `dstack apply` creates only a template. Instances are provisioned only when you submit runs.

    If the fleet needs to be a cluster, the [placement](concepts/fleets.md#cluster-placement) property must be set to `cluster`.
    
=== "SSH fleet"
    If you have a group of on-prem servers accessible via SSH, you can create an SSH fleet as follows:

    <div editor-title="fleet.dstack.yml">
    
    ```yaml
    type: fleet
    name: default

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

      FLEET     INSTANCE  GPU             PRICE  STATUS  CREATED
      default   0         L4:24GB (spot)  $0     idle    3 mins ago
                1         L4:24GB (spot)  $0     idle    3 mins ago
    ```

    </div>

    > Hosts must have Docker and GPU drivers installed and meet the other [requirements](concepts/fleets.md#ssh-fleets).

    If the fleet needs to be a cluster, the [placement](concepts/fleets.md#cluster-placement) property must be set to `cluster`.

## Submit your first run

`dstack` supports three types of run configurations.

=== "Dev environment"
    A [dev environment](concepts/dev-environments.md) lets you provision an instance and access it with your desktop IDE.

    Create the following run configuration:

    <div editor-title=".dstack.yml"> 

    ```yaml
    type: dev-environment
    name: vscode
    fleets: [default]
    
    # If `image` is not specified, dstack uses its default image
    python: "3.11"
    #image: dstackai/base:py3.13-0.7-cuda-12.1
    
    ide: vscode
    
    # Uncomment to request resources
    #resources:
    #  gpu: 24GB
    ```

    </div>

    > When submitting a run, specify fleets explicitly using [`fleets`](concepts/dev-environments.md#fleets)
    > in the configuration or `--fleet` in `dstack apply`. Use `--fleet` when you don't want to hardcode
    > fleet names in the configuration. Include only fleets you are considering
    > for the run. Listing all fleets, fleets unlikely to be used, or fleets with overlapping
    > configurations is not recommended.

    Apply the configuration via `dstack apply`:

    <div class="termy">

    ```shell
    $ dstack apply -f .dstack.yml
    
     #  BACKEND  REGION           RESOURCES                 SPOT  PRICE
     1  gcp      us-west4         2xCPU, 8GB, 100GB (disk)  yes   $0.010052
     2  azure    westeurope       2xCPU, 8GB, 100GB (disk)  yes   $0.0132
     3  gcp      europe-central2  2xCPU, 8GB, 100GB (disk)  yes   $0.013248
     
    Submit the run vscode? [y/n]: y
    
    Launching `vscode`...
    ---> 100%
    
    To open in VS Code Desktop, use this link:
      vscode://vscode-remote/ssh-remote+vscode/workflow
    ```
    
    </div>

    Open the link to access the dev environment using your desktop IDE. Alternatively, you can access it via `ssh <run name>`.

=== "Task"
    A [task](concepts/tasks.md) allows you to schedule a job or run a web app. Tasks can run on multiple nodes and forward ports.

    Create the following run configuration:

    <div editor-title="task.dstack.yml"> 

    ```yaml
    type: task
    name: streamlit
    fleets: [default]
    
    # If `image` is not specified, dstack uses its default image
    python: "3.11"
    #image: dstackai/base:py3.13-0.7-cuda-12.1
    
    # Commands of the task
    commands:
      - pip install streamlit
      - streamlit hello
    # Ports to forward
    ports:
      - 8501

    # Uncomment to request resources
    #resources:
    #  gpu: 24GB
    ```

    </div>

    > When submitting a run, specify fleets explicitly using [`fleets`](concepts/tasks.md#fleets)
    > in the configuration or `--fleet` in `dstack apply`. Use `--fleet` when you don't want to hardcode
    > fleet names in the configuration. Include only fleets you are considering
    > for the run. Listing all fleets, fleets unlikely to be used, or fleets with overlapping
    > configurations is not recommended.

    By default, tasks run on a single instance. To run a multi-node task, specify
    [`nodes`](concepts/tasks.md#nodes) or define multiple [node groups](concepts/tasks.md#node-groups), and `dstack` will run it on a cluster.

    Run the configuration via `dstack apply`:

    <div class="termy">

    ```shell
    $ dstack apply -f task.dstack.yml
    
     #  BACKEND  REGION           RESOURCES                 SPOT  PRICE
     1  gcp      us-west4         2xCPU, 8GB, 100GB (disk)  yes   $0.010052
     2  azure    westeurope       2xCPU, 8GB, 100GB (disk)  yes   $0.0132
     3  gcp      europe-central2  2xCPU, 8GB, 100GB (disk)  yes   $0.013248
     
    Submit the run streamlit? [y/n]: y
    
    Provisioning `streamlit`...
    ---> 100%

      Welcome to Streamlit. Check out our demo in your browser.

      Local URL: http://localhost:8501
    ```
    
    </div>

    If you specified `ports`, they will be automatically forwarded to `localhost` for convenient access.

=== "Service"
    A [service](concepts/services.md) allows you to deploy a model or any web app as an endpoint.

    Create the following run configuration:

    <div editor-title="service.dstack.yml"> 

    ```yaml
    type: service
    name: qwen36-service
    fleets: [default]

    image: lmsysorg/sglang:v0.5.10.post1

    commands:
      - |
        sglang serve \
          --model-path Qwen/Qwen3.6-27B \
          --host 0.0.0.0 \
          --port 30000 \
          --reasoning-parser qwen3
    # Expose the SGLang server port
    port: 30000

    # Specify a name if it's an OpenAI-compatible model
    model: Qwen/Qwen3.6-27B

    # Required resources
    resources:
      gpu: H100
    ```

    </div>

    > When submitting a run, specify fleets explicitly using [`fleets`](concepts/services.md#fleets)
    > in the configuration or `--fleet` in `dstack apply`. Use `--fleet` when you don't want to hardcode
    > fleet names in the configuration. Include only fleets you are considering
    > for the run. Listing all fleets, fleets unlikely to be used, or fleets with overlapping
    > configurations is not recommended.

    By default, a service runs a single replica. To run multiple replicas, specify
    [`replicas`](concepts/services.md#replicas) or define multiple [replica groups](concepts/services.md#replica-groups), and `dstack` will run them behind a single endpoint.

    Run the configuration via `dstack apply`:

    <div class="termy">

    ```shell
    $ dstack apply -f service.dstack.yml

     #  BACKEND  REGION     INSTANCE              RESOURCES                          SPOT  PRICE
     1  nebius   eu-north1  gpu-h100-sxm          16xCPU, 250GB, 1xH100 (80GB)      no    $2.95
     2  runpod   US-CA-2    NVIDIA H100 80GB HBM3 64xCPU, 1004GB, 1xH100 (80GB)     no    $2.99

    Submit the run qwen36-service? [y/n]: y

    Provisioning `qwen36-service`...
    ---> 100%

    Service is published at: 
      http://localhost:3000/proxy/services/main/qwen36-service/
    Model Qwen/Qwen3.6-27B is published at:
      http://localhost:3000/proxy/services/main/qwen36-service/v1
    ```
    
    </div>

    > To enable auto-scaling rate limits, or use a custom domain with HTTPS, set up a [gateway](concepts/gateways.md) before running the service.

`dstack apply` automatically provisions instances with created fleets and runs the workload according to the configuration.

## Troubleshooting

Something not working? See the [troubleshooting](guides/troubleshooting.md) guide.

!!! info "What's next?"
    1. Read about [backends](concepts/backends.md),  [dev environments](concepts/dev-environments.md), [tasks](concepts/tasks.md), [services](concepts/services.md), and [fleets](concepts/fleets.md)
    2. Browse [examples](examples.md)
    3. Join [Discord](https://discord.gg/u8SmfwPpMd)
