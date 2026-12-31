import {
    compact as _compact,
    countBy as _countBy,
    groupBy as _groupBy,
    sortBy as _sortBy,
    uniq as _uniq,
    uniqBy as _uniqBy,
} from 'lodash';

import { capitalize } from 'libs';
import { formatBackend } from 'libs/fleet';
import { formatResources } from 'libs/resources';
import { getRunError, getRunImagePullProgress, getRunStatus, getRunStatusMessage, getRunStatusSubmission } from 'libs/run';

import { getBaseUrl } from 'App/helpers';

import { finishedJobs, finishedRunStatuses } from '../constants';
import {
    getJobError,
    getJobImagePullProgress,
    getJobStatus,
    getJobStatusMessage,
    getJobTerminationReason,
    getLatestJobSubmission,
} from '../Details/Jobs/List/helpers';

import { IRunListJob, TRunListItem } from './types';

export const getGroupedRunsByProjectAndRepoID = (runs: IRun[]) => {
    return _groupBy(runs, ({ project_name }) => project_name);
};

export const getRunListItemResources = (run: IRun) => {
    if (run.jobs.length > 1) {
        return '-';
    }

    const resources = run.latest_job_submission?.job_provisioning_data?.instance_type?.resources;
    return resources ? formatResources(resources) : '-';
};

export const getRunListItemSpotLabelKey = (run: IRun) => {
    if (run.jobs.length > 1) {
        return '-';
    }

    if (run.latest_job_submission?.job_provisioning_data?.instance_type?.resources?.spot) {
        return 'common.yes';
    }

    return 'common.no';
};

export const getRunListItemSpot = (run: IRun) => {
    if (run.jobs.length > 1) {
        return '-';
    }

    return run.latest_job_submission?.job_provisioning_data?.instance_type?.resources?.spot?.toString() ?? '-';
};

export const getRunListItemPrice = (run: IRun) => {
    const unFinishedJobs = run.jobs.filter((job) => !finishedJobs.includes(getJobStatus(job)));

    if (run.jobs.length > 1) {
        return `$${unFinishedJobs.reduce<number>((acc, job) => {
            const price = job.job_submissions?.[job.job_submissions.length - 1]?.job_provisioning_data?.price;

            if (price) acc += price;

            return acc;
        }, 0)}`;
    }

    return run.latest_job_submission?.job_provisioning_data?.price
        ? `$${run.latest_job_submission?.job_provisioning_data?.price}`
        : null;
};

export const getRunListItemInstanceId = (run: IRun) => {
    if (run.jobs.length > 1) {
        return '-';
    }

    return run.latest_job_submission?.job_provisioning_data?.instance_id ?? '-';
};

export const getRunListItemRegion = (run: IRun) => {
    if (run.jobs.length > 1) {
        return '-';
    }

    return run.latest_job_submission?.job_provisioning_data?.region ?? '-';
};

export const getRunListItemBackend = (run: IRun) => {
    if (run.jobs.length > 1) {
        return '-';
    }

    return formatBackend(run.latest_job_submission?.job_provisioning_data?.backend);
};

export const getRunListItemServiceUrl = (run: IRun) => {
    const url = run.service?.url;
    if (!url) return null;
    return url.startsWith('/') ? `${getBaseUrl()}${url}` : url;
};

export const getRunListItemSchedule = (run: IRun) => {
    if (run.run_spec.configuration.type != 'task' || !run.run_spec.configuration.schedule) return null;

    return run.run_spec.configuration.schedule.cron.join(', ');
};

export const getRunListFinishedAt = (run: IRun) => {
    if (!run.latest_job_submission || !run.latest_job_submission.finished_at || !finishedRunStatuses.includes(run.status)) {
        return null;
    }
    return run.latest_job_submission.finished_at;
};

export const isRunListJob = (item: TRunListItem): item is IRunListJob => 'job' in item;

export const getRunListItemId = (item: TRunListItem): string => {
    return isRunListJob(item) ? `${item.run.id}/${item.job.job_spec.job_name}` : item.id;
};

/** The name of the only replica group of a service without `groups`, as on the server. */
const DEFAULT_REPLICA_GROUP_NAME = '0';

/** The number `dstack ps` gives the job's replica group: its position in the service configuration. */
const getReplicaGroupIndex = (run: IRun, job: IJob): number | null => {
    const { configuration } = run.run_spec;
    if (configuration.type !== 'service') return null;

    const groupNames = configuration.groups?.map(({ name }) => name) ?? [DEFAULT_REPLICA_GROUP_NAME];
    const index = groupNames.indexOf(job.job_spec.replica_group ?? DEFAULT_REPLICA_GROUP_NAME);
    return index === -1 ? null : index;
};

/** Whether jobs of an earlier deployment are still there, the condition for `dstack ps` to show `deployment=N`. */
const isDeploymentInProgress = (run: IRun): boolean => {
    return run.jobs.some((job) => {
        const submission = getLatestJobSubmission(job);
        return !!submission && !finishedJobs.includes(submission.status) && submission.deployment_num !== run.deployment_num;
    });
};

/** The jobs of a run as rows, in the order `dstack ps` lists them. */
export const getRunListJobs = (run: IRun): IRunListJob[] => {
    return _sortBy(run.jobs, [
        (job) => getReplicaGroupIndex(run, job) ?? Infinity,
        (job) => job.job_spec.replica_num,
        (job) => job.job_spec.job_num,
    ]).map((job) => ({ run, job }));
};

/** `deployment=N` of a run while a new deployment replaces its jobs, as in `dstack ps`. */
export const getRunListRunDeployment = (run: IRun): string | null => {
    return isDeploymentInProgress(run) ? `deployment=${run.deployment_num}` : null;
};

/** The job's name as in `dstack ps`: `group=N replica=N` with several replicas, `job=N` with several jobs in one, `deployment=N` during a deployment. */
export const getRunListJobName = ({ run, job }: IRunListJob): string => {
    const jobsByReplica = _groupBy(run.jobs, ({ job_spec }) => job_spec.replica_num);
    const showReplica = Object.keys(jobsByReplica).length > 1;
    const showJob = Object.values(jobsByReplica).some((jobs) => jobs.length > 1);
    const groupIndex = getReplicaGroupIndex(run, job);

    return [
        showReplica && groupIndex !== null && `group=${groupIndex}`,
        showReplica && `replica=${job.job_spec.replica_num}`,
        showJob && `job=${job.job_spec.job_num}`,
        isDeploymentInProgress(run) && `deployment=${getLatestJobSubmission(job)?.deployment_num}`,
    ]
        .filter(Boolean)
        .join(' ');
};

/** The instances of the row's jobs; an active run with several jobs counts only its unfinished ones. */
export const getRunListItemProvisioningData = (item: TRunListItem): IJobProvisioningData[] => {
    let jobs: IJob[];

    if (isRunListJob(item)) {
        jobs = [item.job];
    } else if (item.jobs.length > 1 && !finishedRunStatuses.includes(item.status)) {
        jobs = item.jobs.filter((job) => !finishedJobs.includes(getJobStatus(job)));
    } else {
        jobs = item.jobs;
    }

    return _compact(jobs.map((job) => getLatestJobSubmission(job)?.job_provisioning_data));
};

/** Each distinct value once: `us-east-1, eu-west-1`. */
export const formatUniqueValues = (values: string[]): string => {
    return _uniq(values).join(', ');
};

/** The first value with the number of jobs that share it, and how many more distinct values as the secondary part. */
export const getCountedValueParts = (values: (string | null)[]): [string, string] | null => {
    const [first, ...others] = Object.entries(_countBy(_compact(values)));

    if (!first) return null;

    const [value, count] = first;

    return [count > 1 ? `${value} × ${count}` : value, others.length ? `+${others.length}` : ''];
};

/** The backend, and its region as the secondary part; a run on several shows the first and how many more. */
export const getRunListItemBackendParts = (item: TRunListItem): [string, string] | null => {
    const [first, ...others] = _uniqBy(getRunListItemProvisioningData(item), ({ backend, region }) => `${backend} ${region}`);

    if (!first) return null;

    const more = others.length ? `+${others.length}` : '';

    return [formatBackend(first.backend), [first.region, more].filter(Boolean).join(' ')];
};

/** The hourly price, and `spot` as the secondary part; a run with several jobs shows their sum. */
export const getRunListItemPriceParts = (item: TRunListItem): [string, string] | null => {
    const data = getRunListItemProvisioningData(item).filter(({ price }) => price);

    if (!data.length) return null;

    const price = data.reduce((sum, { price }) => sum + price, 0);
    const isSpot = data.every(({ instance_type }) => instance_type.resources.spot);

    return [`$${Number(price.toFixed(4))}`, isSpot ? 'spot' : ''];
};

export const getRunListItemError = (item: TRunListItem): string | null => {
    if (!isRunListJob(item) && item.jobs.length <= 1) return getRunError(item);

    // A run with several jobs shows only its own error: each job row shows the job's.
    const error = isRunListJob(item) ? getJobError(item.job) : item.error;

    return error ? capitalize(error) : null;
};

/** The exit code of a job that ended by itself, as in the status `exited (N)`; null otherwise. */
const getExitCode = (submission?: IJobSubmission | null): number | null => {
    if (submission?.status === 'done') return 0;

    const isExited = submission?.status === 'failed' && submission.termination_reason === 'container_exited_with_error';
    const exitStatus = submission?.exit_status ?? null;

    if (!isExited || exitStatus === null) return null;

    // A signal `N` is stored as `-N` and shown as `128 + N`; `-1` is kept, as on the server.
    return exitStatus < -1 ? 128 - exitStatus : exitStatus;
};

export const getRunListItemStatus = (item: TRunListItem) => {
    if (isRunListJob(item)) {
        return {
            status: getJobStatus(item.job),
            terminationReason: getJobTerminationReason(item.job),
            statusMessage: getJobStatusMessage(item.job) ?? '',
            pullProgress: getJobImagePullProgress(item.job),
            exitCode: getExitCode(getLatestJobSubmission(item.job)),
        };
    }

    return {
        ...getRunStatus(item),
        statusMessage: getRunStatusMessage(item),
        pullProgress: getRunImagePullProgress(item),
        exitCode: getExitCode(getRunStatusSubmission(item)),
    };
};
