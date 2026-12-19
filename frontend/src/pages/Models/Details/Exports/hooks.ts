import { useMemo } from 'react';
import { product } from 'product';

import { useAppSelector } from 'hooks';
import { useGetProjectExportPoliciesQuery, useGetProjectExportsQuery } from 'services/export';
import { useGetProjectsImportPoliciesQuery } from 'services/import';

import { selectUserData } from 'App/slice';

import { canListModelExports, getImporterProjectNames, getModelExports } from './helpers';

import { IModelExtended } from '../../List/types';

/**
 * Loads the model's exports and the projects that import the model through them, as far as the user can see
 * them. The user's projects and their import lists come from the page, which has loaded them for the model.
 * Where the server has billing, also loads the model's prices and quotas in the exports.
 */
export const useModelExports = (model: IModelExtended, projects: IProject[], projectsImports: TProjectImports[]) => {
    const userData = useAppSelector(selectUserData);

    const canListExports = canListModelExports(model, projects, userData);

    const exportsQuery = useGetProjectExportsQuery({ project_name: model.project_name }, { skip: !canListExports });

    // The members of the model's project get the policies of all its exports
    const exportPoliciesQuery = useGetProjectExportPoliciesQuery(
        { project_name: model.project_name },
        { skip: !product.hasBilling || !canListExports },
    );

    // Other users get the policies that apply to their own projects that import the model
    const importerProjectNames = useMemo(() => getImporterProjectNames(model, projectsImports), [model, projectsImports]);

    const importPoliciesQuery = useGetProjectsImportPoliciesQuery(
        { project_names: importerProjectNames },
        { skip: !product.hasBilling || canListExports || !importerProjectNames.length },
    );

    const isFetching = exportsQuery.isFetching || exportPoliciesQuery.isFetching || importPoliciesQuery.isFetching;
    const error = exportsQuery.error ?? exportPoliciesQuery.error ?? importPoliciesQuery.error;

    const modelExports = useMemo(() => {
        if (isFetching || error) {
            return [];
        }

        return getModelExports(model, canListExports ? exportsQuery.currentData : undefined, projectsImports, {
            exportPolicies: exportPoliciesQuery.currentData,
            // Without billing there are no policies, and a project is under every export it imports the model through
            importPolicies: product.hasBilling ? (importPoliciesQuery.currentData ?? []) : undefined,
        });
    }, [
        isFetching,
        error,
        model,
        canListExports,
        exportsQuery.currentData,
        exportPoliciesQuery.currentData,
        importPoliciesQuery.currentData,
        projectsImports,
    ]);

    return { modelExports, isLoading: isFetching, error } as const;
};
