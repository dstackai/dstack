import { useEffect, useRef } from 'react';

import { useGetProjectsQuery, useLazyGetProjectQuery } from 'services/project';

import { selectUserName } from 'App/slice';

import useAppSelector from './useAppSelector';
import { useLocalStorageState } from './useLocalStorageState';

type Args = {
    // The project of the page's filter
    projectName?: IProject['project_name'];
    // The page sets the project itself, so it is neither remembered nor restored
    isFixed?: boolean;
    selectProject: (projectName: IProject['project_name']) => void;
    // The user has several projects and none is remembered, so the user picks one
    askForProject: () => void;
};

/**
 * Keeps a project in a page's filter. The filter's project is remembered in the browser, one for all the pages
 * that use the hook. A visit without a project gets the remembered one if the user still has it, else the user's
 * only project, else `askForProject` is called.
 */
export const useRememberedProject = ({ projectName, isFixed, selectProject, askForProject }: Args) => {
    const [rememberedProject, setRememberedProject] = useLocalStorageState<string | null>('project-filter-project_name', null);
    const [getProject] = useLazyGetProjectQuery();
    const userName = useAppSelector(selectUserName);
    const { data: projectsData } = useGetProjectsQuery({ username: userName ?? '', limit: 2 }, { skip: !userName });
    const projectNameIsChecked = useRef(false);
    // The remembered project is checked with a request, which can end after the filter has changed
    const callbacks = useRef({ selectProject, askForProject });
    callbacks.current = { selectProject, askForProject };

    useEffect(() => {
        if (!isFixed && projectName && projectName !== rememberedProject) {
            setRememberedProject(projectName);
        }
    }, [projectName]);

    useEffect(() => {
        if (projectNameIsChecked.current || !projectsData) {
            return;
        }

        if (projectName) {
            projectNameIsChecked.current = true;
            return;
        }

        let cancelled = false;
        const restoreProject = async () => {
            let restoredProject = projectsData.data.length === 1 ? projectsData.data[0].project_name : undefined;
            if (rememberedProject) {
                try {
                    const project = await getProject({ name: rememberedProject }, false).unwrap();
                    restoredProject = project.project_name;
                } catch (error) {
                    if (
                        !cancelled &&
                        error &&
                        typeof error === 'object' &&
                        'status' in error &&
                        [403, 404].includes(Number(error.status))
                    ) {
                        setRememberedProject(null);
                    }
                }
            }
            if (cancelled) return;
            projectNameIsChecked.current = true;

            if (restoredProject) {
                callbacks.current.selectProject(restoredProject);
            } else if (projectsData.data.length) {
                callbacks.current.askForProject();
            }
        };
        void restoreProject();
        return () => {
            cancelled = true;
        };
    }, [projectsData, projectName, rememberedProject]);
};
