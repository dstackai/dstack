import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';

import type { DateRangePickerProps, TableProps } from 'components';
import { Alert, Button, DateRangePicker, Header, ListEmptyMessage, SegmentedControl, Table } from 'components';

import { useCollection } from 'hooks';
import { getServerError } from 'libs';

import {
    compareMeteringCosts,
    compareMeteringPeriods,
    formatCost,
    formatMeteringPeriod,
    getMeteringTotal,
    RELATIVE_OPTIONS,
    TMeteringPeriod,
} from './helpers';

import styles from './styles.module.scss';

// The token counts of a row and of the total row
const TOKENS = ['input_tokens', 'cached_input_tokens', 'output_tokens'] as const;

type Props = {
    rows: IMeteringRow[];
    // The columns between the period and the tokens: what the rows are grouped by
    groupColumns: TableProps.ColumnDefinition<IMeteringRow>[];
    hasCost?: boolean;
    emptyText: string;
    period: TMeteringPeriod;
    onChangePeriod: (period: TMeteringPeriod) => void;
    timeRange: DateRangePickerProps.Value;
    onChangeTimeRange: DateRangePickerProps['onChange'];
    isValidRange: DateRangePickerProps['isValidRange'];
    isLoading: boolean;
    error: unknown;
    onRefresh: () => void;
    // The filter before the time range
    children?: React.ReactNode;
};

/**
 * A table of metered tokens by day or month, with their total as the last row.
 */
export const MeteringTable: React.FC<Props> = ({
    rows,
    groupColumns,
    hasCost,
    emptyText,
    period,
    onChangePeriod,
    timeRange,
    onChangeTimeRange,
    isValidRange,
    isLoading,
    error,
    onRefresh,
    children,
}) => {
    const { t } = useTranslation();
    // The total of the rows, so it follows the filter, the time range and the period.
    // The API returns every row of a request, so the browser sums them
    const total = useMemo(() => getMeteringTotal(rows), [rows]);

    // The total row's cells look like the column headers
    const renderCell = (item: IMeteringRow, content: string) =>
        item === total ? <span className={styles.total}>{content}</span> : content;

    const columns: TableProps.ColumnDefinition<IMeteringRow>[] = [
        {
            id: 'period',
            header: t(`models.metering.${period}_utc`),
            cell: (item) => renderCell(item, item === total ? t('models.metering.total') : formatMeteringPeriod(item)),
            sortingComparator: compareMeteringPeriods,
        },
        ...groupColumns,
        ...TOKENS.map((tokens) => ({
            id: tokens,
            header: t(`models.metering.${tokens}`),
            cell: (item: IMeteringRow) => renderCell(item, item[tokens].toLocaleString()),
            sortingField: tokens,
        })),
        ...(hasCost
            ? [
                  {
                      id: 'cost',
                      header: t('models.metering.cost'),
                      cell: (item: IMeteringRow) => renderCell(item, formatCost(item.cost)),
                      sortingComparator: compareMeteringCosts,
                  },
              ]
            : []),
    ];

    const { items, collectionProps } = useCollection<IMeteringRow>(rows, {
        filtering: {
            empty: error ? (
                <Alert type="error">{t('common.server_error', { error: getServerError(error) })}</Alert>
            ) : (
                <ListEmptyMessage title={t('models.metering.empty_message_title')} message={emptyText} />
            ),
        },
        sorting: {
            defaultState: { sortingColumn: columns[0], isDescending: true },
        },
    });

    return (
        <Table
            {...collectionProps}
            columnDefinitions={columns}
            // The total is the last row whatever the sorting is: the collection sorts the rows above it
            items={rows.length ? [...items, total] : items}
            loading={isLoading}
            loadingText={t('common.loading')}
            header={
                <Header
                    actions={
                        <Button iconName="refresh" disabled={isLoading} ariaLabel={t('common.refresh')} onClick={onRefresh} />
                    }
                >
                    {t('models.metering.tokens')}
                </Header>
            }
            filter={
                <div className={styles.selectFilters}>
                    {children}

                    <DateRangePicker
                        // By month, the picker picks months, and its values have another form than by day.
                        // So each period gets a picker of its own
                        key={period}
                        value={timeRange}
                        onChange={onChangeTimeRange}
                        relativeOptions={RELATIVE_OPTIONS[period]}
                        granularity={period}
                        isValidRange={isValidRange}
                        placeholder={t('events.time_range_placeholder')}
                        dateOnly
                        showClearButton={false}
                        expandToViewport
                    />

                    <SegmentedControl
                        selectedId={period}
                        onChange={({ detail }) => onChangePeriod(detail.selectedId as TMeteringPeriod)}
                        options={[
                            { text: t('models.metering.day'), id: 'day' },
                            { text: t('models.metering.month'), id: 'month' },
                        ]}
                    />
                </div>
            }
        />
    );
};
