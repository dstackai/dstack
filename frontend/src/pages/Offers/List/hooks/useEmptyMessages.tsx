import React, { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { Button, ListEmptyMessage } from 'components';

import { ROUTES } from 'routes';

import { NoProjectsMessage, useHasNoProjects } from 'pages/Project/components/NoProjectsMessage';

export const useEmptyMessages = ({
    clearFilter,
    projectName,
    groupBySelected,
    ungrouped,
    hasCustomFilters,
    isFleet,
}: {
    clearFilter?: () => void;
    projectName?: string;
    groupBySelected?: boolean;
    ungrouped?: boolean;
    hasCustomFilters?: boolean;
    isFleet?: boolean;
}) => {
    const { t } = useTranslation();
    const navigate = useNavigate();
    const hasNoProjects = useHasNoProjects();

    const renderNoMatchMessage = useCallback<() => React.ReactNode>(() => {
        return (
            <ListEmptyMessage title={t('offer.nomatch_message_title')} message={t('offer.nomatch_message_text')}>
                <Button onClick={clearFilter}>{t('common.clearFilter')}</Button>
            </ListEmptyMessage>
        );
    }, [clearFilter]);

    const renderEmptyMessage = useCallback<() => React.ReactNode>(() => {
        if (!projectName && hasNoProjects) {
            return <NoProjectsMessage message={t('offer.no_projects_message_text')} />;
        }

        if (!projectName) {
            return (
                <ListEmptyMessage
                    title={t('offer.empty_message_title_select_project')}
                    message={t('offer.empty_message_text_select_project')}
                ></ListEmptyMessage>
            );
        }

        if (!groupBySelected && !ungrouped) {
            return (
                <ListEmptyMessage
                    title={t('offer.empty_message_title_select_groupBy')}
                    message={t('offer.empty_message_text_select_groupBy')}
                ></ListEmptyMessage>
            );
        }

        if (hasCustomFilters) {
            return renderNoMatchMessage();
        }

        return (
            <ListEmptyMessage
                title={t('offer.empty_message_title')}
                message={t(isFleet ? 'offer.empty_message_text_fleet' : 'offer.empty_message_text')}
            >
                <Button onClick={() => navigate(ROUTES.PROJECT.DETAILS.SETTINGS.FORMAT(projectName) + '#backends')}>
                    {t('common.settings')}
                </Button>
            </ListEmptyMessage>
        );
    }, [projectName, hasNoProjects, groupBySelected, ungrouped, hasCustomFilters, renderNoMatchMessage, isFleet]);

    return { renderEmptyMessage, renderNoMatchMessage } as const;
};
