import { useTranslation } from 'react-i18next';

import { useAppSelector, useNotifications } from 'hooks';
import { getServerError } from 'libs';
import { useSetInstancesDrainMutation } from 'services/instance';
import { useGetProjectQuery } from 'services/project';
import { GlobalUserRole } from 'types';

import { selectUserData } from 'App/slice';

/**
 * Draining is for the members of the fleet's project who can manage its SSH fleets.
 * Others can open the page of an instance that their project imports, and get an error for the project.
 */
export const useDrainInstance = (instance?: IInstance) => {
    const { t } = useTranslation();
    const [pushNotification] = useNotifications();
    const [setInstancesDrain, { isLoading }] = useSetInstancesDrainMutation();
    const userData = useAppSelector(selectUserData);

    const isSSHInstance = instance?.backend === 'remote' && instance.status !== 'terminated';
    const { currentData: project } = useGetProjectQuery({ name: instance?.project_name ?? '' }, { skip: !isSSHInstance });
    const canDrain =
        isSSHInstance &&
        (userData?.global_role === GlobalUserRole.ADMIN ||
            !!project?.members.find(({ user }) => user.username === userData?.username)?.permissions?.can_manage_ssh_fleets);

    const setDrain = (drain: boolean) => {
        if (!instance) return;

        setInstancesDrain({
            projectName: instance.project_name,
            fleetName: instance.fleet_name,
            instancesNums: [instance.instance_num],
            drain,
        })
            .unwrap()
            .catch((error) => {
                pushNotification({
                    type: 'error',
                    content: t('common.server_error', { error: getServerError(error) }),
                });
            });
    };

    return { canDrain, setDrain, isLoading } as const;
};
