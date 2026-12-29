import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch } from 'react-redux';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { debounce } from 'lodash';
import { product } from 'product';
import { ExpandableSection, Tabs } from '@cloudscape-design/components';
import { FetchBaseQueryError } from '@reduxjs/toolkit/query';

import {
    Alert,
    Box,
    Button,
    ButtonWithConfirmation,
    Code,
    ConfirmationDialog,
    Container,
    FormField,
    Header,
    Hotspot,
    InfoLink,
    InputCSD,
    Loader,
    Popover,
    SelectCSD,
    SpaceBetween,
    StatusIndicator,
    TokenVisibilityButton,
} from 'components';
import { HotspotIds } from 'layouts/AppLayout/TutorialPanel/constants';

import { useBreadcrumbs, useHelpPanel, useNotFoundPage, useNotifications, usePermissionGuard } from 'hooks';
import { useCheckingForFleetsInProjects } from 'hooks/useCheckingForFleetsInProjectsOfMember';
import { copyToClipboard } from 'libs';
import { ROUTES } from 'routes';
import { presetApi } from 'services/preset';
import {
    useGetProjectQuery,
    useUpdateProjectMembersMutation,
    useUpdateProjectMutation,
    useUpdateProjectPublicPresetsMutation,
} from 'services/project';
import { useGetRunsQuery } from 'services/run';
import { templateApi } from 'services/templates';
import { useGetUserDataQuery } from 'services/user';
import { GlobalUserRole } from 'types';

import { useCheckAvailableProjectPermission } from 'pages/Project/hooks/useCheckAvailableProjectPermission';
import { useConfigProjectCliCommand } from 'pages/Project/hooks/useConfigProjectCliComand';
import { useDeleteProject } from 'pages/Project/hooks/useDeleteProject';
import { ProjectMembers } from 'pages/Project/Members';
import { getProjectRoleByUserName } from 'pages/Project/utils';

import { useBackendsTable } from '../../Backends/hooks';
import { BackendsTable } from '../../Backends/Table';
import { NoFleetProjectAlert } from '../../components/NoFleetProjectAlert';
import { PRESETS_INFO, VISIBILITY_INFO } from '../../constants';
import { GatewaysTable } from '../../Gateways';
import { useGatewaysTable } from '../../Gateways/hooks';
import { ProjectSecrets } from '../../Secrets';
import { MARKETPLACE_FLEET_IMPORTS_INFO, TEMPLATES_REPO_INFO } from './constants';

import styles from './styles.module.scss';

type ApiErrorResponse = { detail?: string | { msg?: string } | Array<{ msg?: string }> };

const isFetchBaseQueryError = (error: unknown): error is FetchBaseQueryError =>
    typeof error === 'object' && error !== null && 'status' in error;

export const ProjectSettings: React.FC = () => {
    const { t } = useTranslation();
    const params = useParams();
    const navigate = useNavigate();
    const location = useLocation();
    const paramProjectName = params.projectName ?? '';
    const [isExpandedCliSection, setIsExpandedCliSection] = React.useState(false);
    const [configCliCommand, copyCliCommand, isTokenVisible, setIsTokenVisible] = useConfigProjectCliCommand({
        projectName: paramProjectName,
    });

    const { isAvailableDeletingPermission, isProjectManager, isProjectAdmin, isAvailableProjectManaging } =
        useCheckAvailableProjectPermission();

    const [pushNotification] = useNotifications();
    const [openHelpPanel] = useHelpPanel();
    const dispatch = useDispatch();
    const [updateProjectMembers] = useUpdateProjectMembersMutation();
    const [updateProject, { isLoading: isUpdatingProject }] = useUpdateProjectMutation();
    const [updateProjectPublicPresets, { isLoading: isUpdatingPublicPresets }] = useUpdateProjectPublicPresetsMutation();
    const { deleteProject, isDeleting } = useDeleteProject();
    const { data: currentUser } = useGetUserDataQuery({});

    const projectNames = useMemo(() => [paramProjectName], [paramProjectName]);

    const projectHavingFleetMap = useCheckingForFleetsInProjects({ projectNames });

    const { data, isLoading, error } = useGetProjectQuery({ name: paramProjectName });

    const { data: runsData } = useGetRunsQuery({
        project_name: paramProjectName,
        limit: 1,
        job_submissions_limit: 1,
    });

    useEffect(() => {
        setIsExpandedCliSection(!runsData || runsData.length === 0);
    }, [runsData]);

    useNotFoundPage(error);

    const currentUserRole = data ? getProjectRoleByUserName(data, currentUser?.username ?? '') : null;
    const isProjectMember = currentUserRole !== null;

    const currentOwner = {
        label: data?.owner.username,
        value: data?.owner.username,
    };
    const ownerOptions = (data?.members ?? [])
        .filter((member) => member.project_role === 'admin')
        .map((member) => ({ label: member.user.username, value: member.user.username }));
    const [isGlobalAdmin] = usePermissionGuard({ allowedGlobalRoles: [GlobalUserRole.ADMIN] });
    const [newOwner, setNewOwner] = useState<string | null>(null);
    const [changeOwnerError, setChangeOwnerError] = useState<string | null>(null);

    const visibilityOptions = [
        { label: t('projects.edit.visibility.private'), value: 'private' },
        { label: t('projects.edit.visibility.public'), value: 'public' },
    ];
    const isUpdatingVisibility = isUpdatingProject || isUpdatingPublicPresets;
    const [visibilityEnabled, setVisibilityEnabled] = useState(false);
    const [isChangeVisibilityVisible, setIsChangeVisibilityVisible] = useState(false);
    const marketplaceFleetImportsOptions = [
        { label: t('projects.edit.marketplace_fleet_imports.not_allowed'), value: 'not_allowed' },
        { label: t('projects.edit.marketplace_fleet_imports.allowed'), value: 'allowed' },
    ];
    const [marketplaceFleetImportsAllowed, setMarketplaceFleetImportsAllowed] = useState(false);
    const [isChangeMarketplaceFleetImportsVisible, setIsChangeMarketplaceFleetImportsVisible] = useState(false);
    const [templatesRepoValue, setTemplatesRepoValue] = useState<string>('');
    const [templatesRepoError, setTemplatesRepoError] = useState<string | null>(null);
    const [isChangeTemplatesRepoVisible, setIsChangeTemplatesRepoVisible] = useState(false);
    const [isResetTemplatesRepoVisible, setIsResetTemplatesRepoVisible] = useState(false);
    const changeTemplatesRepoInputWrapperRef = React.useRef<HTMLDivElement | null>(null);
    const dangerZoneRef = React.useRef<HTMLDivElement | null>(null);
    const backendsRef = React.useRef<HTMLDivElement | null>(null);
    const gatewaysRef = React.useRef<HTMLDivElement | null>(null);
    const secretsRef = React.useRef<HTMLDivElement | null>(null);

    useEffect(() => {
        setTemplatesRepoValue(data?.templates_repo ?? '');
    }, [data?.templates_repo]);

    useEffect(() => {
        if (!isChangeTemplatesRepoVisible) {
            return;
        }
        const timer = setTimeout(() => {
            changeTemplatesRepoInputWrapperRef.current?.querySelector('input')?.focus();
        }, 10);
        return () => clearTimeout(timer);
    }, [isChangeTemplatesRepoVisible]);

    const {
        data: backendsData,
        isDeleting: isDeletingBackend,
        addBackend,
        deleteBackend,
        editBackend,
    } = useBackendsTable(paramProjectName, data?.backends ?? []);

    const { data: gatewaysData, isLoading: isLoadingGateways } = useGatewaysTable(paramProjectName);

    const isLoadingPage = isLoading || !data || isLoadingGateways;

    useEffect(() => {
        const sectionRefs: Record<string, React.RefObject<HTMLDivElement | null>> = {
            '#backends': backendsRef,
            '#gateways': gatewaysRef,
            '#secrets': secretsRef,
            '#danger-zone': dangerZoneRef,
        };
        const sectionRef = sectionRefs[location.hash];
        if (!sectionRef || isLoadingPage) {
            return;
        }
        const timer = setTimeout(() => {
            // Not smooth: sections that finish rendering meanwhile cancel a smooth scroll.
            sectionRef.current?.scrollIntoView({ block: 'start' });
        }, 0);
        return () => clearTimeout(timer);
    }, [location.hash, isLoadingPage]);

    useBreadcrumbs([
        {
            text: t('navigation.project_other'),
            href: ROUTES.PROJECT.LIST,
        },
        {
            text: paramProjectName,
            href: ROUTES.PROJECT.DETAILS.FORMAT(paramProjectName),
        },
    ]);

    const changeMembersHandler = (members: IProjectMember[]) => {
        updateProjectMembers({
            project_name: paramProjectName,
            members: members.map((m) => ({ project_role: m.project_role, username: m.user.username })),
        })
            .unwrap()
            .then(() => {
                pushNotification({
                    type: 'success',
                    content: t('projects.edit.update_members_success'),
                });
            })
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            .catch((error: any) => {
                pushNotification({
                    type: 'error',
                    content: t('common.server_error', { error: error?.data?.detail?.msg }),
                });
            });
    };

    const debouncedMembersHandler = useCallback(debounce(changeMembersHandler, 1000), []);

    const getApiErrorMessage = (error: unknown): string => {
        const detail = isFetchBaseQueryError(error) ? (error.data as ApiErrorResponse | undefined)?.detail : undefined;
        if (Array.isArray(detail)) {
            return detail[0]?.msg ?? t('common.server_error', { error: 'Unknown error' });
        }
        if (typeof detail === 'string') {
            return detail;
        }
        if (detail?.msg) {
            return detail.msg;
        }
        return t('common.server_error', { error: 'Unknown error' });
    };

    const openChangeVisibilityDialog = () => {
        setVisibilityEnabled(product.hasPresets ? (data?.public_presets ?? false) : !!data?.isPublic);
        setIsChangeVisibilityVisible(true);
    };

    const confirmChangeVisibility = async () => {
        if (!data || !isProjectAdmin(data) || isUpdatingVisibility) return;

        try {
            if (product.hasPresets) {
                await updateProjectPublicPresets({
                    project_name: paramProjectName,
                    public_presets: visibilityEnabled,
                }).unwrap();
                dispatch(presetApi.util.invalidateTags(['Presets']));
            } else {
                await updateProject({ project_name: paramProjectName, is_public: visibilityEnabled }).unwrap();
            }
            setIsChangeVisibilityVisible(false);
            pushNotification({
                type: 'success',
                content: t(
                    product.hasPresets ? 'projects.edit.update_presets_success' : 'projects.edit.update_visibility_success',
                ),
            });
        } catch (error: unknown) {
            pushNotification({ type: 'error', content: getApiErrorMessage(error) });
        }
    };

    const openChangeMarketplaceFleetImportsDialog = () => {
        setMarketplaceFleetImportsAllowed(!!data?.allow_marketplace_fleet_imports);
        setIsChangeMarketplaceFleetImportsVisible(true);
    };

    const confirmChangeMarketplaceFleetImports = async () => {
        if (isUpdatingProject) return;

        try {
            await updateProject({
                project_name: paramProjectName,
                allow_marketplace_fleet_imports: marketplaceFleetImportsAllowed,
            }).unwrap();
            setIsChangeMarketplaceFleetImportsVisible(false);
            pushNotification({ type: 'success', content: t('projects.edit.marketplace_fleet_imports.update_success') });
        } catch (error: unknown) {
            pushNotification({ type: 'error', content: getApiErrorMessage(error) });
        }
    };

    const closeChangeOwnerDialog = () => {
        setNewOwner(null);
        setChangeOwnerError(null);
    };

    const confirmChangeOwner = async () => {
        if (!newOwner || isUpdatingProject) return;

        try {
            await updateProject({ project_name: paramProjectName, owner: newOwner }).unwrap();
            closeChangeOwnerDialog();
            pushNotification({ type: 'success', content: t('projects.edit.update_owner_success') });
        } catch (error: unknown) {
            setChangeOwnerError(getApiErrorMessage(error));
        }
    };

    const updateTemplatesRepoHandler = async (): Promise<boolean> => {
        const templates_repo = templatesRepoValue.trim() === '' ? null : templatesRepoValue.trim();
        try {
            await updateProject({
                project_name: paramProjectName,
                templates_repo,
            }).unwrap();
            dispatch(templateApi.util.invalidateTags(['Templates']));
            pushNotification({
                type: 'success',
                content: t('projects.edit.update_templates_repo_success'),
            });
            return true;
        } catch (error: unknown) {
            const errorMessage = getApiErrorMessage(error);
            setTemplatesRepoError(errorMessage);
            return false;
        }
    };

    const openChangeTemplatesRepoDialog = () => {
        setTemplatesRepoValue(data?.templates_repo ?? '');
        setTemplatesRepoError(null);
        setIsChangeTemplatesRepoVisible(true);
    };

    const closeChangeTemplatesRepoDialog = () => {
        setTemplatesRepoError(null);
        setIsChangeTemplatesRepoVisible(false);
    };

    const openResetTemplatesRepoDialog = () => {
        setIsResetTemplatesRepoVisible(true);
    };

    const closeResetTemplatesRepoDialog = () => {
        setIsResetTemplatesRepoVisible(false);
    };

    const confirmChangeTemplatesRepo = async () => {
        if (templatesRepoValue.trim() === '') {
            setTemplatesRepoError(t('projects.edit.templates_repo_required'));
            return;
        }
        const isUpdated = await updateTemplatesRepoHandler();
        if (isUpdated) {
            closeChangeTemplatesRepoDialog();
        }
    };

    const confirmResetTemplatesRepo = () => {
        setTemplatesRepoValue('');
        updateProject({
            project_name: paramProjectName,
            reset_templates_repo: true,
        })
            .unwrap()
            .then(() => {
                dispatch(templateApi.util.invalidateTags(['Templates']));
                pushNotification({
                    type: 'success',
                    content: t('projects.edit.update_templates_repo_success'),
                });
            })
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            .catch((error: any) => {
                pushNotification({
                    type: 'error',
                    content: t('common.server_error', { error: error?.data?.detail?.msg }),
                });
            });
        closeResetTemplatesRepoDialog();
    };

    const isDisabledButtons = useMemo<boolean>(() => {
        return isDeleting || !data || !isAvailableDeletingPermission(data);
    }, [data, isDeleting, isAvailableDeletingPermission]);

    const deleteProjectHandler = () => {
        if (!data) return;

        deleteProject(data)
            .then(() => navigate(ROUTES.PROJECT.LIST))
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            .catch((error: any) => {
                console.error('Delete project failed:', error);
            });
    };

    const projectDontHasFleet = !projectHavingFleetMap?.[paramProjectName];

    if (isLoadingPage)
        return (
            <Container>
                <Loader />
            </Container>
        );

    return (
        <>
            {data && backendsData && gatewaysData && (
                <SpaceBetween size="l">
                    <NoFleetProjectAlert projectName={paramProjectName} show={projectDontHasFleet} dismissible />

                    {isProjectMember && (
                        <ExpandableSection
                            variant="container"
                            headerText="CLI"
                            expanded={isExpandedCliSection}
                            onChange={({ detail }) => setIsExpandedCliSection(detail.expanded)}
                            // headerInfo={<InfoLink onFollow={() => openHelpPanel(CLI_INFO)} />}
                        >
                            <SpaceBetween size="s">
                                <Box>To use dstack with this project, run the following command.</Box>

                                <div className={styles.codeWrapper}>
                                    <Hotspot hotspotId={HotspotIds.CONFIGURE_CLI_COMMAND}>
                                        <Code className={styles.code}>{configCliCommand}</Code>

                                        <div className={styles.copy}>
                                            <SpaceBetween direction="horizontal" size="xs">
                                                <TokenVisibilityButton visible={isTokenVisible} onChange={setIsTokenVisible} />

                                                <Popover
                                                    dismissButton={false}
                                                    position="top"
                                                    size="small"
                                                    triggerType="custom"
                                                    content={
                                                        <StatusIndicator type="success">{t('common.copied')}</StatusIndicator>
                                                    }
                                                >
                                                    <Button
                                                        formAction="none"
                                                        iconName="copy"
                                                        variant="normal"
                                                        onClick={copyCliCommand}
                                                    />
                                                </Popover>
                                            </SpaceBetween>
                                        </div>
                                    </Hotspot>
                                </div>

                                <ExpandableSection headerText="No CLI installed?">
                                    <SpaceBetween size="s">
                                        <Box />
                                        <Box>To use dstack, install the CLI on your local machine.</Box>

                                        <Tabs
                                            variant="container"
                                            tabs={[
                                                {
                                                    label: 'uv',
                                                    id: 'uv',
                                                    content: (
                                                        <>
                                                            <div className={styles.codeWrapper}>
                                                                <Code className={styles.code}>uv tool install dstack -U</Code>

                                                                <div className={styles.copy}>
                                                                    <Popover
                                                                        dismissButton={false}
                                                                        position="top"
                                                                        size="small"
                                                                        triggerType="custom"
                                                                        content={
                                                                            <StatusIndicator type="success">
                                                                                {t('common.copied')}
                                                                            </StatusIndicator>
                                                                        }
                                                                    >
                                                                        <Button
                                                                            formAction="none"
                                                                            iconName="copy"
                                                                            variant="normal"
                                                                            onClick={() =>
                                                                                copyToClipboard('uv tool install dstack -U')
                                                                            }
                                                                        />
                                                                    </Popover>
                                                                </div>
                                                            </div>
                                                        </>
                                                    ),
                                                },
                                                {
                                                    label: 'pip',
                                                    id: 'pip',
                                                    content: (
                                                        <>
                                                            <div className={styles.codeWrapper}>
                                                                <Code className={styles.code}>pip install dstack -U</Code>

                                                                <div className={styles.copy}>
                                                                    <Popover
                                                                        dismissButton={false}
                                                                        position="top"
                                                                        size="small"
                                                                        triggerType="custom"
                                                                        content={
                                                                            <StatusIndicator type="success">
                                                                                {t('common.copied')}
                                                                            </StatusIndicator>
                                                                        }
                                                                    >
                                                                        <Button
                                                                            formAction="none"
                                                                            iconName="copy"
                                                                            variant="normal"
                                                                            onClick={() =>
                                                                                copyToClipboard('pip install dstack -U')
                                                                            }
                                                                        />
                                                                    </Popover>
                                                                </div>
                                                            </div>
                                                        </>
                                                    ),
                                                },
                                            ]}
                                        />
                                    </SpaceBetween>
                                </ExpandableSection>
                            </SpaceBetween>
                        </ExpandableSection>
                    )}

                    <div id="backends" ref={backendsRef}>
                        <BackendsTable
                            backends={backendsData}
                            {...(isProjectManager(data)
                                ? {
                                      onClickAddBackend: addBackend,
                                      editBackend: editBackend,
                                      deleteBackends: deleteBackend,
                                      isDisabledDelete: isDeletingBackend,
                                  }
                                : {})}
                        />
                    </div>

                    <div id="gateways" ref={gatewaysRef}>
                        <GatewaysTable gateways={gatewaysData} projectName={paramProjectName} />
                    </div>

                    <ProjectMembers
                        onChange={debouncedMembersHandler}
                        members={data.members}
                        readonly={!isProjectManager(data)}
                        isAdmin={isProjectAdmin(data)}
                        project={data}
                    />

                    <div id="secrets" ref={secretsRef}>
                        <ProjectSecrets project={data} />
                    </div>

                    <div id="danger-zone" ref={dangerZoneRef}>
                        <Container header={<Header variant="h2">{t('common.danger_zone')}</Header>}>
                            <SpaceBetween size="l">
                                <div className={styles.dangerSectionGrid}>
                                    {isAvailableProjectManaging && (
                                        <>
                                            <Box variant="h5" color="text-body-secondary">
                                                {t('projects.edit.delete_this_project')}
                                            </Box>

                                            <div>
                                                <ButtonWithConfirmation
                                                    variant="danger-normal"
                                                    disabled={isDisabledButtons}
                                                    formAction="none"
                                                    onClick={deleteProjectHandler}
                                                    confirmTitle={t('projects.edit.delete_project_confirm_title')}
                                                    confirmContent={t('projects.edit.delete_project_confirm_message')}
                                                >
                                                    {t('common.delete')}
                                                </ButtonWithConfirmation>
                                            </div>
                                        </>
                                    )}

                                    {(product.hasPresets || isAvailableProjectManaging) && (
                                        <>
                                            <div className={styles.dangerSectionTitle}>
                                                <Box variant="h5" color="text-body-secondary">
                                                    {t(
                                                        product.hasPresets
                                                            ? 'projects.edit.presets_settings'
                                                            : 'projects.edit.project_visibility_settings',
                                                    )}
                                                </Box>
                                                <InfoLink
                                                    onFollow={() =>
                                                        openHelpPanel(product.hasPresets ? PRESETS_INFO : VISIBILITY_INFO)
                                                    }
                                                />
                                            </div>

                                            <div>
                                                <Button
                                                    variant="danger-normal"
                                                    disabled={!isProjectAdmin(data) || isUpdatingVisibility}
                                                    formAction="none"
                                                    onClick={openChangeVisibilityDialog}
                                                >
                                                    {t('projects.edit.change_visibility')}
                                                </Button>
                                            </div>
                                        </>
                                    )}

                                    {product.hasBilling && (
                                        <>
                                            <div className={styles.dangerSectionTitle}>
                                                <Box variant="h5" color="text-body-secondary">
                                                    {t('projects.edit.marketplace_fleet_imports.title')}
                                                </Box>
                                                <InfoLink onFollow={() => openHelpPanel(MARKETPLACE_FLEET_IMPORTS_INFO)} />
                                            </div>

                                            <div>
                                                <Button
                                                    variant="danger-normal"
                                                    disabled={!isProjectAdmin(data) || isUpdatingProject}
                                                    formAction="none"
                                                    onClick={openChangeMarketplaceFleetImportsDialog}
                                                >
                                                    {t('projects.edit.change_visibility')}
                                                </Button>
                                            </div>
                                        </>
                                    )}

                                    <Box variant="h5" color="text-body-secondary">
                                        {t('projects.edit.transfer_ownership')}
                                    </Box>

                                    <div>
                                        <div className={styles.dangerSectionField}>
                                            <SelectCSD
                                                disabled={!isGlobalAdmin || isUpdatingProject}
                                                options={ownerOptions}
                                                selectedOption={currentOwner}
                                                onChange={({ detail }) => {
                                                    const username = detail.selectedOption.value;
                                                    if (username && username !== data.owner.username) {
                                                        setChangeOwnerError(null);
                                                        setNewOwner(username);
                                                    }
                                                }}
                                                expandToViewport={true}
                                                filteringType="auto"
                                            />
                                        </div>
                                    </div>

                                    {product.hasTemplates && isAvailableProjectManaging && (
                                        <>
                                            <div className={styles.dangerSectionTitle}>
                                                <Box variant="h5" color="text-body-secondary">
                                                    {t('projects.edit.override_project_templates')}
                                                </Box>
                                                <InfoLink onFollow={() => openHelpPanel(TEMPLATES_REPO_INFO)} />
                                            </div>

                                            <div className={styles.templatesRepoRow}>
                                                {data.templates_repo && (
                                                    <InputCSD
                                                        value={data.templates_repo}
                                                        disabled
                                                        className={styles.templatesRepoInput}
                                                    />
                                                )}
                                                <SpaceBetween
                                                    direction="horizontal"
                                                    size="xs"
                                                    className={styles.templatesRepoActions}
                                                >
                                                    <Button
                                                        onClick={openChangeTemplatesRepoDialog}
                                                        disabled={!isProjectAdmin(data)}
                                                    >
                                                        {data.templates_repo
                                                            ? t('projects.edit.change_visibility')
                                                            : t('projects.edit.configure_templates_repo')}
                                                    </Button>
                                                    <Button
                                                        variant="danger-normal"
                                                        onClick={openResetTemplatesRepoDialog}
                                                        disabled={!isProjectAdmin(data) || !data.templates_repo}
                                                    >
                                                        {t('projects.edit.reset_templates_repo')}
                                                    </Button>
                                                </SpaceBetween>
                                            </div>
                                        </>
                                    )}
                                </div>
                            </SpaceBetween>
                        </Container>
                    </div>
                </SpaceBetween>
            )}

            <ConfirmationDialog
                danger
                visible={isChangeVisibilityVisible}
                onDiscard={() => setIsChangeVisibilityVisible(false)}
                onConfirm={confirmChangeVisibility}
                title={t(product.hasPresets ? 'projects.edit.presets_settings' : 'projects.edit.project_visibility_settings')}
                confirmButtonLabel={t('projects.edit.change_visibility')}
                content={
                    <FormField
                        description={
                            product.hasPresets
                                ? t(`projects.edit.presets_${visibilityEnabled ? 'public' : 'private'}_description`)
                                : t(`projects.edit.visibility.${visibilityEnabled ? 'public' : 'private'}_description`)
                        }
                    >
                        <div className={styles.dangerSectionField}>
                            <SelectCSD
                                options={visibilityOptions}
                                selectedOption={visibilityOptions[visibilityEnabled ? 1 : 0]}
                                onChange={({ detail }) => setVisibilityEnabled(detail.selectedOption.value === 'public')}
                                disabled={isUpdatingVisibility}
                                expandToViewport
                                filteringType="auto"
                            />
                        </div>
                    </FormField>
                }
            />

            <ConfirmationDialog
                danger
                visible={isChangeMarketplaceFleetImportsVisible}
                onDiscard={() => setIsChangeMarketplaceFleetImportsVisible(false)}
                onConfirm={confirmChangeMarketplaceFleetImports}
                title={t('projects.edit.marketplace_fleet_imports.title')}
                confirmButtonLabel={t('projects.edit.change_visibility')}
                content={
                    <FormField
                        description={t(
                            `projects.edit.marketplace_fleet_imports.${
                                marketplaceFleetImportsAllowed ? 'allowed' : 'not_allowed'
                            }_description`,
                        )}
                    >
                        <div className={styles.dangerSectionField}>
                            <SelectCSD
                                options={marketplaceFleetImportsOptions}
                                selectedOption={marketplaceFleetImportsOptions[marketplaceFleetImportsAllowed ? 1 : 0]}
                                onChange={({ detail }) =>
                                    setMarketplaceFleetImportsAllowed(detail.selectedOption.value === 'allowed')
                                }
                                disabled={isUpdatingProject}
                                expandToViewport
                                filteringType="auto"
                            />
                        </div>
                    </FormField>
                }
            />

            <ConfirmationDialog
                danger
                visible={newOwner !== null}
                onDiscard={closeChangeOwnerDialog}
                onConfirm={confirmChangeOwner}
                title={t('projects.edit.update_owner_confirm_title')}
                confirmButtonLabel={t('projects.edit.change_visibility')}
                content={
                    <SpaceBetween size="s">
                        <Box variant="p">{t('projects.edit.update_owner_confirm_message', { username: newOwner })}</Box>
                        {changeOwnerError && <Alert type="error">{changeOwnerError}</Alert>}
                    </SpaceBetween>
                }
            />

            <ConfirmationDialog
                visible={isChangeTemplatesRepoVisible}
                onDiscard={closeChangeTemplatesRepoDialog}
                onConfirm={confirmChangeTemplatesRepo}
                title={t('projects.edit.change_templates_repo_title')}
                confirmButtonLabel={t('projects.edit.save_templates_repo')}
                content={
                    <SpaceBetween size="s">
                        <Box variant="p" color="text-body-secondary">
                            {t('projects.edit.change_templates_repo_message')}
                        </Box>
                        <div ref={changeTemplatesRepoInputWrapperRef}>
                            <FormField errorText={templatesRepoError ?? undefined}>
                                <InputCSD
                                    value={templatesRepoValue}
                                    onChange={({ detail }) => {
                                        setTemplatesRepoValue(detail.value);
                                        if (templatesRepoError) {
                                            setTemplatesRepoError(null);
                                        }
                                    }}
                                    onKeyDown={({ detail }) => {
                                        if (detail.key === 'Enter') {
                                            void confirmChangeTemplatesRepo();
                                        }
                                    }}
                                    placeholder={t('projects.edit.templates_repo_placeholder')}
                                />
                            </FormField>
                        </div>
                    </SpaceBetween>
                }
            />

            <ConfirmationDialog
                danger
                visible={isResetTemplatesRepoVisible}
                onDiscard={closeResetTemplatesRepoDialog}
                onConfirm={confirmResetTemplatesRepo}
                title={t('projects.edit.reset_templates_repo_title')}
                confirmButtonLabel={t('projects.edit.reset_templates_repo')}
                content={<Box variant="p">{t('projects.edit.reset_templates_repo_message')}</Box>}
            />
        </>
    );
};
