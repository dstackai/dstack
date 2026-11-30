import React, { useEffect } from 'react';
import { useListener } from 'react-bus';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';

import { Box, ColumnLayout, Container, Header, LineChart } from 'components';

import { riseRouterException } from 'libs';
import { useGetRunQuery } from 'services/run';

import { RUN_DETAILS_REFRESH_LIST_EVENT } from '../../constants';
import { useJobSubmissionData } from '../Details/hooks';
import { bytesFormatter, formatPercent, formatTime } from './helpers';
import { useMetricsData } from './useMetricsData';

/**
 * Metrics of the latest submission of the run's first job.
 */
export const RunMetrics: React.FC = () => {
    const params = useParams();
    const paramProjectName = params.projectName ?? '';
    const paramRunId = params.runId ?? '';

    const {
        data: runData,
        isLoading: isLoadingRun,
        error: runError,
    } = useGetRunQuery({
        project_name: paramProjectName,
        id: paramRunId,
    });

    useEffect(() => {
        // eslint-disable-next-line @typescript-eslint/ban-ts-comment
        // @ts-ignore
        if (runError?.status === 404) {
            riseRouterException();
        }
    }, [runError]);

    return (
        <MetricsCharts
            params={{
                project_name: paramProjectName,
                run_name: runData?.run_spec.run_name ?? '',
                run_id: runData?.id ?? '',
                job_num: 0,
                replica_num: 0,
                limit: 1000,
            }}
            isLoadingParams={isLoadingRun}
        />
    );
};

export const JobMetrics: React.FC = () => {
    const { projectName, jobSubmissionId, data, isLoading } = useJobSubmissionData();

    return (
        <MetricsCharts
            params={{
                project_name: projectName,
                run_name: data?.run_name ?? '',
                run_id: data?.run_id ?? '',
                job_num: data?.job.job_spec.job_num ?? 0,
                replica_num: data?.job.job_spec.replica_num ?? 0,
                job_submission_id: jobSubmissionId,
                limit: 1000,
            }}
            isLoadingParams={isLoading}
        />
    );
};

const MetricsCharts: React.FC<{ params: TJobMetricsRequestParams; isLoadingParams: boolean }> = ({
    params,
    isLoadingParams,
}) => {
    const { t } = useTranslation();

    const {
        cpuChartProps,
        memoryChartProps,
        eachGPUChartProps,
        eachGPUMemoryChartProps,
        isLoading,
        refetch: refetchMetrics,
    } = useMetricsData(params);

    useListener(RUN_DETAILS_REFRESH_LIST_EVENT, refetchMetrics);

    const statusType = isLoading || isLoadingParams ? 'loading' : 'finished';

    const defaultChartProps = {
        height: 300,
        xTitle: 'Time',
        empty: (
            <Box textAlign="center" color="inherit">
                <b>No data available</b>
                <Box variant="p" color="inherit">
                    There is no data available
                </Box>
            </Box>
        ),
        noMatch: (
            <Box textAlign="center" color="inherit">
                <b>No matching data</b>
                <Box variant="p" color="inherit">
                    There is no matching data to display
                </Box>
            </Box>
        ),
    };

    return (
        <ColumnLayout columns={2}>
            <Container header={<Header variant="h2">{t('projects.run.metrics.cpu_utilization')}</Header>}>
                <LineChart
                    statusType={statusType}
                    series={cpuChartProps.series}
                    yTitle="Load"
                    {...defaultChartProps}
                    xDomain={cpuChartProps.xDomain}
                    yDomain={cpuChartProps.yDomain}
                    i18nStrings={{
                        xTickFormatter: formatTime,
                        yTickFormatter: formatPercent,
                    }}
                    hideFilter
                    hideLegend
                    xScaleType="time"
                />
            </Container>

            <Container header={<Header variant="h2">{t('projects.run.metrics.memory_used')}</Header>}>
                <LineChart
                    statusType={statusType}
                    series={memoryChartProps.series}
                    yTitle="Memory used"
                    {...defaultChartProps}
                    xDomain={memoryChartProps.xDomain}
                    yDomain={memoryChartProps.yDomain}
                    i18nStrings={{
                        xTickFormatter: formatTime,
                        yTickFormatter: bytesFormatter,
                    }}
                    hideFilter
                    hideLegend
                    xScaleType="time"
                />
            </Container>

            <Container header={<Header variant="h2">{t('projects.run.metrics.per_each_cpu_utilization')}</Header>}>
                <LineChart
                    statusType={statusType}
                    series={eachGPUChartProps.series}
                    yTitle="Load"
                    {...defaultChartProps}
                    xDomain={eachGPUChartProps.xDomain}
                    yDomain={eachGPUChartProps.yDomain}
                    i18nStrings={{
                        xTickFormatter: formatTime,
                        yTickFormatter: formatPercent,
                        filterPlaceholder: 'Filter data',
                    }}
                    xScaleType="time"
                />
            </Container>

            <Container header={<Header variant="h2">{t('projects.run.metrics.per_each_memory_used')}</Header>}>
                <LineChart
                    statusType={statusType}
                    series={eachGPUMemoryChartProps.series}
                    yTitle="Memory used"
                    {...defaultChartProps}
                    xDomain={eachGPUMemoryChartProps.xDomain}
                    yDomain={eachGPUMemoryChartProps.yDomain}
                    i18nStrings={{
                        xTickFormatter: formatTime,
                        yTickFormatter: bytesFormatter,
                        filterPlaceholder: 'Filter data',
                    }}
                    xScaleType="time"
                />
            </Container>
        </ColumnLayout>
    );
};
