declare type TCreateWizardProjectParams = {
    project_name: string;
    dry?: boolean;
    is_public?: boolean;
    config: {
        base_backends: string[];
    };
};

declare type TGetProjectListParams = TBaseRequestListParams & {
    include_not_joined?: boolean;
    username?: string;
    return_total_count?: boolean;
    name_pattern?: string;
};

declare type TGetProjectListResponse = {
    total_count: number;
    data: IProject[];
};

declare type TProjectBackend = {
    name: string;
    config: IBackendAWS | IBackendAzure | IBackendGCP | IBackendLambda | IBackendLocal | IBackendDstack;
};
declare interface IProject {
    project_id: string;
    project_name: string;
    members: IProjectMember[];
    backends: TProjectBackend[];
    owner: IUser | { username: string };
    created_at: string;
    isPublic: boolean;
    public_presets?: boolean;
    allow_marketplace_fleet_imports?: boolean;
    templates_repo?: string | null;
}

declare interface IProjectMemberPermissions {
    can_manage_ssh_fleets: boolean;
    can_manage_secrets: boolean;
}

declare interface IProjectMember {
    project_role: TProjectRole;
    user: IUser | { username: string };
    permissions?: IProjectMemberPermissions;
}

declare type TSetProjectMembersParams = {
    project_name: string;
    members: Array<{
        project_role: TProjectRole;
        username: string;
    }>;
};

declare type TProjectRole = TUserRole | 'manager';

declare interface IProjectSecret {
    id: string;
    name: string;
    value?: string;
}

declare type IProjectCreateRequestParams = Pick<IProject, 'project_name'> & {
    is_public: boolean;
    templates_repo?: string | null;
};
