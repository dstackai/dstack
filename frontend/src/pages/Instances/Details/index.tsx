import React from 'react';
import { useTranslation } from 'react-i18next';
import { Outlet, useNavigate, useParams } from 'react-router-dom';

import { Button, ButtonWithConfirmation, ContentLayout, DetailsHeader, Tabs } from 'components';

enum InstanceTab {
    Details = 'details',
    Events = 'events',
    Inspect = 'inspect',
}

import { useBreadcrumbs, useNotFoundPage } from 'hooks';
import { ROUTES } from 'routes';
import { useGetInstanceDetailsQuery } from 'services/instance';

import { useDeleteInstance } from './useDeleteInstance';
import { useDrainInstance } from './useDrainInstance';

import styles from './styles.module.scss';

export const InstanceDetailsPage: React.FC = () => {
    const { t } = useTranslation();
    const params = useParams();
    const paramInstanceId = params.instanceId ?? '';
    const paramProjectName = params.projectName ?? '';
    const navigate = useNavigate();

    const { deleteInstance, isDeleting } = useDeleteInstance();

    const { data, error } = useGetInstanceDetailsQuery(
        {
            projectName: paramProjectName,
            instanceId: paramInstanceId,
        },
        {
            refetchOnMountOrArgChange: true,
        },
    );

    useNotFoundPage(error);

    const { canDrain, setDrain, isLoading: isDrainChanging } = useDrainInstance(data);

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
            text: t('navigation.instances'),
            href: ROUTES.INSTANCES.LIST,
        },
        {
            text: data?.name ?? '',
            href: ROUTES.INSTANCES.DETAILS.FORMAT(paramProjectName, paramInstanceId),
        },
    ]);

    const deleteClickHandle = () => {
        if (!data) return;

        deleteInstance(data)
            .then(() => {
                navigate(ROUTES.INSTANCES.LIST);
            })
            .catch(console.log);
    };

    const isDisabledDeleteButton = !data || isDeleting || data.status === 'terminated';

    return (
        <div className={styles.page}>
            <ContentLayout
                header={
                    <DetailsHeader
                        title={data?.name}
                        actionButtons={
                            <>
                                {canDrain && data?.drain && (
                                    <Button onClick={() => setDrain(false)} disabled={isDrainChanging}>
                                        {t('fleets.instances.resume')}
                                    </Button>
                                )}
                                {canDrain && !data?.drain && data?.status !== 'busy' && (
                                    <Button onClick={() => setDrain(true)} disabled={isDrainChanging}>
                                        {t('fleets.instances.drain')}
                                    </Button>
                                )}
                                {canDrain && !data?.drain && data?.status === 'busy' && (
                                    <ButtonWithConfirmation
                                        onClick={() => setDrain(true)}
                                        disabled={isDrainChanging}
                                        confirmTitle={t('fleets.instances.drain_confirm_title')}
                                        confirmContent={t('fleets.instances.drain_confirm_message', { name: data.name })}
                                        confirmButtonLabel={t('fleets.instances.drain')}
                                    >
                                        {t('fleets.instances.drain')}
                                    </ButtonWithConfirmation>
                                )}
                                <Button variant="danger-normal" onClick={deleteClickHandle} disabled={isDisabledDeleteButton}>
                                    {t('common.delete')}
                                </Button>
                            </>
                        }
                    />
                }
            >
                <Tabs
                    withNavigation
                    tabs={[
                        {
                            label: 'Details',
                            id: InstanceTab.Details,
                            href: ROUTES.INSTANCES.DETAILS.FORMAT(paramProjectName, paramInstanceId),
                        },
                        {
                            label: 'Events',
                            id: InstanceTab.Events,
                            href: ROUTES.INSTANCES.DETAILS.EVENTS.FORMAT(paramProjectName, paramInstanceId),
                        },
                        {
                            label: 'Inspect',
                            id: InstanceTab.Inspect,
                            href: ROUTES.INSTANCES.DETAILS.INSPECT.FORMAT(paramProjectName, paramInstanceId),
                        },
                    ]}
                />

                <Outlet />
            </ContentLayout>
        </div>
    );
};
