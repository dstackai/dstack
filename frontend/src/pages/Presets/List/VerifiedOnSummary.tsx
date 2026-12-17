import React from 'react';
import { useTranslation } from 'react-i18next';

import { Spinner } from 'components';

import { useGetPresetQuery } from 'services/preset';

import { getVerifiedHardware } from '../helpers';

export const VerifiedOnSummary: React.FC<{ preset: IPreset }> = ({ preset }) => {
    const { t } = useTranslation();
    // Verification belongs to the immutable ID. Reuse it when cards reappear after filtering.
    const { currentData, isFetching, error } = useGetPresetQuery(
        { project_name: preset.project_name, id: preset.id },
        { refetchOnMountOrArgChange: false },
    );
    if (isFetching && !currentData) return <Spinner />;

    const hardware = currentData && !error ? getVerifiedHardware(currentData.spec.preset.verified_on) : null;
    if (!hardware?.length) return <>{t('presets.hardware_unavailable')}</>;

    return (
        <>
            {hardware.map((configuration) => (
                <div key={configuration}>{configuration.replace(/([a-z0-9])([A-Z][a-z])/g, '$1 $2')}</div>
            ))}
        </>
    );
};
