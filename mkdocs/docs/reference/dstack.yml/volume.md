# `volume`

The `volume` configuration type allows creating, registering, and updating [volumes](../../concepts/volumes.md).

=== "Verda"

    Use `size` to create an SFS or `volume_id` to register one in the same region.

    #SCHEMA# dstack._internal.core.models.volumes.VerdaVolumeConfiguration
        overrides:
            show_root_heading: false
            backend:
                required: true

=== "AWS"

    #SCHEMA# dstack._internal.core.models.volumes.AWSVolumeConfiguration
        overrides:
            show_root_heading: false
            backend:
                required: true

=== "GCP"

    #SCHEMA# dstack._internal.core.models.volumes.GCPVolumeConfiguration
        overrides:
            show_root_heading: false
            backend:
                required: true

=== "Runpod"

    #SCHEMA# dstack._internal.core.models.volumes.RunpodVolumeConfiguration
        overrides:
            show_root_heading: false
            backend:
                required: true

=== "Daytona"

    #SCHEMA# dstack._internal.core.models.volumes.DaytonaVolumeConfiguration
        overrides:
            show_root_heading: false
            backend:
                required: true

=== "Lium"

    #SCHEMA# dstack._internal.core.models.volumes.LiumVolumeConfiguration
        overrides:
            show_root_heading: false
            backend:
                required: true

=== "Kubernetes"

    Kubernetes backend volumes are mapped to [`PersistentVolumeClaim`](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#persistentvolumeclaims) objects.

    With `contexts` configured in the [backend](../../concepts/backends.md#kubernetes), set `region` to a kubeconfig context name.

    To create a new claim, specify `size` and optionally `storage_class_name` and/or `access_modes`:

    ```yaml
    type: volume
    backend: kubernetes
    region: gpu-cluster-a
    name: new-volume
    size: 100GB
    # By default, storage_class_name is not set, and the decision is delegated to
    # the DefaultStorageClass admission controller (if it is enabled)
    storage_class_name: test-nfs
    # access_modes defaults to [ReadWriteOnce]. For multi-attach-capable volumes
    # use ReadWriteMany and/or ReadOnlyMany
    access_modes:
      - ReadWriteMany
    ```

    To reuse an existing claim, specify `claim_name`:

    ```yaml
    type: volume
    backend: kubernetes
    region: gpu-cluster-a
    name: existing-volume
    claim_name: existing-pvc
    ```

    #SCHEMA# dstack._internal.core.models.volumes.KubernetesVolumeConfiguration
        overrides:
            show_root_heading: false
            backend:
                required: true
            region:
                required: true
