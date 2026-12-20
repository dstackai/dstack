import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { product } from 'product';

import { ButtonWithConfirmation, Header, InfoLink, ListEmptyMessage, SpaceBetween, Table } from 'components';

import { useCollection, useHelpPanel } from 'hooks';
import { useGetBackendBaseTypesQuery, useGetBackendTypesQuery } from 'services/backend';

import { BACKENDS_HELP_SELF_HOSTED, BACKENDS_HELP_SKY } from './constants';
import { useColumnsDefinitions } from './hooks';

import { IBackendsTableItem, IProps } from './types';
const INFO = product.hasBilling ? BACKENDS_HELP_SKY : BACKENDS_HELP_SELF_HOSTED;

export const BackendsTable: React.FC<IProps> = ({
    backends,
    editBackend,
    deleteBackends,
    onClickAddBackend,
    isDisabledDelete,
}) => {
    const { t } = useTranslation();
    const [openHelpPanel] = useHelpPanel();
    const [isNotConfiguredExpanded, setIsNotConfiguredExpanded] = useState<boolean>();
    const { data: types } = useGetBackendTypesQuery(undefined, { skip: !onClickAddBackend });
    const { data: marketplaceTypes } = useGetBackendBaseTypesQuery(undefined, {
        skip: !onClickAddBackend || !product.hasBilling,
    });

    const tableItems = useMemo<IBackendsTableItem[]>(() => {
        const configured = (backends ?? []).map((backend) => ({ name: backend.name, backend }));
        const notConfigured = (types ?? [])
            .filter((type) => !configured.some(({ name }) => name === type))
            .map((type) => ({ name: type }));

        return notConfigured.length ? [...configured, { name: 'not_configured', children: notConfigured }] : configured;
    }, [backends, types]);

    const renderEmptyMessage = (): React.ReactNode => {
        return <ListEmptyMessage title={t('backend.empty_message_title')} message={t('backend.empty_message_text')} />;
    };

    const { items, collectionProps } = useCollection(tableItems, {
        filtering: {
            empty: renderEmptyMessage(),
            noMatch: renderEmptyMessage(),
        },
        selection: {},
    });

    const { selectedItems } = collectionProps;

    const isDisabledDeleteSelected = !selectedItems?.length || isDisabledDelete;

    const deleteSelectedBackends = () => {
        if (!selectedItems?.length || !deleteBackends) return;

        deleteBackends(selectedItems.flatMap(({ backend }) => backend ?? []));
    };

    const { columns } = useColumnsDefinitions({
        marketplaceTypes,
        onAddClick: onClickAddBackend,
        ...(editBackend ? { onEditClick: (backend) => editBackend(backend) } : {}),
    });

    const renderCounter = () => {
        if (!backends?.length) return '';

        return `(${backends.length})`;
    };

    return (
        <Table
            {...collectionProps}
            columnDefinitions={columns}
            items={items}
            trackBy="name"
            isItemDisabled={(item) => !item.backend}
            expandableRows={{
                getItemChildren: (item) => item.children ?? [],
                isItemExpandable: (item) => !!item.children,
                // Expanded by default only if no backend is configured.
                expandedItems: tableItems.filter((item) => item.children && (isNotConfiguredExpanded ?? !backends?.length)),
                onExpandableItemToggle: ({ detail }) => setIsNotConfiguredExpanded(detail.expanded),
            }}
            loadingText={t('common.loading')}
            selectionType={deleteBackends || editBackend ? 'multi' : undefined}
            stickyHeader={true}
            header={
                <Header
                    counter={renderCounter()}
                    info={<InfoLink onFollow={() => openHelpPanel(INFO)} />}
                    actions={
                        <SpaceBetween size="xs" direction="horizontal">
                            {deleteBackends && (
                                <ButtonWithConfirmation
                                    variant="danger-normal"
                                    disabled={isDisabledDeleteSelected}
                                    formAction="none"
                                    onClick={deleteSelectedBackends}
                                    confirmTitle={t('backend.edit.delete_backends_confirm_title')}
                                    confirmContent={t('backend.edit.delete_backends_confirm_message')}
                                >
                                    {t('common.delete')}
                                </ButtonWithConfirmation>
                            )}
                        </SpaceBetween>
                    }
                >
                    {t('backend.page_title_other')}
                </Header>
            }
        />
    );
};
