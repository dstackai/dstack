import React, { useCallback } from 'react';
import { useTranslation } from 'react-i18next';

import { Button, ListEmptyMessage } from 'components';

import { NoProjectsMessage, useHasNoProjects } from 'pages/Project/components/NoProjectsMessage';

export const useEmptyMessages = ({
    clearFilter,
    isDisabledClearFilter,
}: {
    clearFilter?: () => void;
    isDisabledClearFilter?: boolean;
}) => {
    const { t } = useTranslation();
    const hasNoProjects = useHasNoProjects();

    const renderEmptyMessage = useCallback<() => React.ReactNode>(() => {
        if (hasNoProjects) {
            return <NoProjectsMessage message={t('fleets.instances.no_projects_message_text')} />;
        }

        return (
            <ListEmptyMessage
                title={t('fleets.instances.empty_message_title')}
                message={t('fleets.instances.empty_message_text')}
            >
                {!isDisabledClearFilter && <Button onClick={clearFilter}>{t('common.clearFilter')}</Button>}
            </ListEmptyMessage>
        );
    }, [hasNoProjects, clearFilter, isDisabledClearFilter]);

    const renderNoMatchMessage = useCallback<() => React.ReactNode>(() => {
        return (
            <ListEmptyMessage
                title={t('fleets.instances.nomatch_message_title')}
                message={t('fleets.instances.nomatch_message_text')}
            >
                {!isDisabledClearFilter && <Button onClick={clearFilter}>{t('common.clearFilter')}</Button>}
            </ListEmptyMessage>
        );
    }, [clearFilter, isDisabledClearFilter]);

    return { renderEmptyMessage, renderNoMatchMessage } as const;
};
