import { CollectionPreferencesProps } from 'components';

import { useLocalStorageState } from 'hooks/useLocalStorageState';

import { DEFAULT_PREFERENCES } from './consts';

export const useRunListPreferences = () => {
    const [preferences, setPreferences] = useLocalStorageState<CollectionPreferencesProps.Preferences>(
        // A new key, so that a column set saved before the GPU column existed doesn't hide it.
        'run-list-preferences-v2',
        DEFAULT_PREFERENCES,
    );

    return [preferences, setPreferences] as const;
};
