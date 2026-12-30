declare interface IExportImport {
    project_name: IProject['project_name'];
}

declare interface IExportedFleetPolicy {
    // Whether the tokens that the importer's models serve on the fleet are metered, to pay the exporter per agreement
    marketplace: boolean;
    spot?: boolean;
}

declare interface IExportedFleet {
    id: string;
    name: string;
    // `null` if the fleet is exported without a policy. Not set by an older server
    policy?: IExportedFleetPolicy | null;
}

declare interface IExportedModel {
    name: string;
}

declare interface IExport {
    id: string;
    name: string;
    // A global export has every project as an importer
    is_global: boolean;
    imports: IExportImport[];
    exported_fleets: IExportedFleet[];
    exported_models: IExportedModel[];
}

// In 1/10,000 USD per 1M tokens
declare interface IExportedModelPrices {
    input: number;
    cached_input: number;
    output: number;
}

// `null` means no quota
declare interface IExportedModelQuotas {
    requests_per_minute: number | null;
    tokens_per_minute: number | null;
    tokens_per_hour: number | null;
    tokens_per_day: number | null;
}

declare interface IExportedModelPolicy {
    // `null` if the export sets no prices
    prices: IExportedModelPrices | null;
    quotas: IExportedModelQuotas;
}

declare interface IExportedModelPolicyListItem {
    export_id: IExport['id'];
    model_name: IExportedModel['name'];
    // `null` if the export sets no policy for the model
    policy: IExportedModelPolicy | null;
}
