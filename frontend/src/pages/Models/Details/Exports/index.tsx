import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { product } from 'product';

import type { TableProps } from 'components';
import { Alert, Header, ListEmptyMessage, NavigateLink, Table } from 'components';

import { useCollection } from 'hooks';
import { getServerError } from 'libs';
import { ROUTES } from 'routes';

import { formatPrice, formatQuotas, TModelExport, TModelExportProject } from './helpers';
import { useModelExports } from './hooks';

import { IModelExtended } from '../../List/types';

// A row of the table: an export, and under it the projects that import the model through it
type TItem = TModelExport | TModelExportProject;

const isExport = (item: TItem): item is TModelExport => 'projects' in item;

// The prices of a model's policy in an export, each in a column
const PRICES = ['input', 'cached_input', 'output'] as const;

type Props = {
    model: IModelExtended;
    // The user's projects and their import lists
    projects: IProject[];
    projectsImports: TProjectImports[];
};

export const ModelExports: React.FC<Props> = ({ model, projects, projectsImports }) => {
    const { t } = useTranslation();
    const { modelExports, isLoading, error } = useModelExports(model, projects, projectsImports);

    const [collapsedExports, setCollapsedExports] = useState<TModelExport['export_name'][]>([]);

    const columns: TableProps.ColumnDefinition<TItem>[] = [
        {
            id: 'name',
            header: t('models.exports.name'),
            cell: (item) => (isExport(item) ? item.export_name : null),
        },
        {
            id: 'project',
            header: t('models.project'),
            cell: (item) => {
                if (isExport(item)) {
                    return null;
                }

                return item.project_name === null ? (
                    t('models.exports.all_projects')
                ) : (
                    <NavigateLink href={ROUTES.PROJECT.DETAILS.FORMAT(item.project_name)}>{item.project_name}</NavigateLink>
                );
            },
        },
    ];

    // The export's prices and quotas are on its row. An export without them shows a dash
    const policyColumns: TableProps.ColumnDefinition<TItem>[] = [
        ...PRICES.map((price) => ({
            id: `${price}_price`,
            header: t(`models.exports.${price}_price`),
            cell: (item: TItem) => {
                if (!isExport(item)) {
                    return null;
                }

                return item.policy?.prices ? formatPrice(item.policy.prices[price]) : '-';
            },
        })),
        {
            id: 'quotas',
            header: t('models.exports.quotas'),
            cell: (item) => (isExport(item) ? (item.policy && formatQuotas(item.policy.quotas)) || '-' : null),
        },
    ];

    const { items, collectionProps } = useCollection<TItem>(modelExports, {
        filtering: {
            empty: error ? (
                <Alert type="error">{t('common.server_error', { error: getServerError(error) })}</Alert>
            ) : (
                <ListEmptyMessage
                    title={t('models.exports.empty_message_title')}
                    message={t('models.exports.empty_message_text')}
                />
            ),
        },
    });

    return (
        <Table
            {...collectionProps}
            // Prices and quotas exist only where the server has billing
            columnDefinitions={product.hasBilling ? [...columns, ...policyColumns] : columns}
            items={items}
            trackBy={(item) => (isExport(item) ? item.export_name : `${item.export_name}/${item.project_name ?? ''}`)}
            // Exports are expanded until the user collapses them
            expandableRows={{
                getItemChildren: (item) => (isExport(item) ? item.projects : []),
                isItemExpandable: (item) => isExport(item) && item.projects.length > 0,
                expandedItems: items.filter(({ export_name }) => !collapsedExports.includes(export_name)),
                onExpandableItemToggle: ({ detail }) =>
                    setCollapsedExports((currentExports) =>
                        detail.expanded
                            ? currentExports.filter((exportName) => exportName !== detail.item.export_name)
                            : [...currentExports, detail.item.export_name],
                    ),
            }}
            loading={isLoading}
            loadingText={t('common.loading')}
            header={<Header>{t('models.exports.title')}</Header>}
        />
    );
};
