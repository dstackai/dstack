import React from 'react';
import { useTranslation } from 'react-i18next';

import { Box, ColumnLayout, Container, Header, Loader, StatusIndicator } from 'components';

import { getStatusIconType } from 'libs/run';

import { ImagePullProgress } from 'pages/Runs/components/ImagePullProgress';

import {
    getJobError,
    getJobFinishedAt,
    getJobImagePullProgress,
    getJobListItemBackend,
    getJobListItemInstance,
    getJobListItemPrice,
    getJobListItemRegion,
    getJobListItemResources,
    getJobListItemSpot,
    getJobStatus,
    getJobStatusMessage,
    getJobSubmittedAt,
    getJobTerminationReason,
} from '../../List/helpers';
import { useJobSubmissionData } from '../hooks';

import styles from './styles.module.scss';

export const JobDetails = () => {
    const { t } = useTranslation();
    const { data, isLoading } = useJobSubmissionData();
    const jobData = data?.job;

    if (isLoading)
        return (
            <Container>
                <Loader />
            </Container>
        );

    if (!jobData) return null;

    const pullProgress = getJobImagePullProgress(jobData);

    return (
        <div className={styles.details}>
            <Container header={<Header variant="h2">{t('common.general')}</Header>}>
                <ColumnLayout columns={4} variant="text-grid">
                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.submitted_at')}</Box>
                        <div>{getJobSubmittedAt(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.finished_at')}</Box>
                        <div>{getJobFinishedAt(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.status')}</Box>
                        <div>
                            <StatusIndicator type={getStatusIconType(getJobStatus(jobData), getJobTerminationReason(jobData))}>
                                {getJobStatusMessage(jobData)}
                                {pullProgress && (
                                    <>
                                        &nbsp;
                                        <ImagePullProgress progress={pullProgress} />
                                    </>
                                )}
                            </StatusIndicator>
                        </div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.error')}</Box>
                        <div>{getJobError(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.backend')}</Box>
                        <div>{getJobListItemBackend(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.region')}</Box>
                        <div>{getJobListItemRegion(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.instance')}</Box>
                        <div>{getJobListItemInstance(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.resources')}</Box>
                        <div>{getJobListItemResources(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.spot')}</Box>
                        <div>{getJobListItemSpot(jobData)}</div>
                    </div>

                    <div>
                        <Box variant="awsui-key-label">{t('projects.run.price')}</Box>
                        <div>{getJobListItemPrice(jobData)}</div>
                    </div>
                </ColumnLayout>
            </Container>
        </div>
    );
};
