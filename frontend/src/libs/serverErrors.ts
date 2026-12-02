import { isArray } from 'lodash';

import { FormFieldError, ResponseServerError } from './types';

export default function serverErrors(error: unknown): error is { data: { message: string } } {
    return (
        typeof error === 'object' &&
        error !== null &&
        'data' in error &&
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        typeof ((error as any).data as any)?.message === 'string'
    );
}

export function isResponseServerFormFieldError(fieldError: unknown): fieldError is FormFieldError {
    return (
        typeof fieldError === 'object' &&
        fieldError !== null &&
        fieldError !== undefined &&
        'loc' in fieldError &&
        'msg' in fieldError &&
        isArray(fieldError?.loc) &&
        typeof fieldError?.msg === 'string'
    );
}

export function isResponseServerError(formErrors: unknown): formErrors is ResponseServerError {
    return (
        typeof formErrors === 'object' &&
        formErrors !== null &&
        formErrors !== undefined &&
        'detail' in formErrors &&
        isArray(formErrors?.detail) &&
        !!formErrors.detail.length &&
        'msg' in formErrors.detail[0]
    );
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function getServerError(error: any): string {
    let errorText = error?.error;

    const errorData = error.data;

    if (isResponseServerError(errorData)) {
        const errorDetail = errorData.detail;

        errorText = errorDetail.flatMap(({ msg }) => msg).join(', ');
    }

    return errorText;
}

/**
 * Whether a request failed because the requested resource does not exist.
 * The server responds with 404 if the project does not exist
 * and with 400 and the `resource_not_exists` code if a resource such as a run does not exist.
 */
export function isNotFoundError(error: unknown): boolean {
    if (typeof error !== 'object' || error === null || !('status' in error)) {
        return false;
    }

    if (error.status === 404) {
        return true;
    }

    const errorData = 'data' in error ? error.data : undefined;

    return (
        error.status === 400 &&
        isResponseServerError(errorData) &&
        errorData.detail.some((detail) => 'code' in detail && detail.code === 'resource_not_exists')
    );
}
