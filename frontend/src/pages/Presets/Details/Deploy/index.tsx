import React, { FC, useEffect, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';
import { product } from 'product';
import { usePresetViewer } from 'PublicApp/PresetApp';

import { Alert, Box, Button, ContentLayout, FormField, Header, Loader, SpaceBetween } from 'components';

import { PRESETS_DOCS_URL } from 'consts';
import { useAppSelector } from 'hooks';
import { tokensToSearchParams } from 'libs/filters';
import { useGetProjectsQuery } from 'services/project';

import { selectUserName } from 'App/slice';
import { getOfferFilters, useFilters } from 'pages/Offers/List/hooks/useFilters';
import { getApplyCommand } from 'pages/Runs/LaunchOptions/helpers';
import { CopyableCode, LaunchAgentsPanel, LaunchCliPanel, LaunchFilter } from 'pages/Runs/LaunchOptions/shared';

import { getPresetCommands, getRequiredEnv } from '../../helpers';
import { usePresetPage } from '../usePresetPage';

const placementKeys = ['project_name', 'backend', 'region', 'fleet'];

export const PresetDeploy: FC = () => {
    const { t } = useTranslation();
    const { preset, presetId, loading } = usePresetPage('deploy');
    const { isAuthenticated } = usePresetViewer();
    const username = useAppSelector(selectUserName);
    const projects = useGetProjectsQuery({ username }, { skip: !isAuthenticated || !username });

    const renderCommands = () => {
        if (loading || projects.isLoading) return <Loader />;
        if (!preset)
            return (
                <Alert type="error" header={t('presets.unavailable_title')}>
                    {t('presets.unavailable_message')}
                </Alert>
            );

        if (isAuthenticated && projects.currentData?.data.length) {
            return <ProjectCommands key={preset.id} preset={preset} presetId={presetId} projects={projects.currentData.data} />;
        }

        return <Commands preset={preset} presetId={presetId} />;
    };

    return <ContentLayout header={<Header variant="h1">{t('presets.deploy')}</Header>}>{renderCommands()}</ContentLayout>;
};

type PresetProps = { preset: IPresetDetails; presetId: string };

const ProjectCommands: FC<PresetProps & { projects: IProject[] }> = ({ preset, presetId, projects }) => {
    const { t } = useTranslation();
    const [params, setParams] = useSearchParams();
    const [defaults] = useState(() => {
        // Only placement is configurable. The preset defines the resources for each group.
        const initial = new URLSearchParams();
        for (const key of placementKeys) {
            for (const value of params.getAll(key)) initial.append(key, value);
        }
        if (!initial.has('project_name') && projects.some((p) => p.project_name === preset.project_name)) {
            initial.set('project_name', preset.project_name);
        }
        return getOfferFilters(initial);
    });
    const filters = useFilters({ gpus: [], withSearchParams: false, showFleetFilter: true, defaultFilters: defaults });
    const placement = tokensToSearchParams(filters.propertyFilterQuery.tokens);
    const query = placement.toString();
    const project = projects.find((p) => p.project_name === placement.get('project_name'));

    useEffect(() => {
        setParams(query, { replace: true });
    }, [query]);

    return (
        <SpaceBetween size="l">
            <LaunchFilter
                keys={placementKeys}
                filters={{
                    ...filters,
                    filteringOptions: [
                        ...filters.filteringOptions,
                        ...(project?.backends ?? []).map(({ name }) => ({ propertyKey: 'backend', value: name })),
                    ],
                }}
            />
            {project ? (
                <Commands
                    preset={preset}
                    presetId={presetId}
                    projectName={project.project_name}
                    placement={placement}
                    onSelectFleet={() => filters.openFilterValues('fleet')}
                />
            ) : (
                <Box color="text-body-secondary">{t('presets.select_project')}</Box>
            )}
        </SpaceBetween>
    );
};

type CommandsProps = PresetProps & {
    projectName?: string;
    placement?: URLSearchParams;
    onSelectFleet?: () => void;
};

const Commands: FC<CommandsProps> = ({ preset, presetId, projectName, placement = new URLSearchParams(), onSelectFleet }) => {
    const { t } = useTranslation();
    const { pull, exportCommand, file } = getPresetCommands(preset, presetId);
    const required = getRequiredEnv(preset.spec.preset.service.env);
    const sourceHint =
        !product.isSky && projectName !== preset.project_name
            ? t('presets.registry_hint', { project: preset.project_name, url: location.origin })
            : undefined;

    return (
        <SpaceBetween size="l">
            {!placement.get('fleet') && (
                <Alert
                    type="info"
                    action={
                        onSelectFleet && (
                            <Button formAction="none" ariaLabel={t('presets.select_fleet')} onClick={onSelectFleet}>
                                {t('common.select')}
                            </Button>
                        )
                    }
                >
                    {onSelectFleet ? (
                        t('presets.fleet_prompt')
                    ) : (
                        <Trans i18nKey="presets.fleet_cli_hint" values={{ file }} components={{ code: <code /> }} />
                    )}
                </Alert>
            )}
            <LaunchCliPanel standalone projectName={projectName} title={t('presets.deploy_cli')} docsUrl={PRESETS_DOCS_URL}>
                {projectName ? (
                    <FormField stretch label={t('presets.pull_export')} description={sourceHint}>
                        <CopyableCode command={`${pull}\n${exportCommand}`} />
                    </FormField>
                ) : (
                    <>
                        <FormField stretch label={t('presets.pull')} description={sourceHint}>
                            <CopyableCode command={pull} />
                        </FormField>
                        <FormField stretch label={t('presets.export')}>
                            <CopyableCode command={exportCommand} />
                        </FormField>
                    </>
                )}
                <FormField
                    stretch
                    label={t('runs.launch_page.cli_apply')}
                    description={required.length ? t('presets.required_env', { keys: required.join(', ') }) : undefined}
                >
                    <CopyableCode command={getApplyCommand(placement, file, projectName)} />
                </FormField>
            </LaunchCliPanel>
            <LaunchAgentsPanel title={t('presets.deploy_agents')} />
        </SpaceBetween>
    );
};
