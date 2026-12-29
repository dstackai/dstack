import { getExportProjects, TExportWithProjects } from 'pages/Models/Details/Exports/helpers';

export type TFleetExport = TExportWithProjects & {
    // The fleet's policy in the export. Empty if the fleet is exported without one
    policy?: IExportedFleetPolicy | null;
};

/**
 * The exports of a fleet, each with the projects that import the fleet through it.
 */
export const getFleetExports = (fleetId: IFleet['id'], exports: IExport[]): TFleetExport[] =>
    exports
        .flatMap((item) => {
            const fleet = item.exported_fleets.find(({ id }) => id === fleetId);

            return fleet ? [{ export_name: item.name, policy: fleet.policy, projects: getExportProjects(item) }] : [];
        })
        .sort((a, b) => a.export_name.localeCompare(b.export_name));
