import { getModelStatus, getProjectModels } from './helpers';

import { IModelExtended } from './List/types';

const QWEN = 'Qwen/Qwen3.6-27B-FP8';

const getUrl = (projectName: string) => `https://gateway.example.com/${projectName}`;

// A model that `projectName` deploys
const makeModel = (projectName: string): IModelExtended => ({
    name: QWEN,
    project_name: projectName,
    endpoint: { project_name: projectName, base_url: getUrl(projectName) },
    run: {
        id: `${projectName}-run-id`,
        run_name: 'qwen-service',
        status: 'running',
        ready: true,
    },
});

const withRun = (model: IModelExtended, run: Partial<IModelExtended['run']>): IModelExtended => ({
    ...model,
    run: model.run && { ...model.run, ...run },
});

// The import list of importer-proj, which imports the model from exporter-proj
const makeImports = (endpoint: Partial<IImportExportedModel> = {}): IImport[] => [
    {
        export: {
            id: 'models-id',
            name: 'models',
            project_name: 'exporter-proj',
            exported_fleets: [],
            exported_models: [{ name: QWEN, base_url: getUrl('importer-proj'), ...endpoint }],
        },
    },
];

describe('Models helpers', () => {
    test('a model takes its run that is not finished, though a later run of it has finished', () => {
        const running = makeModel('exporter-proj');

        // The latest run first
        const [later, earlier] = ['later-run-id', 'earlier-run-id'].map((id) =>
            withRun(running, { id, status: 'terminated', ready: false }),
        );

        expect(getProjectModels([later, running], [], 'exporter-proj')).toEqual([running]);
        expect(getProjectModels([later, earlier], [], 'exporter-proj')).toEqual([later]);
    });

    test('a model is active once a replica that serves it is ready', () => {
        const own = makeModel('exporter-proj');
        const getImportedStatus = (endpoint?: Partial<IImportExportedModel>) =>
            getModelStatus(getProjectModels([], makeImports(endpoint), 'importer-proj')[0]);

        expect(getModelStatus(own)).toBe('active');
        expect(getModelStatus(withRun(own, { ready: false }))).toBe('provisioning');
        expect(getModelStatus(withRun(own, { status: 'terminated', ready: false }))).toBe('not_available');
        expect(getImportedStatus({ ready: true })).toBe('active');
        expect(getImportedStatus({ ready: false })).toBe('provisioning');
        expect(getImportedStatus({ base_url: null })).toBe('not_available');
        // An older server gives an imported model a URL alone
        expect(getImportedStatus()).toBe('active');
    });

    test('a project has one model for a name: its own while it is served, else the one it imports', () => {
        const own = makeModel('importer-proj');
        const getModelProjects = (models: IModelExtended[]) =>
            getProjectModels(models, makeImports(), 'importer-proj').map(({ project_name }) => project_name);

        expect(getModelProjects([own])).toEqual(['importer-proj']);
        expect(getModelProjects([withRun(own, { status: 'terminated', ready: false })])).toEqual(['exporter-proj']);
    });
});
