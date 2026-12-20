import { groupBy as _groupBy, sortBy as _sortBy, uniqBy as _uniqBy } from 'lodash';

import { isValidUrl } from 'libs';

import { finishedJobs } from 'pages/Runs/constants';

import { IModelEndpoint, IModelExtended, TModelStatus } from './List/types';

export const getModelGateway = (baseUrl?: IModelEndpoint['base_url']) => {
    if (!baseUrl) {
        return '';
    }

    if (isValidUrl(baseUrl)) {
        return baseUrl;
    }

    return document.location.origin + baseUrl;
};

/**
 * Merges the models of a project's runs and the models that it imports, so that a model shows once.
 * A model is the project that runs it and its name. It takes the first of its runs that isn't finished, else its latest run:
 * `models` have the latest run first.
 */
export const mergeModels = (models: IModelExtended[], projectsImports: TProjectImports[]): IModelExtended[] => {
    const importedModels = projectsImports.flatMap(({ project_name, imports }) =>
        imports.flatMap(({ export: { project_name: exportProjectName, exported_models } }) =>
            exported_models.map(
                ({ name, ...endpoint }): IModelExtended => ({
                    name,
                    project_name: exportProjectName,
                    endpoints: [{ project_name, ...endpoint }],
                }),
            ),
        ),
    );

    const modelGroups = _groupBy([...models, ...importedModels], ({ project_name, name }) => `${project_name}/${name}`);

    return Object.values(modelGroups).map((sameModels) => {
        // A finished run has the status of its latest job submission
        const model = sameModels.find(({ run }) => run && !finishedJobs.includes(run.status)) ?? sameModels[0];

        return {
            ...model,
            endpoints: _uniqBy(
                [model, ...sameModels].flatMap(({ endpoints }) => endpoints),
                'project_name',
            ),
        };
    });
};

const MODEL_STATUSES: TModelStatus[] = ['active', 'provisioning', 'not_available'];

/**
 * A model is active once a replica that serves it is ready, and provisioning until then. A project's own model is
 * not available once its run is finished or terminating, an imported one while its import list gives it no URL.
 */
export const getModelStatus = (model: IModelExtended): TModelStatus => {
    if (model.run) {
        if (model.run.status === 'terminating' || finishedJobs.includes(model.run.status)) {
            return 'not_available';
        }

        return model.run.ready ? 'active' : 'provisioning';
    }

    const endpoint = model.endpoints.find(({ base_url }) => base_url);

    if (!endpoint) {
        return 'not_available';
    }

    // An older server doesn't say whether a replica is ready
    return endpoint.ready === false ? 'provisioning' : 'active';
};

/**
 * The models of one project, one for a name: the model that answers under the name at the project's endpoint.
 * That is an active model before one that is provisioning, and the project's own model before an imported one.
 */
export const getProjectModels = (models: IModelExtended[], projectsImports: TProjectImports[]): IModelExtended[] =>
    _uniqBy(
        _sortBy(
            mergeModels(models, projectsImports),
            (model) => MODEL_STATUSES.indexOf(getModelStatus(model)),
            (model) => !model.run,
        ),
        'name',
    );

/**
 * The region of the gateway that serves the model. An imported model has it from the import list.
 * A project's own model is on the gateway whose domain its URL is on.
 */
export const getModelRegion = (model: IModelExtended, gateways: IGateway[] = []) => {
    const { base_url, gateway_region } = model.endpoints[0] ?? {};

    if (gateway_region || !base_url || !isValidUrl(base_url)) {
        return gateway_region;
    }

    return gateways.find(
        ({ wildcard_domain }) =>
            wildcard_domain &&
            new URL(base_url).hostname ===
                `gateway.${wildcard_domain.replace(/^\*\./, '').replace(/\$\{\{\s*run\.project_name\s*\}\}/, model.project_name)}`.toLowerCase(),
    )?.configuration.region;
};
