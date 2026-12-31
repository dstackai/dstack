import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';

import type { TableProps } from 'components';
import { Alert, Header, ListEmptyMessage, NavigateLink, Table } from 'components';

import { useCollection } from 'hooks';
import { getServerError } from 'libs';
import { ROUTES } from 'routes';

import { TExportProject, TExportWithProjects } from './helpers';

export type TExportColumn<T> = {
    id: string;
    header: string;
    cell: (item: T) => React.ReactNode;
};

type Props<T extends TExportWithProjects> = {
    exports: T[];
    // The columns of what an export sets. They are empty on the rows of the projects
    exportColumns: TExportColumn<T>[];
    isLoading: boolean;
    error: unknown;
};

/**
 * A table of exports, with the projects that import through each export under it.
 */
export const ExportsTable = <T extends TExportWithProjects>({ exports, exportColumns, isLoading, error }: Props<T>) => {
    const { t } = useTranslation();

    // A row of the table: an export, and under it the projects that import through it
    type TItem = T | TExportProject;

    const isExport = (item: TItem): item is T => 'projects' in item;

    const [collapsedExports, setCollapsedExports] = useState<IExport['name'][]>([]);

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
        ...exportColumns.map(({ cell, ...column }) => ({
            ...column,
            cell: (item: TItem) => (isExport(item) ? cell(item) : null),
        })),
    ];

    const { items, collectionProps } = useCollection<TItem>(exports, {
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
            columnDefinitions={columns}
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
