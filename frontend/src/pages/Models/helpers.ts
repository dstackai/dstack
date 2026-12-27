import { sortBy as _sortBy, uniqBy as _uniqBy } from 'lodash';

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

    if (!model.endpoint.base_url) {
        return 'not_available';
    }

    // An older server doesn't say whether a replica is ready
    return model.endpoint.ready === false ? 'provisioning' : 'active';
};

/**
 * The models of a project: the models of its runs, `models`, and the models of its import list. A name is one model,
 * the one that answers under it at the project's endpoint: an active model before one that is provisioning,
 * the project's own model before an imported one, and a later run before an earlier one, as `models` have them.
 */
export const getProjectModels = (
    models: IModelExtended[],
    imports: IImport[],
    projectName: IProject['project_name'],
): IModelExtended[] => {
    const importedModels = imports.flatMap(({ export: { project_name, exported_models } }) =>
        exported_models.map(
            ({ name, ...endpoint }): IModelExtended => ({
                name,
                project_name,
                endpoint: { project_name: projectName, ...endpoint },
            }),
        ),
    );

    return _uniqBy(
        _sortBy(
            [...models, ...importedModels],
            (model) => MODEL_STATUSES.indexOf(getModelStatus(model)),
            (model) => !model.run,
        ),
        'name',
    );
};

/**
 * The region of the gateway that serves the model. An imported model has it from the import list.
 * A project's own model is on the gateway whose domain its URL is on.
 */
export const getModelRegion = (model: IModelExtended, gateways: IGateway[] = []) => {
    const { base_url, gateway_region } = model.endpoint;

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
