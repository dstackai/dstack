import { getModelStatus, getProjectModels, mergeModels } from './helpers';

import { IModelExtended } from './List/types';

const QWEN = 'Qwen/Qwen3.6-27B-FP8';

const getUrl = (projectName: string) => `https://gateway.example.com/${projectName}`;

const makeModel = (projectName: string): IModelExtended => ({
    name: QWEN,
    project_name: projectName,
    endpoints: [{ project_name: projectName, base_url: getUrl(projectName) }],
    run: {
        id: `${projectName}-run-id`,
        run_name: 'qwen-service',
        status: 'running',
        ready: true,
    },
});

const makeProjectImports = (projectName: string, baseUrl: string | null = getUrl(projectName)): TProjectImports => ({
    project_name: projectName,
    imports: [
        {
            export: {
                id: 'models-id',
                name: 'models',
                project_name: 'exporter-proj',
                exported_models: [{ name: QWEN, base_url: baseUrl }],
            },
        },
    ],
});

describe('Models helpers', () => {
    test("a model that two of the user's projects import is one row", () => {
        const models = mergeModels([], [makeProjectImports('importer-proj'), makeProjectImports('importer2-proj')]);

        expect(models).toEqual([
            {
                name: QWEN,
                project_name: 'exporter-proj',
                endpoints: [
                    { project_name: 'importer-proj', base_url: getUrl('importer-proj') },
                    { project_name: 'importer2-proj', base_url: getUrl('importer2-proj') },
                ],
            },
        ]);
    });

    test('an imported model joins the row of its run, and a model of another project with the same name does not', () => {
        const models = mergeModels(
            [makeModel('exporter-proj'), makeModel('other-proj')],
            [makeProjectImports('importer-proj')],
        );

        expect(models.map(({ project_name, run }) => [project_name, run?.id])).toEqual([
            ['exporter-proj', 'exporter-proj-run-id'],
            ['other-proj', 'other-proj-run-id'],
        ]);
        expect(models[0].endpoints.map(({ project_name }) => project_name)).toEqual(['exporter-proj', 'importer-proj']);
        expect(models[1].endpoints.map(({ project_name }) => project_name)).toEqual(['other-proj']);
    });

    test('a model takes its run that is not finished, though a later run of it has finished', () => {
        const running = makeModel('exporter-proj');

        const makeFinishedModel = (runId: string): IModelExtended => ({
            ...running,
            run: running.run && { ...running.run, id: runId, status: 'terminated' },
        });

        // The latest run first
        const [later, earlier] = [makeFinishedModel('later-run-id'), makeFinishedModel('earlier-run-id')];

        expect(mergeModels([later, running], [])).toEqual([running]);
        expect(mergeModels([later, earlier], [])).toEqual([later]);
    });

    test('a model is active once it answers: its own run has passed its probes, or its import list says so', () => {
        const own = makeModel('exporter-proj');
        const withRun = (run: Partial<IModelExtended['run']>) => ({ ...own, run: own.run && { ...own.run, ...run } });
        const [imported] = mergeModels([], [makeProjectImports('importer-proj')]);
        const withEndpoint = (endpoint: object) => ({ ...imported, endpoints: [{ ...imported.endpoints[0], ...endpoint }] });

        expect(getModelStatus(own)).toBe('active');
        expect(getModelStatus(withRun({ ready: false }))).toBe('provisioning');
        expect(getModelStatus(withRun({ status: 'terminated', ready: false }))).toBe('not_available');
        // An older server gives an imported model a URL alone
        expect(getModelStatus(imported)).toBe('active');
        expect(getModelStatus(withEndpoint({ status: 'provisioning' }))).toBe('provisioning');
        expect(getModelStatus(withEndpoint({ base_url: null }))).toBe('not_available');
    });

    test('a project has one model for a name: its own while it is served, else the one it imports', () => {
        const own = makeModel('importer-proj');
        const stopped: IModelExtended = { ...own, run: own.run && { ...own.run, status: 'terminated', ready: false } };
        const imports = [makeProjectImports('importer-proj')];

        expect(getProjectModels([own], imports).map(({ project_name }) => project_name)).toEqual(['importer-proj']);
        expect(getProjectModels([stopped], imports).map(({ project_name }) => project_name)).toEqual(['exporter-proj']);
    });
});
