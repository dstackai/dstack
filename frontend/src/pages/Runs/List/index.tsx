import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { Button, ButtonWithConfirmation, Header, Loader, PropertyFilter, SpaceBetween, Table, Toggle } from 'components';

import { DEFAULT_TABLE_PAGE_SIZE } from 'consts';
import { useBreadcrumbs, useCollection, useInfiniteScroll } from 'hooks';
import { useNewestProjectWithoutFleets } from 'hooks/useCheckingForFleetsInProjectsOfMember';
import { ROUTES } from 'routes';
import { useGetRunsQuery, useLazyGetRunsQuery } from 'services/run';

import { NoFleetProjectAlert } from 'pages/Project/components/NoFleetProjectAlert';
import { useHasNoProjects } from 'pages/Project/components/NoProjectsMessage';

import { useRunListPreferences } from './Preferences/useRunListPreferences';
import { getRunListItemId, getRunListJobs, isRunListJob } from './helpers';
import {
    useAbortRuns,
    useColumnsDefinitions,
    useDeleteRuns,
    useDisabledStatesForButtons,
    useEmptyMessages,
    useFilters,
    useStopRuns,
} from './hooks';
import { Preferences } from './Preferences';

import { TRunListItem } from './types';

import styles from './styles.module.scss';

export const RunList: React.FC = () => {
    const { t } = useTranslation();
    const [preferences] = useRunListPreferences();
    const navigate = useNavigate();
    const hasNoProjects = useHasNoProjects();
    const [expandedRunIds, setExpandedRunIds] = useState<string[]>([]);

    useBreadcrumbs([
        {
            text: t('projects.runs'),
            href: ROUTES.RUNS.LIST,
        },
    ]);

    const {
        clearFilter,
        propertyFilterQuery,
        onChangePropertyFilter,
        filteringOptions,
        filteringProperties,
        filteringRequestParams,
        onlyActive,
        onChangeOnlyActive,
        filteringStatusType,
        handleLoadItems,
    } = useFilters();
    const projectDontHasFleet = useNewestProjectWithoutFleets();

    const { data, isLoading, refreshList, isLoadingMore } = useInfiniteScroll<IRun, TRunsRequestParams>({
        useLazyQuery: useLazyGetRunsQuery,
        args: { ...filteringRequestParams, limit: DEFAULT_TABLE_PAGE_SIZE, job_submissions_limit: 1 },
        getPaginationParams: (lastRun) => ({ prev_submitted_at: lastRun.submitted_at }),
    });

    const { stopRuns, isStopping } = useStopRuns();
    const { abortRuns, isAborting } = useAbortRuns();
    const {
        // deleteRuns,
        isDeleting,
    } = useDeleteRuns();

    const { columns } = useColumnsDefinitions();

    const hasNoOtherFilters = Object.keys(filteringRequestParams).length <= 1;
    const isDisabledClearFilter = hasNoOtherFilters && !filteringRequestParams.only_active;
    const isOnlyActiveFilter = hasNoOtherFilters && !!filteringRequestParams.only_active;

    // "Active runs" is on by default, so an empty list under it alone doesn't say whether the user has any runs.
    const { data: anyRuns } = useGetRunsQuery(
        { limit: 1, only_active: false, job_submissions_limit: 0 },
        { skip: !isOnlyActiveFilter || isLoading || data.length > 0 },
    );

    const { renderEmptyMessage, renderNoMatchMessage } = useEmptyMessages({
        clearFilter,
        hasNoRuns: !data.length && (isDisabledClearFilter || (isOnlyActiveFilter && anyRuns?.length === 0)),
        isDisabledClearFilter,
    });

    const { items, actions, collectionProps } = useCollection<TRunListItem>(data ?? [], {
        filtering: {
            empty: renderEmptyMessage(),
            noMatch: renderNoMatchMessage(),
        },
        selection: {},
    });

    // Job rows can't be selected.
    const selectedItems = (collectionProps.selectedItems ?? []).filter((item): item is IRun => !isRunListJob(item));

    const {
        isDisabledAbortButton,
        isDisabledStopButton,
        // isDisabledDeleteButton
    } = useDisabledStatesForButtons({
        selectedRuns: selectedItems,
        isStopping,
        isAborting,
        isDeleting,
    });

    const abortClickHandle = () => {
        if (!selectedItems.length) return;

        abortRuns(selectedItems).then(() => actions.setSelectedItems([]));
    };

    const stopClickHandle = () => {
        if (!selectedItems.length) return;

        stopRuns(selectedItems).then(() => actions.setSelectedItems([]));
    };

    // const deleteClickHandle = () => {
    //     if (!selectedItems?.length) return;
    //
    //     deleteRuns([...selectedItems]).catch(console.log);
    // };

    const launchHandle = () => {
        const projectName = filteringRequestParams.project_name;
        navigate(
            typeof projectName === 'string'
                ? `${ROUTES.RUNS.LAUNCH}?${new URLSearchParams({ project_name: projectName })}`
                : ROUTES.RUNS.LAUNCH,
        );
    };

    return (
        <Table
            {...collectionProps}
            variant="full-page"
            columnDefinitions={columns}
            items={items}
            trackBy={getRunListItemId}
            loading={isLoading}
            loadingText={t('common.loading')}
            selectionType="multi"
            isItemDisabled={isRunListJob}
            expandableRows={{
                getItemChildren: (item) => (isRunListJob(item) ? [] : getRunListJobs(item)),
                isItemExpandable: (item) => !isRunListJob(item) && item.jobs.length > 1,
                expandedItems: items.filter((item) => expandedRunIds.includes(getRunListItemId(item))),
                onExpandableItemToggle: ({ detail }) =>
                    setExpandedRunIds((currentIds) =>
                        detail.expanded
                            ? [...currentIds, getRunListItemId(detail.item)]
                            : currentIds.filter((id) => id !== getRunListItemId(detail.item)),
                    ),
            }}
            stickyHeader={true}
            stickyColumns={{ first: 1 }}
            columnDisplay={preferences.contentDisplay}
            preferences={<Preferences />}
            header={
                <>
                    <NoFleetProjectAlert
                        className={styles.noFleetAlert}
                        projectName={projectDontHasFleet ?? ''}
                        show={!!projectDontHasFleet}
                        dismissible={true}
                    />
                    <Header
                        variant="awsui-h1-sticky"
                        actions={
                            <SpaceBetween size="xs" direction="horizontal">
                                <Button
                                    variant="primary"
                                    onClick={launchHandle}
                                    // Launch needs a project: the user's own, or the one in the filter.
                                    disabled={hasNoProjects && !filteringRequestParams.project_name}
                                >
                                    {t('runs.launch_button')}
                                </Button>

                                <ButtonWithConfirmation
                                    variant="danger-normal"
                                    formAction="none"
                                    onClick={abortClickHandle}
                                    disabled={isDisabledAbortButton}
                                    confirmTitle={t('projects.run.abort_confirm_title', { count: selectedItems.length })}
                                    confirmContent={t('projects.run.abort_confirm_message', {
                                        count: selectedItems.length,
                                        name: selectedItems[0]?.run_spec.run_name,
                                    })}
                                    confirmButtonLabel={t('common.abort')}
                                >
                                    {t('common.abort')}
                                </ButtonWithConfirmation>

                                <ButtonWithConfirmation
                                    variant="danger-normal"
                                    formAction="none"
                                    onClick={stopClickHandle}
                                    disabled={isDisabledStopButton}
                                    confirmTitle={t('projects.run.stop_confirm_title', { count: selectedItems.length })}
                                    confirmContent={t('projects.run.stop_confirm_message', {
                                        count: selectedItems.length,
                                        name: selectedItems[0]?.run_spec.run_name,
                                    })}
                                    confirmButtonLabel={t('common.stop')}
                                >
                                    {t('common.stop')}
                                </ButtonWithConfirmation>

                                {/*<Button formAction="none" onClick={deleteClickHandle} disabled={isDisabledDeleteButton}>*/}
                                {/*    {t('common.delete')}*/}
                                {/*</Button>*/}

                                <Button
                                    iconName="refresh"
                                    disabled={isLoading}
                                    ariaLabel={t('common.refresh')}
                                    onClick={refreshList}
                                />
                            </SpaceBetween>
                        }
                    >
                        {t('projects.runs')}
                    </Header>
                </>
            }
            filter={
                <div className={styles.selectFilters}>
                    <div className={styles.propertyFilter}>
                        <PropertyFilter
                            query={propertyFilterQuery}
                            onChange={onChangePropertyFilter}
                            expandToViewport
                            hideOperations
                            disableFreeTextFiltering
                            i18nStrings={{
                                clearFiltersText: t('common.clearFilter'),
                                filteringAriaLabel: t('projects.run.filter_property_placeholder'),
                                filteringPlaceholder: t('projects.run.filter_property_placeholder'),
                                operationAndText: 'and',
                                enteredTextLabel: (value) => `Use: ${value}`,
                            }}
                            filteringOptions={filteringOptions}
                            filteringProperties={filteringProperties}
                            filteringStatusType={filteringStatusType}
                            onLoadItems={handleLoadItems}
                        />
                    </div>

                    <div className={styles.activeOnly}>
                        <Toggle onChange={onChangeOnlyActive} checked={onlyActive}>
                            {t('projects.run.active_only')}
                        </Toggle>
                    </div>
                </div>
            }
            footer={<Loader show={isLoadingMore} padding={{ vertical: 'm' }} />}
        />
    );
};
