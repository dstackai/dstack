import { IModelExtended } from '../../List/types';

export type TExportProject = {
    export_name: IExport['name'];
    // The project that imports through the export. `null` for all projects, under a global export
    project_name: IProject['project_name'] | null;
};

export type TExportWithProjects = {
    export_name: IExport['name'];
    projects: TExportProject[];
};

export type TModelExport = TExportWithProjects & {
    // The model's prices and quotas in the export. `null` if the export sets none. Not set if they are not loaded
    policy?: IExportedModelPolicy | null;
};

/**
 * The projects that import through the export. A global export has all projects in place of a row for each.
 */
export const getExportProjects = ({ name, is_global, imports }: IExport): TExportProject[] =>
    is_global
        ? [{ export_name: name, project_name: null }]
        : imports
              .map(({ project_name }) => ({ export_name: name, project_name }))
              .sort((a, b) => a.project_name.localeCompare(b.project_name));

/**
 * The exports of a model that the project deploys, each with the projects that import the model through it.
 * With `policies`, each export has the model's policy in it.
 */
export const getModelExports = (
    model: IModelExtended,
    exports: IExport[],
    policies?: IExportedModelPolicyListItem[],
): TModelExport[] =>
    exports
        .filter(({ exported_models }) => exported_models.some(({ name }) => name === model.name))
        .map((item) => ({
            export_name: item.name,
            policy:
                policies &&
                (policies.find(({ export_id, model_name }) => export_id === item.id && model_name === model.name)?.policy ??
                    null),
            projects: getExportProjects(item),
        }))
        .sort((a, b) => a.export_name.localeCompare(b.export_name));

// The prices of a model's policy in an export
export const PRICES = ['input', 'cached_input', 'output'] as const;

// Prices are in 1/10,000 USD per 1M tokens
const PRICE_SCALE = 10000;

/**
 * A price in USD per 1M tokens, in full, with two decimals or more: $0.15/M, $1.00/M, $0.0125/M.
 */
export const formatPrice = (price: number): string => `$${(price / PRICE_SCALE).toFixed(4).replace(/0{1,2}$/, '')}/M`;

// Shortens a count without rounding it: 600, 2.5K, 50M
const formatCount = (count: number): string => {
    if (count >= 1_000_000) {
        return `${count / 1_000_000}M`;
    }

    return count >= 1_000 ? `${count / 1_000}K` : `${count}`;
};

const QUOTA_UNITS: [keyof IExportedModelQuotas, string][] = [
    ['requests_per_minute', 'req/min'],
    ['tokens_per_minute', 'tok/min'],
    ['tokens_per_hour', 'tok/hour'],
    ['tokens_per_day', 'tok/day'],
];

/**
 * The quotas that are set, in one line: 600 req/min · 1M tok/min · 50M tok/day.
 */
export const formatQuotas = (quotas: IExportedModelQuotas): string =>
    QUOTA_UNITS.flatMap(([quota, unit]) => {
        const count = quotas[quota];

        return count == null ? [] : [`${formatCount(count)} ${unit}`];
    }).join(' · ');
