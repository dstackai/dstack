import React, { FC } from 'react';
import { useTranslation } from 'react-i18next';
import classNames from 'classnames';

import {
    Button,
    Code,
    Container,
    FormField,
    Header,
    Popover,
    PropertyFilter,
    SpaceBetween,
    StatusIndicator,
    TokenVisibilityButton,
} from 'components';

import { copyToClipboard } from 'libs';

import type { useFilters } from 'pages/Offers/List/hooks/useFilters';
import { useConfigProjectCliCommand } from 'pages/Project/hooks/useConfigProjectCliComand';

import styles from './styles.module.scss';

const INSTALL_COMMAND = 'uv tool install dstack -U';
const SKILLS_COMMAND = 'npx skills add dstackai/dstack';

export const LaunchFilter: FC<{ filters: ReturnType<typeof useFilters>; keys?: string[] }> = ({ filters, keys }) => {
    const { t } = useTranslation();
    const {
        propertyFilterRef,
        propertyFilterQuery,
        onChangePropertyFilter,
        clearFilter,
        filteringOptions,
        filteringProperties,
        filteringStatusType,
        handleLoadItems,
    } = filters;

    return (
        <div className={styles.filter}>
            <PropertyFilter
                ref={propertyFilterRef}
                query={propertyFilterQuery}
                onChange={onChangePropertyFilter}
                customFilterActions={
                    <Button variant="link" formAction="none" onClick={clearFilter}>
                        {t('common.clearFilter')}
                    </Button>
                }
                expandToViewport
                hideOperations
                i18nStrings={{
                    clearFiltersText: t('common.clearFilter'),
                    filteringAriaLabel: t('offer.filter_property_placeholder'),
                    filteringPlaceholder: t('offer.filter_property_placeholder'),
                }}
                filteringOptions={
                    keys ? filteringOptions.filter(({ propertyKey }) => keys.includes(propertyKey ?? '')) : filteringOptions
                }
                filteringProperties={keys ? filteringProperties.filter(({ key }) => keys.includes(key)) : filteringProperties}
                filteringStatusType={filteringStatusType}
                onLoadItems={handleLoadItems}
            />
        </div>
    );
};

interface CliProps {
    projectName?: string;
    standalone?: boolean;
    title: string;
    info?: React.ReactNode;
    docsUrl: string;
    children: React.ReactNode;
}

export const LaunchCliPanel: FC<CliProps> = ({ projectName, standalone = false, title, info, docsUrl, children }) => {
    const { t } = useTranslation();

    return (
        <Container
            className={standalone ? styles.standalone : undefined}
            fitHeight={!standalone}
            header={
                <Header
                    variant="h2"
                    info={info}
                    actions={
                        <Button href={docsUrl} target="_blank" iconName="external" iconAlign="right">
                            {t('runs.launch_page.docs')}
                        </Button>
                    }
                >
                    {title}
                </Header>
            }
        >
            <SpaceBetween size="m">
                <FormField label={t('runs.launch_page.cli_install')} stretch={standalone}>
                    <CopyableCode command={INSTALL_COMMAND} />
                </FormField>

                {projectName && <AddProjectCommand key={projectName} projectName={projectName} stretch={standalone} />}

                {children}
            </SpaceBetween>
        </Container>
    );
};

interface AgentsProps {
    title: string;
    description?: React.ReactNode;
    info?: React.ReactNode;
}

export const LaunchAgentsPanel: FC<AgentsProps> = ({ title, description, info }) => (
    <Container
        header={
            <Header variant="h2" description={description} info={info}>
                {title}
            </Header>
        }
    >
        <CopyableCode command={SKILLS_COMMAND} />
    </Container>
);

const AddProjectCommand: FC<{ projectName: string; stretch: boolean }> = ({ projectName, stretch }) => {
    const { t } = useTranslation();
    const [command, copy, visible, setVisible] = useConfigProjectCliCommand({ projectName });
    return (
        <FormField label={t('runs.launch_page.cli_add_project')} stretch={stretch}>
            <CopyableCode
                command={command}
                onCopy={copy}
                actions={<TokenVisibilityButton visible={visible} onChange={setVisible} />}
            />
        </FormField>
    );
};

export const CopyableCode: FC<{ command: string; onCopy?: () => void; actions?: React.ReactNode }> = ({
    command,
    onCopy = () => copyToClipboard(command),
    actions,
}) => {
    const { t } = useTranslation();

    return (
        <div className={styles.codeWrapper}>
            <Code className={classNames(styles.code, actions && styles.codeWithActions)}>{command}</Code>

            <div className={styles.copy}>
                <SpaceBetween direction="horizontal" size="xs">
                    {actions}

                    <Popover
                        dismissButton={false}
                        position="top"
                        size="small"
                        triggerType="custom"
                        content={<StatusIndicator type="success">{t('common.copied')}</StatusIndicator>}
                    >
                        <Button formAction="none" iconName="copy" variant="normal" onClick={onCopy} />
                    </Popover>
                </SpaceBetween>
            </div>
        </div>
    );
};
