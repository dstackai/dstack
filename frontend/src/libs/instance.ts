import { StatusIndicatorProps } from '@cloudscape-design/components';

export const prettyEnumValue = (value: string): string => {
    return value.replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase());
};

export const getHealthStatusIconType = (healthStatus: THealthStatus): StatusIndicatorProps['type'] => {
    switch (healthStatus) {
        case 'healthy':
            return 'success';
        case 'warning':
            return 'warning';
        case 'failure':
            return 'error';
        default:
            return 'info';
    }
};

export const formatInstanceUsers = (instance: IInstance): string =>
    (instance.users ?? [])
        .map(({ project_name, user }) => (project_name === instance.project_name ? user : `${project_name}/${user}`))
        .join(', ') || '-';

export const formatInstanceStatusText = (instance: IInstance): string => {
    const status = instance.status;

    if (instance.drain && status === 'idle') return 'Drained';

    if ((status === 'idle' || status === 'busy') && instance.total_blocks !== null && instance.total_blocks > 1) {
        return `${instance.busy_blocks}/${instance.total_blocks} ${instance.drain ? 'Draining' : 'Busy'}`;
    }

    if (instance.drain && status === 'busy') return 'Draining';

    return prettyEnumValue(status);
};
