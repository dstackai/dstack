import { product } from 'product';

import { useGetProjectsImportsQuery } from 'services/import';

import { TModelsFilters } from './List/types';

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
