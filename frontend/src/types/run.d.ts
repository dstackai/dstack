declare type TRunsRequestParams = {
    project_name?: IProject['project_name'];
    repo_id?: string;
    username?: string;
    only_active?: boolean;
    prev_submitted_at?: string;
    prev_run_id?: string;
    limit?: number;
    ascending?: boolean;
    job_submissions_limit?: number;
};

declare type TGPUResources = IGPUSpecRequest & {
    name?: string | string[];
};

declare type TIde = 'cursor' | 'vscode' | 'windsurf' | 'zed';

declare type TVolumeMountPointRequest = {
    name: string | string[];
    path: string;
};

declare type TInstanceMountPointRequest = {
    instance_path: string;
    path: string;
    optional?: boolean;
};

declare type TEnvironmentConfigurationRepo = {
    instance_path?: string;
    url?: string;
    path?: string;
    branch?: string;
    hash?: string;
};

declare type TFilePathMappingRequest = {
    local_path: string;
    path: string;
};

declare type ProfileRetryRequest = {
    on_events?: string[];
    duration?: string | number;
};

declare type TRange = { min?: number; max?: number };

declare type TResourceRequest = {
    gpu?: TGPUResources | string | number;
    cpu?: string | number | ICPUSpecRequest;
    memory?: string | number | TRange;
    shm_size?: string | number;
    disk?:
        | string
        | number
        | {
              size?: string | number | TRange;
          };
};

declare type TBaseConfiguration = {
    name?: string;
    image?: string;
    user?: string;
    privileged?: boolean;
    entrypoint?: string;
    working_dir?: string;
    home_dir?: string;
    registry_auth?: {
        username: string;
        password: string;
    };
    python?: string;
    nvcc?: boolean;
    single_branch?: boolean;
    env?: string[];
    shell?: string;
    resources?: TResourceRequest;
    priority?: number;
    volumes?: Array<string | TVolumeMountPointRequest | TInstanceMountPointRequest>;
    docker?: boolean;
    repos?: TEnvironmentConfigurationRepo[] | string[];
    files?: Array<TFilePathMappingRequest | string>;
    setup?: string[];
    backends?: string[];
    regions?: string[];
    availability_zones?: string[];
    instance_types?: string[];
    reservation?: string;
    spot_policy?: TSpotPolicy;
    retry?: ProfileRetryRequest | string;
    max_duration?: number | string | boolean;
    stop_duration?: number | string | boolean;
    volume_detach_duration?: number | string | boolean;
    max_price?: number;
    creation_policy?: 'reuse' | 'reuse-or-create';
    idle_duration?: number | string;
    utilization_policy?: {
        min_gpu_utilization: number;
        time_window: string | number;
    };
    startup_order?: string;
    stop_criteria?: string;
    schedule?: { cron: string | string[] };
    fleets?: string[];
    tags?: object;
};

declare type TRateLimitRequest = {
    prefix?: string;
    // key?: IPAddressPartitioningKeyRequest | HeaderPartitioningKeyRequest;
    rps: number;
    burst?: number;
};

declare type TProbeConfigRequest = {
    type: 'http';
    url?: string;
    method?: 'get' | 'post' | 'put' | 'delete' | 'patch' | 'head';
    headers?: {
        name: string;
        value: string;
    }[];
    body?: string;
    timeout?: number | string;
    interval?: number | string;
    ready_after?: number;
};

declare type TScalingSpecRequest = {
    metric: string;
    threshold: number;
};

declare type TReplicaGroupRequest = {
    name?: string;
    count: TRange | number;
    scaling?: TScalingSpecRequest;
    resources?: TResourceRequest;
    commands?: string[];
};

declare type TServiceConfiguration = TBaseConfiguration & {
    type?: 'service';
    port: number | string;
    gateway?: boolean | string;
    strip_prefix?: boolean;
    model: string;
    https?: boolean;
    auth?: string;
    commands?: string[];
    rate_limits?: TRateLimitRequest[];
    probes?: TProbeConfigRequest[];
    replicas?: TRange | number | string;
    scaling?: TScalingSpecRequest;
    replica_groups?: TReplicaGroupRequest[];
};

declare type TDevEnvironmentConfiguration = TBaseConfiguration & {
    type?: 'dev-environment';
    ide?: TIde | null;
    version?: string;
    init?: string[];
    inactivity_duration?: string | number | boolean | 'off';
    ports?: number[] | string[];
};

declare type TRunSpec = {
    run_name: string;
    configuration: TDevEnvironmentConfiguration | TServiceConfiguration;
    ssh_key_pub?: string;
};

declare type TRunApplyRequestParams = {
    project_name: string;
    plan: {
        run_spec: TRunSpec;
    };
    force: boolean;
};

declare type TDeleteRunsRequestParams = {
    project_name: IProject['project_name'];
    runs_names: IRun['run_name'][];
};

declare type TStopRunsRequestParams = {
    project_name: IProject['project_name'];
    runs_names: IRun['run_name'][];
    abort: boolean;
};

declare type TJobMetricsRequestParams = {
    project_name: IProject['project_name'];
    run_name: string;
    run_id: string;
    replica_num?: number;
    job_num: number;
    job_submission_id?: string;
    limit?: number;
    after?: string;
    before?: string;
};

declare type TJobStatus =
    | 'pending'
    | 'submitted'
    | 'provisioning'
    | 'pulling'
    | 'running'
    | 'terminating'
    | 'terminated'
    | 'aborted'
    | 'failed'
    | 'done';

declare type TJobErrorCode =
    | 'failed_to_start_due_to_no_capacity'
    | 'interrupted_by_no_capacity'
    | 'waiting_runner_limit_exceeded'
    | 'container_exited_with_error'
    | 'ports_binding_failed';

declare interface IAppSpec {
    port: number;
    app_name: string;
    map_to_port?: number;
    url_path?: string;
    url_query_params?: { [key: string]: string };
}

declare interface IJobProbe {
    type: 'http';
    url: string;
    method?: 'head' | 'post' | 'put' | 'patch' | 'delete' | 'get';
    headers?: Array<{ name: string; value: string }>;
    body?: string;
    timeout: number;
    interval: number;
    ready_after: number;
}

declare interface IJobSpec {
    app_specs?: IAppSpec[];
    commands: string[];
    env?: { [key: string]: string };
    home_dir?: string;
    image_name: string;
    job_name: string;
    job_num: number;
    replica_num: number;
    replica_group?: string;
    max_duration?: number;
    working_dir: string;
    probes?: IJobProbe[];
}

declare interface IGpu {
    name: string;
    memory_mib: number;
}

declare interface IDisk {
    size_mib: number;
}

declare interface IResources {
    cpus: number;
    memory_mib: number;
    gpus: IGpu[];
    spot: boolean;

    disk?: IDisk;
    cpu_arch?: string | null;
}

declare interface InstanceType {
    name: string;
    resources: IResources;
}

declare interface IJobProvisioningData {
    backend: TBackendType;
    instance_type: InstanceType;
    instance_id: string;
    hostname: string;
    region: string;
    price: number;
    username: string;
    ssh_port: number;
    dockerized: boolean;
    backend_data?: string;
}

declare interface IJobRuntimeData {
    working_dir?: string | null;
    username?: string | null;
}

declare interface IImagePullProgress {
    downloaded_bytes: number;
    extracted_bytes: number;
    // Excludes layers that were cached on the instance before the pull
    total_bytes: number;
    // If false, total_bytes is a lower estimate
    is_total_bytes_final: boolean;
}

declare interface IJobSubmission {
    id: string;
    job_provisioning_data?: IJobProvisioningData | null;
    job_runtime_data?: IJobRuntimeData | null;
    error_code?: TJobErrorCode | null;
    submission_num: number;
    deployment_num?: number;
    status: TJobStatus;
    submitted_at: number;
    finished_at: string | null;
    termination_reason?: string | null;
    termination_reason_message?: string | null;
    exit_status?: number | null;
    status_message?: string | null;
    error?: string | null;
    probes?: Array<{ success_streak: number }>;
    image_pull_progress?: IImagePullProgress | null;
}

declare interface IJobConnectionInfo {
    ide_name?: string | null;
    attached_ide_url?: string | null;
    proxied_ide_url?: string | null;
    attached_ssh_command?: string[] | null;
    proxied_ssh_command?: string[] | null;
    sshproxy_hostname?: string | null;
    sshproxy_port?: number | null;
    sshproxy_upstream_id?: string | null;
}

declare interface IJob {
    job_spec: IJobSpec;
    job_submissions: IJobSubmission[];
    job_connection_info?: IJobConnectionInfo | null;
}

declare type TGetJobRequestParams = {
    project_name: IProject['project_name'];
    id: IJobSubmission['id'];
};

declare interface IGetJobResponse {
    run_id: IRun['id'];
    run_name: string;
    job: IJob;
}

declare interface ISchedule {
    cron: string[];
}

declare interface ITaskConfiguration {
    type: 'task';
    priority?: number | null;
    schedule?: ISchedule | null;
}

declare interface IServiceConfiguration {
    type: 'service';
    gateway: string | null;
    priority?: number | null;
    groups?: { name: string }[] | null;
}

declare interface IRunSpec {
    configuration: TDevEnvironmentConfiguration | ITaskConfiguration | IServiceConfiguration;
    configuration_path: string;
    repo_code_hash?: string;
    repo_id: string;
    run_name?: string;
    ssh_key_pub: string;
    working_dir: string;
    repo_data: IRemoteRunRepoData | ILocalRunRepoData | VirtualRunRepoData;
}

declare interface IModel {
    name: string;
    base_url: string;
    type: string;
}

declare interface IRunService {
    url: string;
    model: null | IModel;
}

declare interface IRun {
    id: string;
    project_name: string;
    user: string;
    submitted_at: string;
    status: TJobStatus;
    error?: string | null;
    termination_reason_message?: string | null;
    jobs: IJob[];
    run_spec: IRunSpec;
    deployment_num?: number;
    latest_job_submission?: IJobSubmission;
    cost: number;
    service: IRunService | null;
    status_message?: string | null;
    next_triggered_at?: string | null;
}

declare interface IMetricsItem {
    name: string;
    timestamps: string[];
    values: number[];
}
