export type TModelStatus = 'active' | 'provisioning' | 'not_available';

// A project's model endpoint. An imported model has its readiness and its gateway's region from the import list
export interface IModelEndpoint extends Omit<IImportExportedModel, 'name'> {
    project_name: IProject['project_name'];
}

export interface IModelRun {
    id: string;
    run_name: string;
    status: TJobStatus;
    // A replica is running and has passed its probes
    ready: boolean;
}

export interface IModelExtended {
    name: string;
    // The project that runs the model
    project_name: IProject['project_name'];
    // The model endpoint of the project that the model is listed in
    endpoints: IModelEndpoint[];
    // An imported model has no run in the project
    run?: IModelRun;
}

export type TModelsFilters = Pick<TRunsRequestParams, 'project_name' | 'username'>;

export type TModelsRequestParams = TModelsFilters & Pick<TRunsRequestParams, 'only_active'>;
