import React from 'react';
import { useTranslation } from 'react-i18next';
import { format } from 'date-fns';

import { Icon, NavigateLink, StatusIndicator, Tooltip } from 'components';

import { DATE_TIME_FORMAT } from 'consts';
import { prettyDate } from 'libs';
import { formatGpu, formatResources } from 'libs/resources';
import { getRepoNameFromRun, getRunPriority, getStatusIconColor, getStatusIconType } from 'libs/run';
import { ROUTES } from 'routes';

import { ImagePullProgress } from 'pages/Runs/components/ImagePullProgress';

import { getLatestJobSubmission } from '../../Details/Jobs/List/helpers';
import {
    formatUniqueValues,
    getCountedValueParts,
    getRunListFinishedAt,
    getRunListItemBackendParts,
    getRunListItemError,
    getRunListItemPriceParts,
    getRunListItemProvisioningData,
    getRunListItemStatus,
    getRunListJobName,
    getRunListRunDeployment,
    isRunListJob,
} from '../helpers';

import { TRunListItem } from '../types';

import styles from '../styles.module.scss';

/** A job row is blank in the columns that describe the run as a whole. */
const runCell = (cell: (run: IRun) => React.ReactNode) => (item: TRunListItem) => (isRunListJob(item) ? null : cell(item));

const renderDate = (date: number | string | null | undefined) => {
    if (!date) return null;

    return <Tooltip content={format(new Date(date), DATE_TIME_FORMAT)}>{prettyDate(date)}</Tooltip>;
};

const renderSecondary = (text: string) => <span className={styles.secondary}>{text}</span>;

/** A value with its secondary part in grey: `nebius` and `eu-north1`. */
const renderParts = (parts: [string, string] | null) => {
    if (!parts) return null;

    const [value, secondary] = parts;

    return (
        <>
            {value}
            {secondary && <> {renderSecondary(secondary)}</>}
        </>
    );
};

export const useColumnsDefinitions = () => {
    const { t } = useTranslation();

    const columns = [
        {
            id: 'run_name',
            header: t('projects.run.run_name'),
            cell: (item: TRunListItem) => {
                if (isRunListJob(item)) {
                    return (
                        <NavigateLink
                            href={ROUTES.PROJECT.DETAILS.JOBS.DETAILS.FORMAT(
                                item.run.project_name,
                                getLatestJobSubmission(item.job)?.id ?? '',
                            )}
                        >
                            {getRunListJobName(item)}
                        </NavigateLink>
                    );
                }

                const deployment = getRunListRunDeployment(item);

                return (
                    <>
                        {item.id !== null ? (
                            <NavigateLink href={ROUTES.PROJECT.DETAILS.RUNS.DETAILS.FORMAT(item.project_name, item.id)}>
                                {item.run_spec.run_name}
                            </NavigateLink>
                        ) : (
                            item.run_spec.run_name
                        )}
                        {deployment && <> {renderSecondary(deployment)}</>}
                    </>
                );
            },
        },
        {
            id: 'project',
            header: `${t('projects.run.project')}`,
            cell: runCell((item) => (
                <NavigateLink href={ROUTES.PROJECT.DETAILS.FORMAT(item.project_name)}>{item.project_name}</NavigateLink>
            )),
        },
        {
            id: 'repo',
            header: `${t('projects.run.repo')}`,
            cell: runCell(getRepoNameFromRun),
        },
        {
            id: 'hub_user_name',
            header: `${t('projects.run.hub_user_name')}`,
            cell: runCell((item) => <NavigateLink href={ROUTES.USER.DETAILS.FORMAT(item.user)}>{item.user}</NavigateLink>),
        },
        {
            id: 'submitted_at',
            header: t('projects.run.submitted_at'),
            cell: (item: TRunListItem) =>
                renderDate(isRunListJob(item) ? getLatestJobSubmission(item.job)?.submitted_at : item.submitted_at),
        },
        {
            id: 'finished_at',
            header: t('projects.run.finished_at'),
            cell: (item: TRunListItem) =>
                renderDate(isRunListJob(item) ? getLatestJobSubmission(item.job)?.finished_at : getRunListFinishedAt(item)),
        },
        {
            id: 'status',
            header: t('projects.run.status'),
            cell: (item: TRunListItem) => {
                const { status, terminationReason, statusMessage, pullProgress, exitCode } = getRunListItemStatus(item);
                const type = getStatusIconType(status, terminationReason);
                const color = getStatusIconColor(status, terminationReason, statusMessage);
                // An exit code other than 0 is shown with the error.
                const exitError = exitCode ? t('projects.run.exit_code', { code: exitCode }) : null;
                const error = [exitError, getRunListItemError(item)].filter(Boolean).join('. ');
                // The error icon is red when the status itself is red.
                const isRedStatus = color ? color === 'red' : type === 'error';

                return (
                    <StatusIndicator type={type} colorOverride={color}>
                        {exitCode === null ? statusMessage : t('projects.run.exited')}
                        {pullProgress && (
                            <>
                                &nbsp;
                                <ImagePullProgress progress={pullProgress} />
                            </>
                        )}
                        {error && (
                            <>
                                &nbsp;
                                <Tooltip content={error}>
                                    <Icon name="status-warning" variant={isRedStatus ? 'error' : 'warning'} ariaLabel={error} />
                                </Tooltip>
                            </>
                        )}
                    </StatusIndicator>
                );
            },
        },
        {
            id: 'error',
            header: t('projects.run.error'),
            cell: getRunListItemError,
        },
        {
            id: 'priority',
            header: t('projects.run.priority'),
            cell: runCell(getRunPriority),
        },
        {
            id: 'cost',
            header: `${t('projects.run.cost')}`,
            cell: runCell((item) => `$${item.cost.toFixed(2)}`),
        },
        {
            id: 'gpu',
            header: `${t('projects.run.gpu')}`,
            cell: (item: TRunListItem) =>
                renderParts(
                    getCountedValueParts(
                        getRunListItemProvisioningData(item).map(({ instance_type }) => formatGpu(instance_type.resources)),
                    ),
                ),
        },
        {
            id: 'resources',
            header: `${t('projects.run.resources')}`,
            cell: (item: TRunListItem) =>
                renderParts(
                    getCountedValueParts(
                        getRunListItemProvisioningData(item).map(({ instance_type }) =>
                            formatResources(instance_type.resources),
                        ),
                    ),
                ),
        },
        {
            id: 'spot',
            header: `${t('projects.run.spot')}`,
            cell: (item: TRunListItem) =>
                formatUniqueValues(
                    getRunListItemProvisioningData(item).map(({ instance_type }) =>
                        t(instance_type.resources.spot ? 'common.yes' : 'common.no'),
                    ),
                ),
        },
        {
            id: 'price',
            header: `${t('projects.run.price')}`,
            cell: (item: TRunListItem) => renderParts(getRunListItemPriceParts(item)),
        },
        {
            id: 'instance',
            header: `${t('projects.run.instance')}`,
            cell: (item: TRunListItem) =>
                formatUniqueValues(getRunListItemProvisioningData(item).map(({ instance_type }) => instance_type.name)),
        },
        {
            id: 'region',
            header: `${t('projects.run.region')}`,
            cell: (item: TRunListItem) => formatUniqueValues(getRunListItemProvisioningData(item).map(({ region }) => region)),
        },
        {
            id: 'backend',
            header: `${t('projects.run.backend')}`,
            cell: (item: TRunListItem) => renderParts(getRunListItemBackendParts(item)),
        },
    ];

    return { columns } as const;
};
