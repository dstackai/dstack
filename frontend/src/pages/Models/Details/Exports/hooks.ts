import { useMemo } from 'react';
import { product } from 'product';

import { useGetProjectExportPoliciesQuery, useGetProjectExportsQuery } from 'services/export';

import { getModelExports } from './helpers';

import { IModelExtended } from '../../List/types';

/**
 * Loads the exports of a model that the project deploys, with the projects that import the model through them.
 * Where the server has billing, also loads the model's prices and quotas in the exports.
 */
export const useModelExports = (model: IModelExtended) => {
    const exportsQuery = useGetProjectExportsQuery({ project_name: model.project_name });

    const exportPoliciesQuery = useGetProjectExportPoliciesQuery(
        { project_name: model.project_name },
        { skip: !product.hasBilling },
    );

    const isFetching = exportsQuery.isFetching || exportPoliciesQuery.isFetching;
    const error = exportsQuery.error ?? exportPoliciesQuery.error;

    const modelExports = useMemo(() => {
        if (isFetching || error) {
            return [];
        }

        return getModelExports(model, exportsQuery.currentData ?? [], exportPoliciesQuery.currentData);
    }, [isFetching, error, model, exportsQuery.currentData, exportPoliciesQuery.currentData]);

    return { modelExports, isLoading: isFetching, error } as const;
};
