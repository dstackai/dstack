import { formatPrice, formatQuotas, getModelExports } from './helpers';

import { IModelExtended } from '../../List/types';

// exporter-proj runs the model
const model: IModelExtended = {
    name: 'Qwen/Qwen3.8-Flash-Next',
    project_name: 'exporter-proj',
    endpoint: { project_name: 'exporter-proj', base_url: null },
};

const getExportId = (projectName: string, exportName: string) => `${projectName}/${exportName}`;

const makeExport = (name: string, projectNames: string[], modelNames: string[], isGlobal = false): IExport => ({
    id: getExportId(model.project_name, name),
    name,
    is_global: isGlobal,
    imports: projectNames.map((project_name) => ({ project_name })),
    exported_fleets: [],
    exported_models: modelNames.map((modelName) => ({ name: modelName })),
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

describe('Model exports', () => {
    test('a model has every export of it, with the projects that import it', () => {
        const exports = [
            makeExport('importer2-models', ['importer2-proj'], [model.name]),
            makeExport('importer-models', ['importer-proj', 'another-proj'], [model.name, 'other-model']),
            makeExport('other-models', ['importer-proj'], ['other-model']),
            makeExport('new-models', [], [model.name]),
        ];

        expect(getModelExports(model, exports)).toEqual([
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

    test("an export has the model's policy in it, and all projects if it is global", () => {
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

        expect(getModelExports(model, exports, exportPolicies)).toEqual([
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

    test('prices show in full, and quotas as one line of the quotas that are set', () => {
        expect([1500, 10000, 125].map(formatPrice)).toEqual(['$0.15/M', '$1.00/M', '$0.0125/M']);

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
});
