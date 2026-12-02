declare type TVolumesListRequestParams = {
    project_name?: string;
    only_active?: boolean;
    prev_created_at?: string;
    prev_id?: string;
    limit?: number;
    ascending?: boolean;
}

declare interface IVolumeConfiguration {
    type: "volume",
    name?: string,
    backend: TBackendType,
    region?: string,
    availability_zone?: string | null,
    size?: number | null,
    volume_id?: string | null,
    auto_cleanup_duration?: number | null,
    tags?: Record<string, string> | null,
}

declare interface IVolumeProvisioningData {
    backend?: TBackendType,
    volume_id: string,
    size_gb: number | null,
    availability_zone?: string | null,
    price?: number | null,
    attachable: boolean
    detachable: boolean
    backend_data?: string | null,
}

declare interface IVolume {
    id: string
    name: string
    user: string
    project_name: string,
    external: boolean,
    created_at: string,
    last_processed_at: string,
    status: "submitted" | "provisioning" | "active" | "failed"
    status_message?: string | null
    deleted: boolean
    deleted_at?: string | null
    volume_id?: string | null;
    configuration: IVolumeConfiguration,
    provisioning_data?: IVolumeProvisioningData | null
    cost: number
    attachment_data?: {
        device_name?: string | null
    } | null
}
