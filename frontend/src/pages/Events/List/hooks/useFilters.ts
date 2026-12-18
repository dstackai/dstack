import { useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { omit } from 'lodash';

import type { PropertyFilterProps } from 'components';

import {
    EMPTY_QUERY,
    getNamePatternFilterRequestParams,
    requestParamsToTokens,
    tokensToRequestParams,
    tokensToSearchParams,
} from 'libs/filters';
import { useLazyGetProjectsQuery } from 'services/project';
import { useLazyGetUserListQuery } from 'services/user';

import { filterLastElementByPrefix } from '../helpers';

type RequestParamsKeys = keyof TEventListFilters;

const filterKeys: Record<string, RequestParamsKeys> = {
    TARGET_PROJECTS: 'target_projects',
    TARGET_USERS: 'target_users',
    TARGET_FLEETS: 'target_fleets',
    TARGET_INSTANCES: 'target_instances',
    TARGET_RUNS: 'target_runs',
    TARGET_JOBS: 'target_jobs',
    TARGET_VOLUMES: 'target_volumes',
    TARGET_GATEWAYS: 'target_gateways',
    TARGET_GATEWAY_REPLICAS: 'target_gateway_replicas',
    TARGET_SECRETS: 'target_secrets',
    TARGET_PRESETS: 'target_presets',
    WITHIN_PROJECTS: 'within_projects',
    WITHIN_FLEETS: 'within_fleets',
    WITHIN_RUNS: 'within_runs',
    WITHIN_GATEWAYS: 'within_gateways',
    INCLUDE_TARGET_TYPES: 'include_target_types',
    ACTORS: 'actors',
};

const onlyOneFilterGroupPrefixes = ['target_', 'within_'];

const multipleChoiseKeys: RequestParamsKeys[] = [
    'target_projects',
    'target_users',
    'target_fleets',
    'target_instances',
    'target_runs',
    'target_jobs',
    'target_volumes',
    'target_gateways',
    'target_gateway_replicas',
    'target_secrets',
    'target_presets',
    'within_projects',
    'within_fleets',
    'within_runs',
    'within_gateways',
    'include_target_types',
    'actors',
];

const targetTypes = [
    { label: 'Project', value: 'project' },
    { label: 'User', value: 'user' },
    { label: 'Fleet', value: 'fleet' },
    { label: 'Instance', value: 'instance' },
    { label: 'Run', value: 'run' },
    { label: 'Job', value: 'job' },
    { label: 'Volume', value: 'volume' },
    { label: 'Gateway', value: 'gateway' },
    { label: 'Gateway replica', value: 'gateway-replica' },
    { label: 'Secret', value: 'secret' },
    { label: 'Preset', value: 'preset' },
];

const baseFilteringProperties = [
    {
        key: filterKeys.TARGET_PROJECTS,
        operators: ['='],
        propertyLabel: 'Target projects',
        groupValuesLabel: 'Project ids',
    },
    {
        key: filterKeys.TARGET_USERS,
        operators: ['='],
        propertyLabel: 'Target users',
        groupValuesLabel: 'User ids',
    },
    {
        key: filterKeys.TARGET_FLEETS,
        operators: ['='],
        propertyLabel: 'Target fleet IDs',
        groupValuesLabel: 'Fleet ids',
    },
    {
        key: filterKeys.TARGET_INSTANCES,
        operators: ['='],
        propertyLabel: 'Target instance IDs',
        groupValuesLabel: 'Instance ids',
    },
    {
        key: filterKeys.TARGET_RUNS,
        operators: ['='],
        propertyLabel: 'Target run IDs',
        groupValuesLabel: 'Run ids',
    },
    {
        key: filterKeys.TARGET_JOBS,
        operators: ['='],
        propertyLabel: 'Target job IDs',
        groupValuesLabel: 'Job ids',
    },
    {
        key: filterKeys.TARGET_VOLUMES,
        operators: ['='],
        propertyLabel: 'Target volume IDs',
        groupValuesLabel: 'Volume ids',
    },
    {
        key: filterKeys.TARGET_GATEWAYS,
        operators: ['='],
        propertyLabel: 'Target gateway IDs',
        groupValuesLabel: 'Gateway ids',
    },
    {
        key: filterKeys.TARGET_GATEWAY_REPLICAS,
        operators: ['='],
        propertyLabel: 'Target gateway replica IDs',
        groupValuesLabel: 'Gateway replica ids',
    },
    {
        key: filterKeys.TARGET_SECRETS,
        operators: ['='],
        propertyLabel: 'Target secret IDs',
        groupValuesLabel: 'Secret ids',
    },
    {
        key: filterKeys.TARGET_PRESETS,
        operators: ['='],
        propertyLabel: 'Target preset IDs',
        groupValuesLabel: 'Preset ids',
    },

    {
        key: filterKeys.WITHIN_PROJECTS,
        operators: ['='],
        propertyLabel: 'Within projects',
        groupValuesLabel: 'Project ids',
    },

    {
        key: filterKeys.WITHIN_FLEETS,
        operators: ['='],
        propertyLabel: 'Within fleet IDs',
        groupValuesLabel: 'Fleet ids',
    },

    {
        key: filterKeys.WITHIN_RUNS,
        operators: ['='],
        propertyLabel: 'Within run IDs',
        groupValuesLabel: 'Run ids',
    },

    {
        key: filterKeys.WITHIN_GATEWAYS,
        operators: ['='],
        propertyLabel: 'Within gateway IDs',
        groupValuesLabel: 'Gateway ids',
    },

    {
        key: filterKeys.INCLUDE_TARGET_TYPES,
        operators: ['='],
        propertyLabel: 'Target types',
        groupValuesLabel: 'Target type values',
    },

    {
        key: filterKeys.ACTORS,
        operators: ['='],
        propertyLabel: 'Actors',
        groupValuesLabel: 'User names',
    },
];

const limit = 100;

export const useFilters = ({
    permanentFilters,
    withSearchParams,
}: {
    permanentFilters?: Partial<TEventListFilters>;
    withSearchParams?: boolean;
}) => {
    const [searchParams, setSearchParams] = useSearchParams();
    const [dynamicFilteringOptions, setDynamicFilteringOptions] = useState<PropertyFilterProps.FilteringOption[]>([]);
    const [filteringStatusType, setFilteringStatusType] = useState<PropertyFilterProps.StatusType | undefined>();
    const [getProjects] = useLazyGetProjectsQuery();
    const [getUsers] = useLazyGetUserListQuery();

    const [propertyFilterQuery, setPropertyFilterQuery] = useState<PropertyFilterProps.Query>(() =>
        requestParamsToTokens<RequestParamsKeys>({ searchParams, filterKeys }),
    );

    const filteringOptions = useMemo(() => {
        const options: PropertyFilterProps.FilteringOption[] = [...dynamicFilteringOptions];

        targetTypes?.forEach((targetType) => {
            options.push({
                propertyKey: filterKeys.INCLUDE_TARGET_TYPES,
                label: targetType.label,
                value: targetType.value,
            });
        });

        return options;
    }, [dynamicFilteringOptions]);

    const setSearchParamsHandle = ({ tokens }: { tokens: PropertyFilterProps.Query['tokens'] }) => {
        setSearchParams((prevSearchParams) => {
            const searchParams = tokensToSearchParams<RequestParamsKeys>(tokens);
            const filterKeysValues: string[] = Object.values(filterKeys);

            // Keep search params that are not managed by the property filter, e.g. the sort order and time range
            prevSearchParams.forEach((value, key) => {
                if (!filterKeysValues.includes(key)) {
                    searchParams.append(key, value);
                }
            });

            return searchParams;
        });
    };

    const clearFilter = () => {
        if (withSearchParams) {
            setSearchParamsHandle({ tokens: [] });
        }
        setPropertyFilterQuery(EMPTY_QUERY);
    };

    const onChangePropertyFilterHandle = ({ tokens, operation }: PropertyFilterProps.Query) => {
        let filteredTokens: PropertyFilterProps.Query['tokens'] = tokens;

        onlyOneFilterGroupPrefixes.forEach((prefix) => {
            try {
                filteredTokens = filterLastElementByPrefix(filteredTokens, prefix);
            } catch (_) {
                console.error(_);
            }
        });

        if (withSearchParams) {
            setSearchParamsHandle({ tokens: filteredTokens });
        }

        setPropertyFilterQuery({
            operation,
            tokens: filteredTokens,
        });
    };

    const onChangePropertyFilter: PropertyFilterProps['onChange'] = ({ detail }) => {
        onChangePropertyFilterHandle(detail);
    };

    const filteringProperties = useMemo(() => {
        const permanentFiltersKeysMap = new Map<string, string>();

        for (const prefix of onlyOneFilterGroupPrefixes) {
            const permanentFilterKey = Object.keys(permanentFilters ?? {}).find((filterKey) => filterKey.startsWith(prefix));

            if (permanentFilterKey) {
                permanentFiltersKeysMap.set(prefix, permanentFilterKey);
            }
        }

        if (permanentFiltersKeysMap.size === 0) {
            return baseFilteringProperties;
        }

        return baseFilteringProperties.filter(({ key }) => {
            const propertyPrefix = onlyOneFilterGroupPrefixes.find((prefix) => key.startsWith(prefix));

            if (!propertyPrefix) {
                return true;
            }

            if (permanentFiltersKeysMap.has(propertyPrefix)) {
                return key === permanentFiltersKeysMap.get(propertyPrefix);
            }

            return true;
        });
    }, [permanentFilters]);

    const filteringRequestParams = useMemo(() => {
        const params = tokensToRequestParams<RequestParamsKeys>({
            tokens: propertyFilterQuery.tokens,
            arrayFieldKeys: multipleChoiseKeys,
        });

        const filterParamsWithPermanentFitters = (filterKey: RequestParamsKeys): string[] => {
            let paramsFilter = params[filterKey] ?? '';
            const permanentFilter = permanentFilters?.[filterKey] ?? '';

            if (!Array.isArray(paramsFilter) && typeof paramsFilter === 'object') {
                paramsFilter = '';
            }

            if (Array.isArray(paramsFilter) && Array.isArray(permanentFilter)) {
                return [...paramsFilter, ...permanentFilter];
            }

            if (Array.isArray(paramsFilter) && !Array.isArray(permanentFilter)) {
                return [...paramsFilter, permanentFilter];
            }

            if (!Array.isArray(paramsFilter) && Array.isArray(permanentFilter)) {
                return [paramsFilter, ...permanentFilter];
            }

            // eslint-disable-next-line @typescript-eslint/ban-ts-comment
            // @ts-expect-error
            return [paramsFilter, permanentFilter];
        };

        const targetProjects = filterParamsWithPermanentFitters(filterKeys.TARGET_PROJECTS).filter(Boolean);

        const withInProjects = filterParamsWithPermanentFitters(filterKeys.WITHIN_PROJECTS).filter(Boolean);

        const targetUsers = filterParamsWithPermanentFitters(filterKeys.TARGET_USERS).filter(Boolean);

        const actors = filterParamsWithPermanentFitters(filterKeys.ACTORS).filter(Boolean);

        const includeTargetTypes = filterParamsWithPermanentFitters(filterKeys.INCLUDE_TARGET_TYPES).filter(Boolean);

        const mappedFields = {
            ...(targetProjects?.length
                ? {
                      [filterKeys.TARGET_PROJECTS]: targetProjects,
                  }
                : {}),
            ...(withInProjects?.length
                ? {
                      [filterKeys.WITHIN_PROJECTS]: withInProjects,
                  }
                : {}),

            ...(targetUsers?.length
                ? {
                      [filterKeys.TARGET_USERS]: targetUsers,
                  }
                : {}),

            ...(actors?.length
                ? {
                      [filterKeys.ACTORS]: actors,
                  }
                : {}),

            ...(includeTargetTypes?.length
                ? {
                      [filterKeys.INCLUDE_TARGET_TYPES]: includeTargetTypes,
                  }
                : {}),
        };

        return {
            ...omit(params, [
                filterKeys.TARGET_PROJECTS,
                filterKeys.WITHIN_PROJECTS,
                filterKeys.TARGET_USERS,
                filterKeys.ACTORS,
                filterKeys.INCLUDE_TARGET_TYPES,
            ]),
            ...permanentFilters,
            ...mappedFields,
        } as TEventListFilters;
    }, [propertyFilterQuery, permanentFilters]);

    const handleLoadItems: PropertyFilterProps['onLoadItems'] = async ({ detail: { filteringProperty, filteringText } }) => {
        setDynamicFilteringOptions([]);

        setFilteringStatusType('loading');

        if (filteringProperty?.key === filterKeys.TARGET_PROJECTS || filteringProperty?.key === filterKeys.WITHIN_PROJECTS) {
            await getProjects(getNamePatternFilterRequestParams(filteringText, limit))
                .unwrap()
                .then(({ data }) =>
                    data.map(({ project_name, project_id }) => ({
                        propertyKey: filteringProperty?.key,
                        label: project_name,
                        value: project_id,
                        hiddenValue: 'test',
                    })),
                )
                .then(setDynamicFilteringOptions);
        }

        if (filteringProperty?.key === filterKeys.TARGET_USERS || filteringProperty?.key === filterKeys.ACTORS) {
            await getUsers(getNamePatternFilterRequestParams(filteringText, limit))
                .unwrap()
                .then(({ data }) =>
                    data.map(({ username, id }) => ({
                        propertyKey: filteringProperty?.key,
                        label: username,
                        value: id,
                        hiddenValue: 'test2',
                    })),
                )
                .then(setDynamicFilteringOptions);
        }

        setFilteringStatusType(undefined);
    };

    return {
        filteringRequestParams,
        clearFilter,
        propertyFilterQuery,
        onChangePropertyFilter,
        filteringOptions,
        filteringProperties,
        filteringStatusType,
        handleLoadItems,
    } as const;
};
