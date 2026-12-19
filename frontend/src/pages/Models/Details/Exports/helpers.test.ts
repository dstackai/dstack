import { GlobalUserRole } from 'types';

import { canListModelExports, formatPrice, formatQuotas, getModelExports } from './helpers';

import { IModelExtended } from '../../List/types';

// exporter-proj runs the model
const model: IModelExtended = { name: 'Qwen/Qwen3.8-Flash-Next', project_name: 'exporter-proj', endpoints: [] };

const getExportId = (projectName: string, exportName: string) => `${projectName}/${exportName}`;

const makeExport = (name: string, projectNames: string[], modelNames: string[], isGlobal = false): IExport => ({
    id: getExportId(model.project_name, name),
    name,
    is_global: isGlobal,
    imports: projectNames.map((project_name) => ({ project_name })),
    exported_models: modelNames.map((modelName) => ({ name: modelName })),
});

const makeImport = (exportProjectName: string, exportName: string, modelNames: string[]): IImport => ({
    export: {
        id: getExportId(exportProjectName, exportName),
        name: exportName,
        project_name: exportProjectName,
        exported_models: modelNames.map((name) => ({ name, base_url: null })),
    },
});

const makeImports = (projectName: string, exportProjectName: string, exportName: string, modelNames: string[]) => ({
    project_name: projectName,
    imports: [makeImport(exportProjectName, exportName, modelNames)],
});

const makePolicy = (inputPrice: number): IExportedModelPolicy => ({
    prices: { input: inputPrice, cached_input: 300, output: 4500 },
    quotas: { requests_per_minute: 600, tokens_per_minute: null, tokens_per_hour: null, tokens_per_day: null },
});

const makePolicyItem = (
    exportProjectName: string,
    exportName: string,
    modelName: string,
    policy: IExportedModelPolicy | null,
): IExportedModelPolicyListItem => ({ export_id: getExportId(exportProjectName, exportName), model_name: modelName, policy });

const makeUser = (globalRole: TUserRole) => ({ username: 'bob', global_role: globalRole }) as IUser;

const makeProject = (projectName: string, userNames: string[]) =>
    ({
        project_name: projectName,
        members: userNames.map((username) => ({ user: { username }, project_role: 'user' })),
    }) as IProject;

describe('Model exports', () => {
    test("a member of the model's project gets every export of the model, with the projects that import it", () => {
        const exports = [
            makeExport('importer2-models', ['importer2-proj'], [model.name]),
            makeExport('importer-models', ['importer-proj', 'another-proj'], [model.name, 'other-model']),
            makeExport('other-models', ['importer-proj'], ['other-model']),
            makeExport('new-models', [], [model.name]),
        ];

        expect(getModelExports(model, exports, [])).toEqual([
            {
                export_name: 'importer-models',
                projects: [
                    { export_name: 'importer-models', project_name: 'another-proj' },
                    { export_name: 'importer-models', project_name: 'importer-proj' },
                ],
            },
            {
                export_name: 'importer2-models',
                projects: [{ export_name: 'importer2-models', project_name: 'importer2-proj' }],
            },
            { export_name: 'new-models', projects: [] },
        ]);
    });

    test("other users get the exports that their own projects import the model through, from the model's project", () => {
        const projectsImports = [
            makeImports('importer-proj', 'exporter-proj', 'importer-models', [model.name]),
            // A model of the same name that another project exports
            makeImports('importer2-proj', 'other-proj', 'other-models', [model.name]),
            makeImports('importer3-proj', 'exporter-proj', 'other-models', ['other-model']),
            makeImports('another-proj', 'exporter-proj', 'importer-models', [model.name]),
        ];

        expect(getModelExports(model, undefined, projectsImports)).toEqual([
            {
                export_name: 'importer-models',
                projects: [
                    { export_name: 'importer-models', project_name: 'another-proj' },
                    { export_name: 'importer-models', project_name: 'importer-proj' },
                ],
            },
        ]);
    });

    test("a member of the model's project gets each export's policy, and all projects under a global export", () => {
        const exports = [
            makeExport('importer-models', ['importer-proj'], [model.name, 'other-model']),
            makeExport('public-models', ['importer-proj', 'importer2-proj'], [model.name], true),
            makeExport('new-models', [], [model.name]),
        ];
        const exportPolicies = [
            makePolicyItem('exporter-proj', 'importer-models', 'other-model', makePolicy(1000)),
            makePolicyItem('exporter-proj', 'importer-models', model.name, makePolicy(1500)),
            makePolicyItem('exporter-proj', 'public-models', model.name, makePolicy(2000)),
        ];

        expect(getModelExports(model, exports, [], { exportPolicies })).toEqual([
            {
                export_name: 'importer-models',
                policy: makePolicy(1500),
                projects: [{ export_name: 'importer-models', project_name: 'importer-proj' }],
            },
            { export_name: 'new-models', policy: null, projects: [] },
            {
                export_name: 'public-models',
                policy: makePolicy(2000),
                projects: [{ export_name: 'public-models', project_name: null }],
            },
        ]);
    });

    test('other users get each of their projects under the export that applies to it', () => {
        const projectsImports = [
            {
                project_name: 'importer-proj',
                imports: [
                    makeImport('exporter-proj', 'public-models', [model.name]),
                    makeImport('exporter-proj', 'importer-models', [model.name, 'other-model']),
                ],
            },
            makeImports('importer2-proj', 'exporter-proj', 'public-models', [model.name]),
        ];
        const importPolicies = [
            {
                project_name: 'importer-proj',
                policies: [
                    makePolicyItem('exporter-proj', 'importer-models', 'other-model', makePolicy(1000)),
                    makePolicyItem('exporter-proj', 'importer-models', model.name, makePolicy(1500)),
                ],
            },
            { project_name: 'importer2-proj', policies: [makePolicyItem('exporter-proj', 'public-models', model.name, null)] },
        ];

        expect(getModelExports(model, undefined, projectsImports, { importPolicies })).toEqual([
            {
                export_name: 'importer-models',
                policy: makePolicy(1500),
                projects: [{ export_name: 'importer-models', project_name: 'importer-proj' }],
            },
            {
                export_name: 'public-models',
                policy: null,
                projects: [{ export_name: 'public-models', project_name: 'importer2-proj' }],
            },
        ]);
    });

    test('prices show in full, and quotas as one line of the quotas that are set', () => {
        expect([1500, 10000, 125].map(formatPrice)).toEqual(['$0.15', '$1.00', '$0.0125']);

        expect(
            formatQuotas({
                requests_per_minute: 600,
                tokens_per_minute: 1000000,
                tokens_per_hour: null,
                tokens_per_day: 50000000,
            }),
        ).toBe('600 req/min · 1M tok/min · 50M tok/day');
        expect(
            formatQuotas({
                requests_per_minute: null,
                tokens_per_minute: 2500,
                tokens_per_hour: 1250000,
                tokens_per_day: null,
            }),
        ).toBe('2.5K tok/min · 1.25M tok/hour');
    });

    test("the exports of the model's project are for its members and for global admins", () => {
        const projects = [makeProject('exporter-proj', ['alice']), makeProject('importer-proj', ['bob'])];

        expect(canListModelExports(model, projects, makeUser(GlobalUserRole.USER))).toBe(false);
        expect(canListModelExports(model, projects, makeUser(GlobalUserRole.ADMIN))).toBe(true);
        expect(canListModelExports(model, [makeProject('exporter-proj', ['bob'])], makeUser(GlobalUserRole.USER))).toBe(true);
        expect(canListModelExports(model, projects, null)).toBe(false);
    });
});
