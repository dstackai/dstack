import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';

import type { PropertyFilterProps, ToggleProps } from 'components';
import { Button, ListEmptyMessage } from 'components';

import { useAppSelector, useLocalStorageState } from 'hooks';
import {
    getNamePatternFilterRequestParams,
    requestParamsToTokens,
    tokensToRequestParams,
    tokensToSearchParams,
} from 'libs/filters';
import { useGetProjectsQuery, useLazyGetProjectsQuery } from 'services/project';
import { useLazyGetUserListQuery } from 'services/user';

import { selectUserName } from 'App/slice';

import { TModelsFilters } from './types';

export const useEmptyMessages = ({
    clearFilter,
    isDisabledClearFilter,
}: {
    clearFilter?: () => void;
    isDisabledClearFilter?: boolean;
}) => {
    const { t } = useTranslation();

    const renderEmptyMessage = useCallback<() => React.ReactNode>(() => {
        return (
            <ListEmptyMessage title={t('models.empty_message_title')} message={t('models.empty_message_text')}>
                <Button disabled={isDisabledClearFilter} onClick={clearFilter}>
                    {t('common.clearFilter')}
                </Button>
            </ListEmptyMessage>
        );
    }, [clearFilter, isDisabledClearFilter]);

    const renderNoMatchMessage = useCallback<() => React.ReactNode>(() => {
        return (
            <ListEmptyMessage title={t('models.nomatch_message_title')} message={t('models.nomatch_message_text')}>
                <Button disabled={isDisabledClearFilter} onClick={clearFilter}>
                    {t('common.clearFilter')}
                </Button>
            </ListEmptyMessage>
        );
    }, [clearFilter, isDisabledClearFilter]);

    return { renderEmptyMessage, renderNoMatchMessage } as const;
};

type RequestParamsKeys = keyof TModelsFilters;

const filterKeys: Record<string, RequestParamsKeys> = {
    PROJECT_NAME: 'project_name',
    USER_NAME: 'username',
};

const limit = 100;

export const useFilters = () => {
    const [searchParams, setSearchParams] = useSearchParams();
    const [onlyActive, setOnlyActive] = useLocalStorageState('model-list-filter-only-active', true);
    // The page shows the models of one project. Its project is remembered, as on the Offers page
    const [rememberedProject, setRememberedProject] = useLocalStorageState<string | null>('project-filter-project_name', null);
    const propertyFilterRef = useRef<PropertyFilterProps.Ref>(null);
    const projectIsRestored = useRef(false);
    const userName = useAppSelector(selectUserName);
    const { data: projectsData } = useGetProjectsQuery({ username: userName ?? '', limit: 2 }, { skip: !userName });
    const [filteringOptions, setFilteringOptions] = useState<PropertyFilterProps.FilteringOption[]>([]);
    const [filteringStatusType, setFilteringStatusType] = useState<PropertyFilterProps.StatusType | undefined>();
    const [getProjects] = useLazyGetProjectsQuery();
    const [getUsers] = useLazyGetUserListQuery();

    const [propertyFilterQuery, setPropertyFilterQuery] = useState<PropertyFilterProps.Query>(() =>
        requestParamsToTokens<RequestParamsKeys>({ searchParams, filterKeys }),
    );

    const filteringProperties = [
        {
            key: filterKeys.PROJECT_NAME,
            operators: ['='],
            propertyLabel: 'Project',
            groupValuesLabel: 'Project values',
        },
        {
            key: filterKeys.USER_NAME,
            operators: ['='],
            propertyLabel: 'User',
            groupValuesLabel: 'User values',
        },
    ];

    const setQuery = ({ tokens, operation }: PropertyFilterProps.Query) => {
        const filteredTokens = tokens.filter((token, tokenIndex) => {
            return !tokens.some((item, index) => token.propertyKey === item.propertyKey && index > tokenIndex);
        });

        setSearchParams(tokensToSearchParams<RequestParamsKeys>(filteredTokens));

        setPropertyFilterQuery({
            operation,
            tokens: filteredTokens,
        });
    };

    const onChangePropertyFilter: PropertyFilterProps['onChange'] = ({ detail }) => setQuery(detail);

    const isProjectToken = ({ propertyKey }: PropertyFilterProps.Token) => propertyKey === filterKeys.PROJECT_NAME;

    // Keeps the project
    const clearFilter = () => setQuery({ ...propertyFilterQuery, tokens: propertyFilterQuery.tokens.filter(isProjectToken) });

    const onChangeOnlyActive: ToggleProps['onChange'] = ({ detail }) => {
        setOnlyActive(detail.checked);
    };

    const filteringRequestParams = useMemo(() => {
        return tokensToRequestParams<RequestParamsKeys>({
            tokens: propertyFilterQuery.tokens,
        }) as TModelsFilters;
    }, [propertyFilterQuery]);

    const projectName = filteringRequestParams.project_name;

    useEffect(() => {
        if (projectName) {
            projectIsRestored.current = true;
            setRememberedProject(projectName);
        } else if (!projectIsRestored.current && (rememberedProject || projectsData)) {
            projectIsRestored.current = true;

            // The remembered project, else the user's only one
            const restoredProject = rememberedProject ?? (projectsData?.data.length === 1 && projectsData.data[0].project_name);

            if (restoredProject) {
                setQuery({
                    ...propertyFilterQuery,
                    tokens: [
                        ...propertyFilterQuery.tokens,
                        { operator: '=', propertyKey: filterKeys.PROJECT_NAME, value: restoredProject },
                    ],
                });

                return;
            }

            // Otherwise the user picks one. Cloudscape only exposes focus: entering "Project = " opens the list of projects
            propertyFilterRef.current?.focus();

            const input = document.activeElement;

            if (input instanceof HTMLInputElement) {
                Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'Project = ');
                input.dispatchEvent(new Event('input', { bubbles: true }));
            }
        }
    }, [projectName, projectsData]);

    const handleLoadItems: PropertyFilterProps['onLoadItems'] = async ({ detail: { filteringProperty, filteringText } }) => {
        setFilteringOptions([]);

        setFilteringStatusType('loading');

        if (filteringProperty?.key === filterKeys.PROJECT_NAME) {
            await getProjects(getNamePatternFilterRequestParams(filteringText, limit))
                .unwrap()
                .then(({ data }) =>
                    data.map(({ project_name }) => ({
                        propertyKey: filterKeys.PROJECT_NAME,
                        value: project_name,
                    })),
                )
                .then(setFilteringOptions);
        }

        if (filteringProperty?.key === filterKeys.USER_NAME) {
            await getUsers(getNamePatternFilterRequestParams(filteringText, limit))
                .unwrap()
                .then(({ data }) =>
                    data.map(({ username }) => ({
                        propertyKey: filterKeys.USER_NAME,
                        value: username,
                    })),
                )
                .then(setFilteringOptions);
        }

        setFilteringStatusType(undefined);
    };

    return {
        filteringRequestParams,
        clearFilter,
        isDisabledClearFilter: propertyFilterQuery.tokens.every(isProjectToken),
        propertyFilterRef,
        propertyFilterQuery,
        onChangePropertyFilter,
        filteringOptions,
        filteringProperties,
        onlyActive,
        onChangeOnlyActive,
        filteringStatusType,
        handleLoadItems,
    } as const;
};
