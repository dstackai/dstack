import React from 'react';
import { useTranslation } from 'react-i18next';

import { NavigateLink, StatusIndicator } from 'components';

import { getStatusIconType } from 'libs/run';
import { ROUTES } from 'routes';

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
    getJobProbesStatuses,
    getJobStatus,
    getJobStatusMessage,
    getJobSubmittedAt,
    getJobTerminationReason,
} from './helpers';

export const useColumnsDefinitions = ({ projectName, runPriority }: { projectName: string; runPriority?: number | null }) => {
    const { t } = useTranslation();

    const columns = [
        {
            id: 'job_name',
            header: t('projects.run.job_name'),
            cell: (item: IJob) => (
                <NavigateLink
                    href={ROUTES.PROJECT.DETAILS.JOBS.DETAILS.FORMAT(
                        projectName,
                        item.job_submissions[item.job_submissions.length - 1]?.id ?? '',
                    )}
                >
                    {item.job_spec.job_name}
                </NavigateLink>
            ),
        },
        {
            id: 'submitted_at',
            header: t('projects.run.submitted_at'),
            cell: getJobSubmittedAt,
        },
        {
            id: 'finished_at',
            header: t('projects.run.finished_at'),
            cell: getJobFinishedAt,
        },
        {
            id: 'status',
            header: t('projects.run.status'),
            cell: (item: IJob) => {
                const status = getJobStatus(item);
                const pullProgress = getJobImagePullProgress(item);

                return (
                    <StatusIndicator type={getStatusIconType(status, getJobTerminationReason(item))}>
                        {getJobStatusMessage(item)}
                        {pullProgress && (
                            <>
                                &nbsp;
                                <ImagePullProgress progress={pullProgress} />
                            </>
                        )}
                    </StatusIndicator>
                );
            },
        },
        {
            id: 'probe',
            header: t('projects.run.probe'),
            cell: (item: IJob) => {
                const statuses = getJobProbesStatuses(item);
                return statuses.map((statusType, index) => <StatusIndicator key={index} type={statusType} />);
            },
        },
        {
            id: 'priority',
            header: t('projects.run.priority'),
            cell: () => runPriority,
        },
        {
            id: 'error',
            header: t('projects.run.error'),
            cell: (item: IJob) => getJobError(item),
        },
        {
            id: 'resources',
            header: `${t('projects.run.resources')}`,
            cell: getJobListItemResources,
        },
        {
            id: 'spot',
            header: `${t('projects.run.spot')}`,
            cell: getJobListItemSpot,
        },
        {
            id: 'price',
            header: `${t('projects.run.price')}`,
            cell: getJobListItemPrice,
        },
        {
            id: 'instance',
            header: `${t('projects.run.instance')}`,
            cell: getJobListItemInstance,
        },
        {
            id: 'region',
            header: `${t('projects.run.region')}`,
            cell: getJobListItemRegion,
        },
        {
            id: 'backend',
            header: `${t('projects.run.backend')}`,
            cell: getJobListItemBackend,
        },
    ];

    return { columns } as const;
};
