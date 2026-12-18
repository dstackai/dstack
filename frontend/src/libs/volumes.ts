import { format } from 'date-fns';
import { StatusIndicatorProps } from '@cloudscape-design/components';

import { DATE_TIME_FORMAT } from 'consts';

export const getStatusIconType = (status: IVolume['status']): StatusIndicatorProps['type'] => {
    switch (status) {
        case 'failed':
            return 'error';
        case 'active':
            return 'success';
        case 'provisioning':
            return 'in-progress';
        case 'submitted':
        default:
            console.error(new Error('Undefined volume status'));
    }
};

export const getVolumeFinished = (volume: IVolume): string => {
    if (!volume.deleted_at && volume.status != 'failed') {
        return '-';
    }
    let finished = volume.last_processed_at;
    if (volume.deleted_at) {
        finished = volume.deleted_at;
    }
    return format(new Date(finished), DATE_TIME_FORMAT);
};

export const formatVolumeSize = (volume: IVolume): string => {
    const size = volume.provisioning_data?.size_gb ?? volume.configuration.size;
    return typeof size === 'number' ? `${size}GB` : '-';
};

const DURATION_UNITS: [string, number][] = [
    ['d', 24 * 60 * 60],
    ['h', 60 * 60],
    ['m', 60],
];

export const formatAutoCleanupDuration = (seconds: number | null | undefined): string => {
    if (typeof seconds !== 'number' || seconds <= 0) {
        return 'Off';
    }
    for (const [unit, unitSeconds] of DURATION_UNITS) {
        if (seconds % unitSeconds === 0) {
            return `${seconds / unitSeconds}${unit}`;
        }
    }
    return `${seconds}s`;
};
