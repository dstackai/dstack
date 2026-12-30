import { ProjectUserRole } from 'types';

import { getProjectRoleByUserName } from 'pages/Project/utils';

/**
 * The projects where the user is an admin. `projects` have the user's membership.
 */
export const getAdminProjectNames = (projects: IProject[], userName: IUser['username']): IProject['project_name'][] =>
    projects
        .filter((project) => getProjectRoleByUserName(project, userName) === ProjectUserRole.ADMIN)
        .map(({ project_name }) => project_name);

/**
 * Whether one of the projects imports the fleet with a `marketplace` policy, so the tokens that its models serve there are metered.
 */
export const isFleetImportedWithMarketplacePolicy = (fleetId: IFleet['id'], projectsImports: TProjectImports[]): boolean =>
    projectsImports.some(({ imports }) =>
        imports.some((item) => item.export.exported_fleets.some(({ id, policy }) => id === fleetId && policy?.marketplace)),
    );
