import React from 'react';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';
import { format } from 'date-fns';

import { Box, ColumnLayout, Container, Header, Loader, NavigateLink, StatusIndicator } from 'components';

import { DATE_TIME_FORMAT } from 'consts';
import { formatBackend } from 'libs/fleet';
import { formatAutoCleanupDuration, formatVolumeSize, getStatusIconType, getVolumeFinished } from 'libs/volumes';
import { ROUTES } from 'routes';
import { useGetVolumeDetailsQuery } from 'services/volume';

export const VolumeDetails = () => {
    const { t } = useTranslation();
    const params = useParams();
    const paramVolumeId = params.volumeId ?? '';
    const paramProjectName = params.projectName ?? '';

    const { data, isLoading } = useGetVolumeDetailsQuery(
        {
            projectName: paramProjectName,
            volumeId: paramVolumeId,
        },
        {
            refetchOnMountOrArgChange: true,
        },
    );

    return (
        <>
            {isLoading && (
                <Container>
                    <Loader />
                </Container>
            )}

            {data && (
                <Container header={<Header variant="h2">{t('common.general')}</Header>}>
                    <ColumnLayout columns={4} variant="text-grid">
                        <div>
                            <Box variant="awsui-key-label">{t('volume.project')}</Box>
                            <div>
                                <NavigateLink href={ROUTES.PROJECT.DETAILS.FORMAT(data.project_name)}>
                                    {data.project_name}
                                </NavigateLink>
                            </div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.user')}</Box>
                            <div>
                                <NavigateLink href={ROUTES.USER.DETAILS.FORMAT(data.user)}>{data.user}</NavigateLink>
                            </div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.status')}</Box>
                            <div>
                                {data.deleted ? (
                                    <StatusIndicator type="error">{t('volume.statuses.deleted')}</StatusIndicator>
                                ) : (
                                    <StatusIndicator type={getStatusIconType(data.status)}>
                                        {t(`volume.statuses.${data.status}`)}
                                    </StatusIndicator>
                                )}
                            </div>
                        </div>

                        {data.status_message && (
                            <div>
                                <Box variant="awsui-key-label">{t('volume.status_message')}</Box>
                                <div>{data.status_message}</div>
                            </div>
                        )}

                        <div>
                            <Box variant="awsui-key-label">{t('volume.created')}</Box>
                            <div>{format(new Date(data.created_at), DATE_TIME_FORMAT)}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.finished')}</Box>
                            <div>{getVolumeFinished(data)}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.backend')}</Box>
                            <div>{formatBackend(data.configuration.backend)}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.region')}</Box>
                            <div>{data.configuration.region || '-'}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.availability_zone')}</Box>
                            <div>{data.provisioning_data?.availability_zone ?? '-'}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.size')}</Box>
                            <div>{formatVolumeSize(data)}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.volume_id')}</Box>
                            <div>{data.volume_id ?? '-'}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.external')}</Box>
                            <div>{data.external ? t('common.yes') : t('common.no')}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.auto_cleanup_duration')}</Box>
                            <div>{formatAutoCleanupDuration(data.configuration.auto_cleanup_duration)}</div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.price')}</Box>
                            <div>
                                {typeof data.provisioning_data?.price === 'number'
                                    ? `$${data.provisioning_data.price.toFixed(2)}`
                                    : '-'}
                            </div>
                        </div>

                        <div>
                            <Box variant="awsui-key-label">{t('volume.cost')}</Box>
                            <div>{data.cost ? `$${data.cost.toFixed(2)}` : '-'}</div>
                        </div>
                    </ColumnLayout>
                </Container>
            )}
        </>
    );
};
