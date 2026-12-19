import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';

import { useBreadcrumbs } from 'hooks';
import { ROUTES } from 'routes';
import { useGetPresetQuery } from 'services/preset';

export const usePresetPage = (page: 'details' | 'deploy') => {
    const { t } = useTranslation();
    const { projectName = '', presetId = '' } = useParams();
    const { currentData: preset, isFetching, error } = useGetPresetQuery({ project_name: projectName, id: presetId });
    const deployUrl = ROUTES.PRESETS.DETAILS.DEPLOY.FORMAT(projectName, presetId);

    useBreadcrumbs([
        { text: t('navigation.presets'), href: ROUTES.PRESETS.LIST },
        {
            text: projectName,
            href: `${ROUTES.PRESETS.LIST}?${new URLSearchParams({ project_name: projectName })}`,
        },
        { text: preset?.name ?? presetId, href: ROUTES.PRESETS.DETAILS.FORMAT(projectName, presetId) },
        ...(page === 'deploy' ? [{ text: t('presets.deploy'), href: deployUrl }] : []),
    ]);

    return { projectName, presetId, deployUrl, preset: error ? undefined : preset, loading: isFetching && !preset };
};
