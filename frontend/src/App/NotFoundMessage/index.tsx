import React from 'react';
import { useTranslation } from 'react-i18next';
import { isRouteErrorResponse, useRouteError } from 'react-router-dom';

import { AuthErrorMessage } from '../AuthErrorMessage';

/**
 * Route error element shown inside the app layout when a page's resource does not exist.
 * Other errors are rethrown to the error element of the parent route.
 */
export const NotFoundMessage: React.FC = () => {
    const { t } = useTranslation();
    const error = useRouteError();

    const isNotFound = (error instanceof Response || isRouteErrorResponse(error)) && error.status === 404;

    if (!isNotFound) {
        throw error;
    }

    return <AuthErrorMessage title={t('common.not_found')} text={t('common.not_found_message')} />;
};
