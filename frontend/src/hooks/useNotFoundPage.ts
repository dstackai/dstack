import { useEffect } from 'react';

import { riseRouterException } from 'libs';
import { isNotFoundError } from 'libs/serverErrors';

/**
 * Shows the router's not found page if the request failed because the resource does not exist.
 */
export const useNotFoundPage = (error: unknown) => {
    useEffect(() => {
        if (isNotFoundError(error)) {
            riseRouterException();
        }
    }, [error]);
};
