import React from 'react';
import { useTranslation } from 'react-i18next';
import { product } from 'product';

import { ExportsTable, TExportColumn } from './ExportsTable';
import { formatPrice, formatQuotas, PRICES, TModelExport } from './helpers';
import { useModelExports } from './hooks';

import { IModelExtended } from '../../List/types';

export const ModelExports: React.FC<{ model: IModelExtended }> = ({ model }) => {
    const { t } = useTranslation();
    const { modelExports, isLoading, error } = useModelExports(model);

    // An export without prices or quotas shows a dash
    const policyColumns: TExportColumn<TModelExport>[] = [
        ...PRICES.map((price) => ({
            id: `${price}_price`,
            header: t(`models.exports.${price}_price`),
            cell: ({ policy }: TModelExport) => (policy?.prices ? formatPrice(policy.prices[price]) : '-'),
        })),
        {
            id: 'quotas',
            header: t('models.exports.quotas'),
            cell: ({ policy }) => (policy && formatQuotas(policy.quotas)) || '-',
        },
    ];

    return (
        <ExportsTable
            exports={modelExports}
            // Prices and quotas exist only where the server has billing
            exportColumns={product.hasBilling ? policyColumns : []}
            isLoading={isLoading}
            error={error}
        />
    );
};
