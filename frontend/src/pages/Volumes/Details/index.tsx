import React from 'react';
import { useTranslation } from 'react-i18next';
import { Outlet, useNavigate, useParams } from 'react-router-dom';

import { ButtonWithConfirmation, ContentLayout, DetailsHeader, Tabs } from 'components';

import { useBreadcrumbs, useNotFoundPage } from 'hooks';
import { ROUTES } from 'routes';
import { useGetVolumeDetailsQuery } from 'services/volume';

import { useVolumesDelete } from '../hooks/useVolumesDelete';

import styles from './styles.module.scss';

enum VolumeTab {
    Details = 'details',
    Events = 'events',
    Inspect = 'inspect',
}

export const VolumeDetailsPage: React.FC = () => {
    const { t } = useTranslation();
    const params = useParams();
    const paramVolumeId = params.volumeId ?? '';
    const paramProjectName = params.projectName ?? '';
    const navigate = useNavigate();

    const { deleteVolumes, isDeleting } = useVolumesDelete();

    const { data, error } = useGetVolumeDetailsQuery(
        {
            projectName: paramProjectName,
            volumeId: paramVolumeId,
        },
        {
            refetchOnMountOrArgChange: true,
        },
    );

    useNotFoundPage(error);

    useBreadcrumbs([
        {
            text: t('navigation.project_other'),
            href: ROUTES.PROJECT.LIST,
        },
        {
            text: paramProjectName,
            href: ROUTES.PROJECT.DETAILS.FORMAT(paramProjectName),
        },
        {
            text: t('navigation.volumes'),
            href: ROUTES.VOLUMES.LIST,
        },
        {
            text: data?.name ?? '',
            href: ROUTES.VOLUMES.DETAILS.FORMAT(paramProjectName, paramVolumeId),
        },
    ]);

    const deleteClickHandle = () => {
        if (!data) return;

        deleteVolumes([data])
            .then(() => {
                navigate(ROUTES.VOLUMES.LIST);
            })
            .catch(console.log);
    };

    const isDisabledDeleteButton = !data || isDeleting || data.deleted;

    return (
        <div className={styles.page}>
            <ContentLayout
                header={
                    <DetailsHeader
                        title={data?.name}
                        actionButtons={
                            <ButtonWithConfirmation
                                variant="danger-normal"
                                disabled={isDisabledDeleteButton}
                                formAction="none"
                                onClick={deleteClickHandle}
                                confirmTitle={t('volume.delete_volume_confirm_title')}
                                confirmContent={t('volume.delete_volume_confirm_message')}
                            >
                                {t('common.delete')}
                            </ButtonWithConfirmation>
                        }
                    />
                }
            >
                <Tabs
                    withNavigation
                    tabs={[
                        {
                            label: 'Details',
                            id: VolumeTab.Details,
                            href: ROUTES.VOLUMES.DETAILS.FORMAT(paramProjectName, paramVolumeId),
                        },
                        {
                            label: 'Events',
                            id: VolumeTab.Events,
                            href: ROUTES.VOLUMES.DETAILS.EVENTS.FORMAT(paramProjectName, paramVolumeId),
                        },
                        {
                            label: 'Inspect',
                            id: VolumeTab.Inspect,
                            href: ROUTES.VOLUMES.DETAILS.INSPECT.FORMAT(paramProjectName, paramVolumeId),
                        },
                    ]}
                />

                <Outlet />
            </ContentLayout>
        </div>
    );
};
