import { useMemo } from 'react';
import { product } from 'product';

import { useAppSelector } from 'hooks';
import { useGetProjectQuery } from 'services/project';

import { selectUserData } from 'App/slice';

import { getProjectModels } from '../helpers';
import { useProjectsImports, useRunModels } from '../hooks';
import { hasModelMetering } from './helpers';

/**
 * Loads the model that `projectName` has as `modelName`: the project's own model or one that it imports.
 */
export const useModel = (projectName: IProject['project_name'], modelName: IModel['name']) => {
    const userData = useAppSelector(selectUserData);

    // A project's own model comes from an active run or, when no active run has it, from the project's latest runs
    const runModels = useRunModels(
        { project_name: projectName },
        (activeModels) => !!activeModels && !activeModels.some(({ name }) => name === modelName),
    );

    const imports = useProjectsImports({ project_name: projectName });
    // The user's role in the project tells whether the user gets the Metering tab
    const projectQuery = useGetProjectQuery({ name: projectName }, { skip: !product.hasBilling });

    const isLoading = runModels.isFetching || imports.isFetching || projectQuery.isFetching;
    const error = isLoading ? undefined : runModels.error;

    const model = useMemo(() => {
        if (isLoading || error) {
            return;
        }

        return getProjectModels(runModels.models, imports.projectsImports).find(({ name }) => name === modelName);
    }, [isLoading, error, runModels.models, imports.projectsImports, modelName]);

    return {
        model,
        isLoading,
        error,
        // Not while a request runs, and not when one has failed
        isNotFound: !isLoading && !error && !model,
        hasMetering: !!model && !!projectQuery.currentData && hasModelMetering(model, [projectQuery.currentData], userData),
    } as const;
};
