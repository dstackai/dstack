import React, { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Outlet } from 'react-router-dom';

import { ContentLayout, DetailsHeader, Tabs } from 'components';

import { useBreadcrumbs } from 'hooks';
import { riseRouterException } from 'libs';
import { ROUTES } from 'routes';

import { useJobSubmissionData } from './hooks';

import styles from './styles.module.scss';

enum CodeTab {
    Details = 'details',
    Metrics = 'metrics',
    Logs = 'logs',
    Events = 'Events',
}

export const JobDetailsPage: React.FC = () => {
    const { t } = useTranslation();
    const { projectName, jobSubmissionId, data, error } = useJobSubmissionData();
    const jobName = data?.job.job_spec.job_name ?? '';
    const runUrl = ROUTES.PROJECT.DETAILS.RUNS.DETAILS.FORMAT(projectName, data?.run_id ?? '');

    useEffect(() => {
        // eslint-disable-next-line @typescript-eslint/ban-ts-comment
        // @ts-ignore
        if (error?.status === 404) {
            riseRouterException();
        }
    }, [error]);

    useBreadcrumbs([
        {
            text: t('navigation.project_other'),
            href: ROUTES.PROJECT.LIST,
        },
        {
            text: projectName,
            href: ROUTES.PROJECT.DETAILS.FORMAT(projectName),
        },
        {
            text: t('projects.runs'),
            href: ROUTES.RUNS.LIST,
        },
        {
            text: data?.run_name ?? '',
            href: runUrl,
        },
        {
            text: t('projects.run.jobs'),
            href: runUrl,
        },
        {
            text: jobName,
            href: ROUTES.PROJECT.DETAILS.JOBS.DETAILS.FORMAT(projectName, jobSubmissionId),
        },
    ]);

    return (
        <div className={styles.page}>
            <ContentLayout header={<DetailsHeader title={jobName} />}>
                <Tabs
                    withNavigation
                    tabs={[
                        {
                            label: 'Details',
                            id: CodeTab.Details,
                            href: ROUTES.PROJECT.DETAILS.JOBS.DETAILS.FORMAT(projectName, jobSubmissionId),
                        },
                        {
                            label: 'Logs',
                            id: CodeTab.Logs,
                            href: ROUTES.PROJECT.DETAILS.JOBS.DETAILS.LOGS.FORMAT(projectName, jobSubmissionId),
                        },
                        {
                            label: 'Metrics',
                            id: CodeTab.Metrics,
                            href: ROUTES.PROJECT.DETAILS.JOBS.DETAILS.METRICS.FORMAT(projectName, jobSubmissionId),
                        },
                        {
                            label: 'Events',
                            id: CodeTab.Events,
                            href: ROUTES.PROJECT.DETAILS.JOBS.DETAILS.EVENTS.FORMAT(projectName, jobSubmissionId),
                        },
                    ]}
                />

                <Outlet />
            </ContentLayout>
        </div>
    );
};
