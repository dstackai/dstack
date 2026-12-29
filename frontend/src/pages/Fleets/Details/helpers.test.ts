import { getFleetExports } from './Exports/helpers';
import { isFleetImportedWithMarketplacePolicy } from './helpers';

const makeImports = (projectName: string, fleetId: string, policy: IExportedFleetPolicy | null): TProjectImports => ({
    project_name: projectName,
    imports: [
        {
            export: {
                id: 'export-id',
                name: 'my-export',
                project_name: 'exporter-proj',
                exported_fleets: [{ id: fleetId, name: 'my-fleet', policy }],
                exported_models: [],
            },
        },
    ],
});

describe('Fleet exports and metering', () => {
    test('a fleet has every export of it, with its policy and the projects that import it', () => {
        const makeExport = (name: string, projectNames: string[], exportedFleets: IExportedFleet[]): IExport => ({
            id: name,
            name,
            is_global: false,
            imports: projectNames.map((project_name) => ({ project_name })),
            exported_fleets: exportedFleets,
            exported_models: [],
        });

        expect(
            getFleetExports('fleet-id', [
                makeExport('normal', ['importer2-proj'], [{ id: 'fleet-id', name: 'my-fleet', policy: null }]),
                makeExport(
                    'my-export',
                    ['importer-proj'],
                    [{ id: 'fleet-id', name: 'my-fleet', policy: { marketplace: true } }],
                ),
                makeExport('other', ['importer-proj'], [{ id: 'other-fleet-id', name: 'other-fleet', policy: null }]),
            ]),
        ).toEqual([
            {
                export_name: 'my-export',
                policy: { marketplace: true },
                projects: [{ export_name: 'my-export', project_name: 'importer-proj' }],
            },
            {
                export_name: 'normal',
                policy: null,
                projects: [{ export_name: 'normal', project_name: 'importer2-proj' }],
            },
        ]);
    });

    test('an import counts only with the fleet and a marketplace policy', () => {
        expect(
            isFleetImportedWithMarketplacePolicy('fleet-id', [makeImports('importer-proj', 'fleet-id', { marketplace: true })]),
        ).toBe(true);
        expect(isFleetImportedWithMarketplacePolicy('fleet-id', [makeImports('importer-proj', 'fleet-id', null)])).toBe(false);
        expect(
            isFleetImportedWithMarketplacePolicy('fleet-id', [makeImports('importer-proj', 'other', { marketplace: true })]),
        ).toBe(false);
    });
});
