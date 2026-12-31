import { CollectionPreferencesProps } from 'components';

export const DEFAULT_PREFERENCES: CollectionPreferencesProps.Preferences = {
    pageSize: 30,
    contentDisplay: [
        { id: 'run_name', visible: true },
        { id: 'gpu', visible: true },
        { id: 'status', visible: true },
        { id: 'backend', visible: true },
        { id: 'project', visible: true },
        { id: 'hub_user_name', visible: true },
        { id: 'submitted_at', visible: true },
        { id: 'price', visible: true },
        { id: 'cost', visible: true },
        // hidden by default
        { id: 'finished_at', visible: false },
        { id: 'resources', visible: false },
        { id: 'spot', visible: false },
        { id: 'region', visible: false },
        { id: 'error', visible: false },
        { id: 'priority', visible: false },
        { id: 'repo', visible: false },
        { id: 'instance', visible: false },
    ],
    wrapLines: false,
    stripedRows: false,
    contentDensity: 'comfortable',
};
