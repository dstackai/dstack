import { GlobalUserRole } from 'types';

import { getProjectRoleByUserName } from 'pages/Project/utils';

import { IModelExtended } from '../../List/types';

export type TModelExportProject = {
    export_name: IExport['name'];
    // The project that imports the model. `null` for all projects, under a global export
    project_name: IProject['project_name'] | null;
};

export type TModelExport = {
    export_name: IExport['name'];
    // The model's prices and quotas in the export. `null` if the export sets none. Not set if they are not loaded
    policy?: IExportedModelPolicy | null;
    // The projects that import the model through the export
    projects: TModelExportProject[];
};

export type TModelPolicies = {
    // The policies of the exports of the model's project, for its members
    exportPolicies?: IExportedModelPolicyListItem[];
    // The policies of the user's projects that import the model, for other users
    importPolicies?: TProjectImportPolicies[];
};

/**
 * A project's exports are for its members and for global admins.
 */
export const canListModelExports = (model: IModelExtended, projects: IProject[], user: IUser | null): boolean => {
    if (!user) {
        return false;
    }

    if (user.global_role === GlobalUserRole.ADMIN) {
        return true;
    }

    return projects.some(
        (project) => project.project_name === model.project_name && getProjectRoleByUserName(project, user.username) !== null,
    );
};

const hasModel = (model: IModelExtended, { exported_models }: { exported_models: { name: string }[] }) =>
    exported_models.some(({ name }) => name === model.name);

// The imports of a project's import list that the model comes through
const getModelImports = (model: IModelExtended, imports: IImport[]) =>
    imports.filter((item) => item.export.project_name === model.project_name && hasModel(model, item.export));

/**
 * The user's projects that import the model.
 */
export const getImporterProjectNames = (model: IModelExtended, projectsImports: TProjectImports[]) =>
    projectsImports.filter(({ imports }) => getModelImports(model, imports).length > 0).map(({ project_name }) => project_name);

// For the members of the model's project: every export of the model with the projects that it names.
// A global export has all projects in place of a row for each
const getProjectModelExports = (
    model: IModelExtended,
    exports: IExport[],
    policies?: IExportedModelPolicyListItem[],
): TModelExport[] =>
    exports
        .filter((item) => hasModel(model, item))
        .map(({ id, name, is_global, imports }) => ({
            export_name: name,
            policy:
                policies && (policies.find((item) => item.export_id === id && item.model_name === model.name)?.policy ?? null),
            projects: is_global
                ? [{ export_name: name, project_name: null }]
                : imports.map(({ project_name }) => ({ export_name: name, project_name })),
        }));

// For other users: the exports that their own projects import the model through, from their import lists.
// With policies, a project is under the export that applies to it alone
const getImportedModelExports = (
    model: IModelExtended,
    projectsImports: TProjectImports[],
    policies?: TProjectImportPolicies[],
): TModelExport[] => {
    const modelExports = new Map<TModelExport['export_name'], TModelExport>();

    projectsImports.forEach(({ project_name, imports }) => {
        let modelImports = getModelImports(model, imports);
        let policy: TModelExport['policy'];

        if (policies) {
            const projectPolicy = policies
                .find((item) => item.project_name === project_name)
                ?.policies.find(
                    (item) =>
                        item.model_name === model.name &&
                        modelImports.some((modelImport) => modelImport.export.id === item.export_id),
                );

            modelImports = modelImports.filter((modelImport) => modelImport.export.id === projectPolicy?.export_id);
            policy = projectPolicy?.policy ?? null;
        }

        modelImports.forEach((modelImport) => {
            const { name } = modelImport.export;
            const modelExport = modelExports.get(name) ?? { export_name: name, policy, projects: [] };

            modelExport.projects.push({ export_name: name, project_name });
            modelExports.set(name, modelExport);
        });
    });

    return Array.from(modelExports.values());
};

/**
 * The model's exports, each with the projects that import the model through it. `exports` are the exports of
 * the model's project, which its members see, so they get every export and project. Other users get the exports
 * that their own projects import the model through, from their import lists.
 *
 * With `exportPolicies`, each export has the model's policy in it. With `importPolicies`, which has the policies
 * of the user's projects that import the model, each project is under the export that applies to it alone,
 * and the export has the policy that the project gets.
 */
export const getModelExports = (
    model: IModelExtended,
    exports: IExport[] | undefined,
    projectsImports: TProjectImports[],
    { exportPolicies, importPolicies }: TModelPolicies = {},
): TModelExport[] => {
    const modelExports = exports
        ? getProjectModelExports(model, exports, exportPolicies)
        : getImportedModelExports(model, projectsImports, importPolicies);

    return modelExports
        .sort((a, b) => a.export_name.localeCompare(b.export_name))
        .map((modelExport) => ({
            ...modelExport,
            projects: modelExport.projects.sort((a, b) => (a.project_name ?? '').localeCompare(b.project_name ?? '')),
        }));
};

// Prices are in 1/10,000 USD per 1M tokens
const PRICE_SCALE = 10000;

/**
 * A price in USD per 1M tokens, in full, with two decimals or more: $0.15, $1.00, $0.0125.
 */
export const formatPrice = (price: number): string => `$${(price / PRICE_SCALE).toFixed(4).replace(/0{1,2}$/, '')}`;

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
