import { isNotFoundError } from './serverErrors';

describe('isNotFoundError', () => {
    test('detects a missing project', () => {
        expect(isNotFoundError({ status: 404, data: { detail: { msg: 'Not found' } } })).toBe(true);
    });

    test('detects a missing resource', () => {
        expect(
            isNotFoundError({
                status: 400,
                data: { detail: [{ msg: 'Run not found', code: 'resource_not_exists' }] },
            }),
        ).toBe(true);
    });

    test('ignores other errors', () => {
        expect(isNotFoundError(undefined)).toBe(false);
        expect(isNotFoundError({ status: 403, data: { detail: [{ msg: 'Access denied' }] } })).toBe(false);
        expect(isNotFoundError({ status: 400, data: { detail: [{ msg: 'Invalid name', code: 'error' }] } })).toBe(false);
        expect(isNotFoundError({ status: 'FETCH_ERROR', error: 'Failed to fetch' })).toBe(false);
    });
});
