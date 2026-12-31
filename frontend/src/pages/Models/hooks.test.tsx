/** @jest-environment node */
import React from 'react';
import { Provider } from 'react-redux';
import { act, create, ReactTestRenderer } from 'react-test-renderer';
import { configureStore } from '@reduxjs/toolkit';
import { QueryStatus } from '@reduxjs/toolkit/query';

import { importApi } from 'services/import';
import { projectApi } from 'services/project';
import { runApi } from 'services/run';

import { useModel } from './Details/hooks';
import { useProjectImports } from './hooks';

let mockHasExports: boolean;

jest.mock('product', () => ({
    product: {
        get hasExports() {
            return mockHasExports;
        },
    },
}));

jest.mock('api', () => ({
    API: {
        PROJECTS: {
            DETAILS_INFO: (project: string) => `http://localhost/api/projects/${project}/get`,
            IMPORTS_LIST: (project: string) => `http://localhost/api/project/${project}/imports/list`,
        },
        RUNS: {
            LIST: () => 'http://localhost/api/runs/list',
        },
    },
}));

jest.mock('App/slice', () => ({ selectUserName: () => 'bob', selectUserData: () => null }));
jest.mock('hooks', () => ({ useAppSelector: (selector: () => unknown) => selector() }));

const QWEN = 'Qwen/Qwen3.6-27B-FP8';

// A run of exporter-proj that serves the model
const qwenRun = {
    id: 'run-id',
    project_name: 'exporter-proj',
    user: 'alice',
    submitted_at: '2026-12-03T09:02:00+00:00',
    status: 'running',
    run_spec: { run_name: 'qwen-service' },
    service: { model: { name: QWEN, type: 'chat', base_url: 'https://gateway.example.com/exporter-proj' } },
};

const createStore = () =>
    configureStore({
        reducer: {
            app: (state = { authData: { token: 'token' } }) => state,
            [projectApi.reducerPath]: projectApi.reducer,
            [importApi.reducerPath]: importApi.reducer,
            [runApi.reducerPath]: runApi.reducer,
        },
        middleware: (getDefaultMiddleware) =>
            getDefaultMiddleware().concat(projectApi.middleware, importApi.middleware, runApi.middleware),
    });

const jsonResponse = (data: unknown, status = 200) =>
    new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });

describe('Models hooks', () => {
    let store: ReturnType<typeof createStore>;
    let rendered: ReactTestRenderer | undefined;
    let fetchMock: jest.SpyInstance;
    // The path of each request and, when it has one, its body
    let requests: [string, unknown?][];
    // What the server answers
    let runs: unknown[];
    let latestRuns: unknown[];
    let imports: unknown[];
    let runsStatus: number;

    const renderHook = async <Result,>(useHook: () => Result) => {
        const result = {} as { current: Result };

        const Harness = () => {
            result.current = useHook();
            return null;
        };

        await act(async () => {
            rendered = create(
                <Provider store={store}>
                    <Harness />
                </Provider>,
            );
        });

        // One request follows another, like the latest runs after the active ones. So wait until none has run for a while
        for (let idleTurns = 0; idleTurns < 3; idleTurns = isFetching() ? 0 : idleTurns + 1) {
            await act(async () => {
                await new Promise<void>((resolve) => setImmediate(resolve));
            });
        }

        return result;
    };

    const isFetching = () =>
        [projectApi, importApi, runApi].some(({ reducerPath }) =>
            Object.values(store.getState()[reducerPath].queries).some((query) => query?.status === QueryStatus.pending),
        );

    // Leaves the page. The cache then drops the answers that nothing uses any more, in a timer that this one follows
    const unmount = async () => {
        act(() => rendered?.unmount());
        rendered = undefined;

        await act(async () => {
            await new Promise<void>((resolve) => setTimeout(resolve));
        });
    };

    beforeEach(() => {
        store = createStore();
        requests = [];
        runs = [];
        latestRuns = [];
        imports = [];
        runsStatus = 200;
        fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
            const request = input as Request;
            const { pathname } = new URL(request.url);
            const loggedRequest: [string, unknown?] = [pathname];

            requests.push(loggedRequest);

            const body = await request.text();

            if (body) {
                loggedRequest.push(JSON.parse(body));
            }

            if (pathname === '/api/runs/list') {
                const { only_active } = JSON.parse(body);
                const answer = only_active ? runs : [...runs, ...latestRuns];

                return jsonResponse(runsStatus === 200 ? answer : { detail: 'error' }, runsStatus);
            }

            return jsonResponse({ imports, warnings: [] });
        });
    });

    afterEach(async () => {
        await unmount();
        store.dispatch(projectApi.util.resetApiState());
        store.dispatch(importApi.util.resetApiState());
        store.dispatch(runApi.util.resetApiState());
        fetchMock.mockRestore();
    });

    test("requests the project's import list where the server has exports", async () => {
        mockHasExports = true;
        await renderHook(() => useProjectImports({ project_name: 'importer-proj' }));

        expect(requests).toEqual([['/api/project/importer-proj/imports/list']]);
    });

    test('requests nothing where the server has no exports', async () => {
        mockHasExports = false;
        await renderHook(() => useProjectImports({ project_name: 'importer-proj' }));

        expect(requests).toEqual([]);
    });

    test.each([
        ['is not found when the requests have answered without it', 200, true],
        ['is an error, and not "not found", when the runs request has failed', 500, false],
    ])('a model %s', async (name, status, isNotFound) => {
        mockHasExports = true;
        runsStatus = status;

        const result = await renderHook(() => useModel('exporter-proj', QWEN));

        expect(result.current.isLoading).toBe(false);
        expect(result.current.isNotFound).toBe(isNotFound);
        expect(!!result.current.error).toBe(!isNotFound);
    });

    const getRunsRequests = () => requests.filter(([path]) => path === '/api/runs/list').map(([, body]) => body);

    test('an imported model is found without requesting the latest runs', async () => {
        mockHasExports = true;
        imports = [
            {
                export: {
                    project_name: 'exporter-proj',
                    exported_models: [{ name: QWEN, base_url: 'https://gateway.example.com/importer-proj' }],
                },
            },
        ];

        const result = await renderHook(() => useModel('importer-proj', QWEN));

        expect(result.current.model?.name).toBe(QWEN);
        expect(getRunsRequests()).toEqual([expect.objectContaining({ only_active: true })]);
    });

    test('a stopped model is found in the latest runs', async () => {
        mockHasExports = true;
        latestRuns = [{ ...qwenRun, status: 'terminated' }];

        const result = await renderHook(() => useModel('exporter-proj', QWEN));

        expect(result.current.model?.run?.status).toBe('terminated');
        expect(getRunsRequests()).toHaveLength(2);
    });

    test('a model that has started since a visit to its page is not "not found" in any render of the next visit', async () => {
        mockHasExports = true;

        const firstVisit = await renderHook(() => useModel('exporter-proj', QWEN));

        expect(firstVisit.current.isNotFound).toBe(true);

        await unmount();
        runs = [qwenRun];

        const isNotFoundInRenders: boolean[] = [];

        const nextVisit = await renderHook(() => {
            const result = useModel('exporter-proj', QWEN);

            isNotFoundInRenders.push(result.isNotFound);

            return result;
        });

        expect(isNotFoundInRenders).not.toContain(true);
        expect(nextVisit.current.model?.name).toBe(QWEN);
    });
});
