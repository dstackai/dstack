import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { product } from 'product';

import {
    Alert,
    Box,
    Button,
    CardLink,
    Cards,
    Header,
    ListEmptyMessage,
    PropertyFilter,
    SpaceBetween,
    Toggle,
} from 'components';

import { useBreadcrumbs, useCollection } from 'hooks';
import { getServerError } from 'libs';
import { ROUTES } from 'routes';
import { useGetProjectGatewaysQuery } from 'services/gateway';
import { useGetProjectImportPoliciesQuery } from 'services/import';

import { NoProjectsMessage, useHasNoProjects } from 'pages/Project/components/NoProjectsMessage';

import { ModelStatus } from '../components/ModelStatus';
import { formatPrice, PRICES } from '../Details/Exports/helpers';
import { getModelRegion, getModelStatus, getProjectModels } from '../helpers';
import { useProjectImports, useRunModels } from '../hooks';
import { useEmptyMessages, useFilters } from './hooks';

import { IModelExtended } from './types';

import styles from './styles.module.scss';

export const List: React.FC = () => {
    const { t } = useTranslation();

    const {
        clearFilter,
        isDisabledClearFilter,
        propertyFilterRef,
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

    useBreadcrumbs([
        {
            text: t('navigation.models'),
            href: ROUTES.PROJECT.LIST,
        },
    ]);

    // The page shows the models of the filter's project, and nothing until it has one
    const projectName = filteringRequestParams.project_name;
    const hasNoProjects = useHasNoProjects();

    // With `Active models` off, the list also has the models of the latest runs
    const {
        models: runModels,
        isFetching: isFetchingRuns,
        error,
        refetch: refetchRuns,
    } = useRunModels(filteringRequestParams, () => !onlyActive);

    const { imports, isFetching: isFetchingImports, refetch: refetchImports } = useProjectImports(filteringRequestParams);

    const { currentData: gateways, isFetching: isFetchingGateways } = useGetProjectGatewaysQuery(
        { projectName: projectName ?? '' },
        { skip: !projectName },
    );

    // The prices that the project gets for the models it imports
    const { currentData: importPolicies, isFetching: isFetchingPolicies } = useGetProjectImportPoliciesQuery(
        { project_name: projectName ?? '' },
        { skip: !product.hasBilling || !projectName },
    );

    const models = useMemo(() => {
        // A failed runs request shows its error, not the part of the models that was loaded
        if (error || !projectName) {
            return [];
        }

        return getProjectModels(runModels, imports, projectName).filter(
            (model) => !onlyActive || getModelStatus(model) === 'active',
        );
    }, [error, projectName, runModels, imports, onlyActive]);

    const isLoading = isFetchingRuns || isFetchingImports || isFetchingGateways || isFetchingPolicies;

    const refreshModels = () => {
        refetchRuns();
        refetchImports();
    };

    const { renderEmptyMessage, renderNoMatchMessage } = useEmptyMessages({
        clearFilter,
        isDisabledClearFilter,
    });

    const { items, collectionProps } = useCollection<IModelExtended>(models, {
        filtering: {
            empty: error ? (
                <Alert type="error">{t('common.server_error', { error: getServerError(error) })}</Alert>
            ) : projectName ? (
                renderEmptyMessage()
            ) : hasNoProjects ? (
                <NoProjectsMessage message={t('models.no_projects_message_text')} />
            ) : (
                <ListEmptyMessage
                    title={t('models.empty_message_title_select_project')}
                    message={t('models.empty_message_text_select_project')}
                />
            ),
            noMatch: renderNoMatchMessage(),
        },
        selection: {},
    });

    const renderFact = (label: string, value: React.ReactNode) => (
        <div key={label}>
            <Box variant="awsui-key-label">{label}</Box>
            <div>{value}</div>
        </div>
    );

    // The region first, the status last. The project's own model has no prices: it pays for the compute, not for tokens
    const renderModel = (model: IModelExtended) => {
        const region = getModelRegion(model, gateways);
        const prices = importPolicies?.find(({ model_name }) => model_name === model.name)?.policy?.prices;

        return (
            <SpaceBetween size="s">
                {region && renderFact(t('models.region'), region)}

                {product.hasBilling && !model.run && (
                    <SpaceBetween direction="horizontal" size="xl">
                        {PRICES.map((price) =>
                            // A model without a price costs $0.00. Prices that failed to load show as a dash
                            renderFact(t(`models.prices.${price}`), importPolicies ? formatPrice(prices?.[price] ?? 0) : '-'),
                        )}
                    </SpaceBetween>
                )}

                <ModelStatus model={model} />
            </SpaceBetween>
        );
    };

    return (
        <Cards
            {...collectionProps}
            variant="full-page"
            items={items}
            loading={isLoading}
            loadingText={t('common.loading')}
            stickyHeader={true}
            trackBy="name"
            cardsPerRow={[{ cards: 1 }, { cards: 2, minWidth: 660 }, { cards: 3, minWidth: 1020 }]}
            cardDefinition={{
                header: (model) => (
                    <CardLink href={ROUTES.MODELS.DETAILS.FORMAT(projectName ?? '', model.name)}>{model.name}</CardLink>
                ),
                sections: [{ id: 'model', content: renderModel }],
            }}
            header={
                <Header
                    variant="awsui-h1-sticky"
                    counter={projectName && !isLoading && !error ? `(${models.length})` : undefined}
                    actions={
                        <Button
                            iconName="refresh"
                            disabled={isLoading || !projectName}
                            ariaLabel={t('common.refresh')}
                            onClick={refreshModels}
                        />
                    }
                >
                    {t('navigation.models')}
                </Header>
            }
            filter={
                <div className={styles.selectFilters}>
                    <div className={styles.propertyFilter}>
                        <PropertyFilter
                            ref={propertyFilterRef}
                            query={propertyFilterQuery}
                            onChange={onChangePropertyFilter}
                            expandToViewport
                            hideOperations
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
                            {t('models.active_only')}
                        </Toggle>
                    </div>
                </div>
            }
        />
    );
};
