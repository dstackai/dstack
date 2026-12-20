import { useMemo } from 'react';
import { product } from 'product';

import { useGetProjectsImportsQuery } from 'services/import';
import { useGetModelsQuery } from 'services/run';

import { IModelExtended, TModelsFilters } from './List/types';

/**
 * Loads the models of the runs of the filter's project: of every active run and, where `needsLatestRuns` says so,
 * of the latest runs too. The latest runs have the models that no active run has, the stopped ones.
 * `needsLatestRuns` gets the models of the active runs once they are loaded.
 */
export const useRunModels = (filters: TModelsFilters, needsLatestRuns: (activeModels?: IModelExtended[]) => boolean) => {
    const skip = !filters.project_name;
    const activeQuery = useGetModelsQuery({ ...filters, only_active: true }, { skip });
    const activeModels = activeQuery.isFetching ? undefined : activeQuery.currentData;
    const latestQuery = useGetModelsQuery(filters, { skip: skip || !needsLatestRuns(activeModels) });

    const models = useMemo(
        () => [...(activeQuery.currentData ?? []), ...(latestQuery.currentData ?? [])],
        [activeQuery.currentData, latestQuery.currentData],
    );

    const refetch = () => {
        activeQuery.refetch();

        // A skipped query can't be refetched
        if (!latestQuery.isUninitialized) {
            latestQuery.refetch();
        }
    };

    return {
        models,
        isFetching: activeQuery.isFetching || latestQuery.isFetching,
        error: activeQuery.error ?? latestQuery.error,
        refetch,
    } as const;
};

/**
 * Loads the import list of the filter's project.
 * An imported model has no user, so a filter by user leaves the imported models out.
 * Exports exist only where the server enables them. Elsewhere there are no imports, and nothing is requested.
 */
export const useProjectImports = (filters: TModelsFilters) => {
    const importsQuery = useGetProjectsImportsQuery(
        { project_names: [filters.project_name ?? ''] },
        { skip: !product.hasExports || !filters.project_name || !!filters.username },
    );

    const refetch = () => {
        // A skipped query can't be refetched
        if (!importsQuery.isUninitialized) {
            importsQuery.refetch();
        }
    };

    return {
        imports: importsQuery.currentData?.[0]?.imports ?? [],
        isFetching: importsQuery.isFetching,
        refetch,
    } as const;
};
