declare interface IImportExportedModel {
    name: string;
    // The importer project's URL for the model. Empty while no service serves the model
    base_url: string | null;
    // `provisioning` until a replica of the service is ready for requests. Not set by an older server
    status?: 'provisioning' | 'active' | null;
    // The region of the gateway that serves the model
    gateway_region?: string | null;
}

declare interface IImportExport {
    id: IExport['id'];
    name: string;
    // The project that exports
    project_name: IProject['project_name'];
    exported_models: IImportExportedModel[];
}

declare interface IImport {
    export: IImportExport;
}

declare type TProjectImports = {
    project_name: IProject['project_name'];
    imports: IImport[];
};

declare type TProjectImportPolicies = {
    project_name: IProject['project_name'];
    // The policy of each model that the project imports, in the export that applies to the project
    policies: IExportedModelPolicyListItem[];
};
