import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';

import { useGetFleetMeteringQuery } from 'services/metering';

import { DEFAULT_PERIOD, getTimeRangeBounds, TMeteringPeriod } from 'pages/Models/Details/Metering/helpers';
import { useTimeRange } from 'pages/Models/Details/Metering/hooks';
import { MeteringTable } from 'pages/Models/Details/Metering/MeteringTable';

/**
 * The tokens served on the fleet, by the project that runs the model and by the model.
 * The API returns the rows that the user can see: an importer's admin gets those of the importer's project alone.
 */
export const FleetMetering: React.FC = () => {
    const { t } = useTranslation();
    const { fleetId = '' } = useParams();
    const [period, setPeriod] = useState<TMeteringPeriod>(DEFAULT_PERIOD);
    const { timeRange, onChangeTimeRange, isValidRange } = useTimeRange(period);

    const requestParams = useMemo(
        (): TFleetMeteringListRequestParams => ({
            ...getTimeRangeBounds(timeRange, period, new Date()),
            group_by: [period, 'model_project', 'model'],
            fleet_id: fleetId,
        }),
        [timeRange, period, fleetId],
    );

    const { currentData, isFetching, error, refetch } = useGetFleetMeteringQuery(requestParams);

    // A failed request shows its error, not the rows of an earlier answer
    const rows = useMemo(() => (error ? [] : (currentData ?? [])), [currentData, error]);

    return (
        <MeteringTable
            rows={rows}
            groupColumns={[
                { id: 'project', header: t('models.project'), cell: (item) => item.model_project_name },
                { id: 'model', header: t('models.model'), cell: (item) => item.model_name },
            ]}
            emptyText={t('fleets.metering.empty_message_text')}
            period={period}
            onChangePeriod={setPeriod}
            timeRange={timeRange}
            onChangeTimeRange={onChangeTimeRange}
            isValidRange={isValidRange}
            isLoading={isFetching}
            error={error}
            onRefresh={refetch}
        />
    );
};
