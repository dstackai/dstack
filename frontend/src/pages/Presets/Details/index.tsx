import React from 'react';
import { useTranslation } from 'react-i18next';
import { Outlet, useNavigate, useParams } from 'react-router-dom';
import { format } from 'date-fns';

import {
    Alert,
    Box,
    Button,
    ButtonWithConfirmation,
    ColumnLayout,
    Container,
    ContentLayout,
    DetailsHeader,
    Header,
    Loader,
    NavigateLink,
    SpaceBetween,
    Tabs,
} from 'components';

import { DATE_TIME_FORMAT } from 'consts';
import { useNotifications } from 'hooks';
import { getServerError } from 'libs';
import { ROUTES } from 'routes';
import { useDeletePresetMutation, useGetPresetQuery } from 'services/preset';

import { getPresetReference } from '../helpers';
import { PresetBenchmark } from './Benchmark';
import { PresetConstraints } from './Constraints';
import { usePresetPage } from './usePresetPage';
import { PresetVerifiedOn } from './VerifiedOn';

enum PresetTab {
    Details = 'details',
    Inspect = 'inspect',
}

export const PresetDetails: React.FC = () => {
    const { t } = useTranslation();
    const navigate = useNavigate();
    const [pushNotification] = useNotifications();
    const { projectName, presetId, deployUrl, preset: data, loading } = usePresetPage('details');
    const [deletePreset, { isLoading: isDeleting }] = useDeletePresetMutation();

    const deleteClickHandle = () => {
        if (!data?.can_delete) return;
        deletePreset({ project_name: projectName, id: data.id })
            .unwrap()
            .then(() => navigate(ROUTES.PRESETS.LIST))
            .catch((error) => {
                pushNotification({
                    type: 'error',
                    content: t('common.server_error', { error: getServerError(error) }),
                });
            });
    };

    return (
        <ContentLayout
            header={
                <DetailsHeader
                    title={data?.repo ?? presetId}
                    actionButtons={
                        data && (
                            <>
                                <Button variant="primary" disabled={isDeleting} onClick={() => navigate(deployUrl)}>
                                    {t('presets.deploy')}
                                </Button>
                                {data.can_delete && (
                                    <ButtonWithConfirmation
                                        variant="danger-normal"
                                        disabled={isDeleting}
                                        formAction="none"
                                        onClick={deleteClickHandle}
                                        confirmTitle={t('presets.delete_confirm_title')}
                                        confirmContent={t('presets.delete_confirm_message', {
                                            reference: getPresetReference(data),
                                        })}
                                    >
                                        {t('common.delete')}
                                    </ButtonWithConfirmation>
                                )}
                            </>
                        )
                    }
                />
            }
        >
            {loading && <Loader />}

            {!loading && !data && (
                <Alert type="error" header={t('presets.unavailable_title')}>
                    {t('presets.unavailable_message')}
                </Alert>
            )}

            {data && (
                <SpaceBetween size="l">
                    {/* Nothing else on the page explains an empty name. */}
                    {!data.name && <Alert type="info">{t('presets.superseded_alert')}</Alert>}

                    <Tabs
                        withNavigation
                        tabs={[
                            {
                                label: t('presets.details'),
                                id: PresetTab.Details,
                                href: ROUTES.PRESETS.DETAILS.FORMAT(projectName, presetId),
                            },
                            {
                                label: t('presets.inspect'),
                                id: PresetTab.Inspect,
                                href: ROUTES.PRESETS.DETAILS.INSPECT.FORMAT(projectName, presetId),
                            },
                        ]}
                    />

                    <Outlet />
                </SpaceBetween>
            )}
        </ContentLayout>
    );
};

export const PresetDetailsOverview: React.FC = () => {
    const { t } = useTranslation();
    const params = useParams();
    const paramProjectName = params.projectName ?? '';
    const paramPresetId = params.presetId ?? '';

    const { data, isLoading } = useGetPresetQuery({
        project_name: paramProjectName,
        id: paramPresetId,
    });

    if (isLoading || !data)
        return (
            <Container>
                <Loader />
            </Container>
        );

    const renderReference = (reference: string) =>
        reference === paramPresetId ? (
            reference
        ) : (
            <NavigateLink href={ROUTES.PRESETS.DETAILS.FORMAT(paramProjectName, reference)}>{reference}</NavigateLink>
        );

    return (
        <SpaceBetween size="l">
            <Container header={<Header variant="h2">{t('presets.details')}</Header>}>
                <ColumnLayout columns={4} variant="text-grid">
                    <div>
                        <Box variant="awsui-key-label">{t('presets.name')}</Box>
                        <div>{data.name && renderReference(data.name)}</div>
                    </div>
                    <div>
                        <Box variant="awsui-key-label">{t('presets.id')}</Box>
                        <div>{renderReference(data.id)}</div>
                    </div>
                    <div>
                        <Box variant="awsui-key-label">{t('presets.repo')}</Box>
                        <div>{data.repo}</div>
                    </div>
                    <div>
                        <Box variant="awsui-key-label">{t('presets.created_at')}</Box>
                        <div>{format(new Date(data.created_at), DATE_TIME_FORMAT)}</div>
                    </div>
                </ColumnLayout>
            </Container>

            <PresetConstraints />

            <PresetBenchmark />

            <PresetVerifiedOn />
        </SpaceBetween>
    );
};
