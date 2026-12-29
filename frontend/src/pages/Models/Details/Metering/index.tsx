import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { PropertyFilter } from 'components';

import { useGetMeteringQuery } from 'services/metering';

import { DEFAULT_PERIOD, getMeteringRequestParams, getUserOptionsRequestParams, TMeteringPeriod } from './helpers';
import { useFilteringOptions, useFilters, useTimeRange, useUserFilteringOptions } from './hooks';
import { MeteringTable } from './MeteringTable';

import { IModelExtended } from '../../List/types';

import styles from './styles.module.scss';

export const ModelMetering: React.FC<{ model: IModelExtended }> = ({ model }) => {
    const { t } = useTranslation();
    const [period, setPeriod] = useState<TMeteringPeriod>(DEFAULT_PERIOD);
    const { timeRange, onChangeTimeRange, isValidRange } = useTimeRange(period);
    const { filteringRequestParams, propertyFilterQuery, onChangePropertyFilter, filteringProperties } = useFilters();

    const [requestParams, userOptionsRequestParams] = useMemo(() => {
        const request = { model, timeRange, period, filters: filteringRequestParams, now: new Date() };

        return [getMeteringRequestParams(request), getUserOptionsRequestParams(request)];
    }, [model, timeRange, period, filteringRequestParams]);

    const { currentData, isFetching, error, refetch } = useGetMeteringQuery(requestParams);

    // A failed request shows its error, not the rows of an earlier answer
    const rows = useMemo(() => (error ? [] : (currentData ?? [])), [currentData, error]);

    const filteringOptions = useFilteringOptions(currentData);
    const { userFilteringOptions, filteringStatusType, handleLoadItems } = useUserFilteringOptions(userOptionsRequestParams);

    return (
        <MeteringTable
            rows={rows}
            groupColumns={[{ id: 'project', header: t('models.project'), cell: (item) => item.project_name }]}
            hasCost
            emptyText={t('models.metering.empty_message_text')}
            period={period}
            onChangePeriod={setPeriod}
            timeRange={timeRange}
            onChangeTimeRange={onChangeTimeRange}
            isValidRange={isValidRange}
            isLoading={isFetching}
            error={error}
            onRefresh={refetch}
        >
            <div className={styles.propertyFilter}>
                <PropertyFilter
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
                    filteringOptions={[...filteringOptions, ...userFilteringOptions]}
                    // The page of an imported model has the tokens of its project alone
                    filteringProperties={filteringProperties.filter(({ key }) => model.run || key !== 'project_name')}
                    filteringStatusType={filteringStatusType}
                    onLoadItems={handleLoadItems}
                />
            </div>
        </MeteringTable>
    );
};
