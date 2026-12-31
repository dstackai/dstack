import { useMemo } from 'react';
import { product } from 'product';

import { useAppSelector } from 'hooks';
import { useGetProjectQuery } from 'services/project';
import { useGetModelsQuery } from 'services/run';

import { selectUserData } from 'App/slice';

import { getProjectModels } from '../helpers';
import { useProjectImports } from '../hooks';
import { hasModelMetering } from './helpers';

/**
 * Loads the model that `projectName` has as `modelName`: the project's own model or one that it imports.
 */
export const useModel = (projectName: IProject['project_name'], modelName: IModel['name']) => {
    const userData = useAppSelector(selectUserData);

    const activeQuery = useGetModelsQuery({ project_name: projectName, only_active: true });
    const { imports, isFetching: isFetchingImports } = useProjectImports({ project_name: projectName });

    const currentModel = useMemo(
        () => getProjectModels(activeQuery.currentData ?? [], imports, projectName).find(({ name }) => name === modelName),
        [activeQuery.currentData, imports, projectName, modelName],
    );

    // A stopped model is only in the project's latest runs. They are slow to load, so they are requested
    // only once neither the active runs nor the imports have the model
    const latestQuery = useGetModelsQuery(
        { project_name: projectName },
        { skip: activeQuery.isFetching || isFetchingImports || !!activeQuery.error || !!currentModel },
    );

    // The user's role in the project tells whether the user gets the Metering tab
    const projectQuery = useGetProjectQuery({ name: projectName }, { skip: !product.hasBilling });

    const isLoading = activeQuery.isFetching || isFetchingImports || latestQuery.isFetching || projectQuery.isFetching;
    const error = isLoading ? undefined : (activeQuery.error ?? latestQuery.error);

    const model = useMemo(() => {
        if (isLoading || error) {
            return;
        }

        return (
            currentModel ??
            getProjectModels(latestQuery.currentData ?? [], [], projectName).find(({ name }) => name === modelName)
        );
    }, [isLoading, error, currentModel, latestQuery.currentData, projectName, modelName]);

    return {
        model,
        isLoading,
        error,
        // Not while a request runs, and not when one has failed
        isNotFound: !isLoading && !error && !model,
        hasMetering: !!model && !!projectQuery.currentData && hasModelMetering(model, [projectQuery.currentData], userData),
    } as const;
};
