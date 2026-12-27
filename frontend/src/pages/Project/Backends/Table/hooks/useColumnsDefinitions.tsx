import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { product } from 'product';

import { Box, Button } from 'components';
import { ButtonWithConfirmation } from 'components/ButtonWithConfirmation';

import { IBackendsTableItem } from '../types';

import styles from '../styles.module.scss';

type hookArgs = {
    loading?: boolean;
    /** The backend types that the marketplace offers. */
    marketplaceTypes?: string[];
    onAddClick?: (type: string) => void;
    onDeleteClick?: (backend: IProjectBackend) => void;
    onEditClick?: (backend: IProjectBackend) => void;
};

export const useColumnsDefinitions = ({ loading, marketplaceTypes, onAddClick, onDeleteClick, onEditClick }: hookArgs) => {
    const { t } = useTranslation();

    const columns = useMemo(() => {
        return [
            {
                id: 'type',
                header: t('projects.edit.backend_type'),
                cell: ({ name, backend, children }: IBackendsTableItem) => {
                    if (children) {
                        return (
                            <Box fontWeight="bold">
                                {t('backend.table.not_configured')}{' '}
                                <Box variant="span" color="text-status-inactive">
                                    ({children.length})
                                </Box>
                            </Box>
                        );
                    }

                    return backend ? name : <Box color="text-status-inactive">{name}</Box>;
                },
            },

            ...(product.hasBilling
                ? [
                      {
                          id: 'billing',
                          header: t('billing.title'),
                          cell: ({ name, backend, children }: IBackendsTableItem) => {
                              if (children) return null;

                              if (backend) {
                                  return t(
                                      backend.creds_type === 'dstack' ? 'backend.table.marketplace' : 'backend.table.byoc',
                                  );
                              }

                              // A not configured type shows the billing options it can be added with.
                              return (
                                  <Box color="text-status-inactive">
                                      {marketplaceTypes?.includes(name) && `${t('backend.table.marketplace')}, `}
                                      {t('backend.table.byoc')}
                                  </Box>
                              );
                          },
                      },
                  ]
                : [
                      {
                          id: 'credentials',
                          header: t('backend.table.credentials'),
                          cell: ({ backend }: IBackendsTableItem) => backend && (backend.creds_type ?? '-'),
                      },
                  ]),

            {
                id: 'actions',
                header: '',

                cell: ({ name, backend, children }: IBackendsTableItem) =>
                    !children &&
                    backend?.config.type !== 'dstack' && (
                        <div className={styles.cell}>
                            <div className={styles.contextMenu}>
                                {!backend && onAddClick && (
                                    <Button
                                        disabled={loading}
                                        formAction="none"
                                        onClick={() => onAddClick(name)}
                                        variant="icon"
                                        iconName="add-plus"
                                    />
                                )}

                                {backend && onEditClick && (
                                    <Button
                                        disabled={loading}
                                        formAction="none"
                                        onClick={() => onEditClick(backend)}
                                        variant="icon"
                                        iconName="edit"
                                    />
                                )}

                                {backend && onDeleteClick && (
                                    <ButtonWithConfirmation
                                        disabled={loading}
                                        formAction="none"
                                        onClick={() => onDeleteClick(backend)}
                                        variant="icon"
                                        iconName="remove"
                                        confirmTitle={t('backend.edit.delete_backend_confirm_title')}
                                        confirmContent={t('backend.edit.delete_backend_confirm_message')}
                                    />
                                )}
                            </div>
                        </div>
                    ),
            },
        ];
    }, [loading, marketplaceTypes, onAddClick, onEditClick, onDeleteClick]);

    return { columns } as const;
};
