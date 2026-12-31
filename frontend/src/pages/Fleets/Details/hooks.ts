import { useMemo } from 'react';
import { product } from 'product';

import { useAppSelector } from 'hooks';
import { useGetProjectExportsQuery } from 'services/export';
import { useGetProjectsImportsQuery } from 'services/import';
import { useGetProjectsQuery } from 'services/project';
import { GlobalUserRole } from 'types';

import { selectUserData } from 'App/slice';

import { getAdminProjectNames, isFleetImportedWithMarketplacePolicy } from './helpers';

/**
 * The Exports tab is for the members of the fleet's project, who can list its exports, where the server enables exports.
 * Others can open the page of a fleet that their project imports, and get an error for the list.
 */
export const useHasFleetExports = (projectName: IProject['project_name']): boolean => {
    const { currentData } = useGetProjectExportsQuery({ project_name: projectName }, { skip: !product.hasExports });

    return !!currentData;
};

/**
 * The Usage tab is for global admins, for the admins of the fleet's project and for the admins of a project
 * that imports the fleet with a `marketplace` policy, where the server has the metering API.
 */
export const useHasFleetMetering = (projectName: IProject['project_name'], fleetId: IFleet['id']): boolean => {
    const userData = useAppSelector(selectUserData);
    const userName = userData?.username ?? '';
    const isGlobalAdmin = userData?.global_role === GlobalUserRole.ADMIN;

    const { currentData: projects } = useGetProjectsQuery(
        { username: userName },
        { skip: !product.hasBilling || !userData || isGlobalAdmin },
    );

    const adminProjectNames = useMemo(() => getAdminProjectNames(projects?.data ?? [], userName), [projects, userName]);
    const isFleetProjectAdmin = adminProjectNames.includes(projectName);

    const { currentData: projectsImports } = useGetProjectsImportsQuery(
        { project_names: adminProjectNames },
        { skip: !adminProjectNames.length || isFleetProjectAdmin },
    );

    return (
        product.hasBilling &&
        (isGlobalAdmin || isFleetProjectAdmin || isFleetImportedWithMarketplacePolicy(fleetId, projectsImports ?? []))
    );
};
