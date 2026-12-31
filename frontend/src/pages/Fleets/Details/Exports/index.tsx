import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';
import { product } from 'product';

import { useGetProjectExportsQuery } from 'services/export';

import { ExportsTable } from 'pages/Models/Details/Exports/ExportsTable';

import { getFleetExports } from './helpers';

export const FleetExports: React.FC = () => {
    const { t } = useTranslation();
    const { projectName = '', fleetId = '' } = useParams();
    const { currentData, isFetching, error } = useGetProjectExportsQuery({ project_name: projectName });

    const fleetExports = useMemo(
        () => (error ? [] : getFleetExports(fleetId, currentData ?? [])),
        [error, fleetId, currentData],
    );

    return (
        <ExportsTable
            exports={fleetExports}
            exportColumns={
                product.hasBilling
                    ? [
                          {
                              id: 'policy',
                              header: t('models.exports.policy'),
                              cell: ({ policy }) =>
                                  policy?.marketplace ? (policy.spot ? 'marketplace, spot' : 'marketplace') : '-',
                          },
                      ]
                    : []
            }
            isLoading={isFetching}
            error={error}
        />
    );
};
