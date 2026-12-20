import React from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { Button, ListEmptyMessage } from 'components';

import { useAppSelector } from 'hooks';
import { ROUTES } from 'routes';
import { useGetProjectsQuery } from 'services/project';

import { selectUserName } from 'App/slice';

import { useCheckAvailableProjectPermission } from '../../hooks/useCheckAvailableProjectPermission';

/**
 * Whether the user has no projects. Not known, so `false`, until the user's projects are loaded.
 */
export const useHasNoProjects = (): boolean => {
    const userName = useAppSelector(selectUserName);
    const { data } = useGetProjectsQuery({ username: userName ?? '', limit: 2 }, { skip: !userName });

    return data?.data.length === 0;
};

/**
 * The empty state of a page that shows what projects have, for a user without projects.
 * `message` says what the page needs a project for.
 */
export const NoProjectsMessage: React.FC<{ message: string }> = ({ message }) => {
    const { t } = useTranslation();
    const navigate = useNavigate();
    const { isAvailableProjectManaging } = useCheckAvailableProjectPermission();

    return (
        <ListEmptyMessage title={t('projects.empty_message_title')} message={message}>
            {isAvailableProjectManaging && (
                <Button variant="primary" onClick={() => navigate(ROUTES.PROJECT.ADD)}>
                    {t('common.create')}
                </Button>
            )}
        </ListEmptyMessage>
    );
};
