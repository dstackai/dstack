import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams, useSearchParams } from 'react-router-dom';
import { product } from 'product';

import {
    Alert,
    Box,
    Button,
    Code,
    Container,
    ContentLayout,
    CopyToClipboard,
    DetailsHeader,
    Header,
    KeyValuePairs,
    Loader,
    NavigateLink,
    SpaceBetween,
    Tabs,
    TokenVisibilityButton,
} from 'components';

import { useAppSelector, useBreadcrumbs } from 'hooks';
import { copyToClipboard, getServerError, riseRouterException, TOKEN_MASK } from 'libs';
import { ROUTES } from 'routes';
import { useGetProjectGatewaysQuery } from 'services/gateway';
import { useGetProjectImportPoliciesQuery } from 'services/import';

import { selectAuthToken } from 'App/slice';

import { formatPrice, formatQuotas, PRICES } from './Exports/helpers';
import { ModelStatus } from '../components/ModelStatus';
import { getModelRegion } from '../helpers';
import { ModelChat } from './Chat';
import { ModelExports } from './Exports';
import { getCurlModelCode, getJavaScriptModelCode, getModelUrl, getPythonModelCode } from './helpers';
import { useModel } from './hooks';
import { ModelMetering } from './Metering';

import styles from './styles.module.scss';

enum ModelTab {
    Details = 'details',
    Exports = 'exports',
    Metering = 'metering',
    Chat = 'chat',
}

enum CodeTab {
    Python = 'python',
    Curl = 'curl',
    JavaScript = 'javascript',
}

export const ModelDetailsPage: React.FC = () => {
    const { t } = useTranslation();
    const token = useAppSelector(selectAuthToken);
    const [codeTab, setCodeTab] = useState<CodeTab>(CodeTab.Python);
    const [isTokenVisible, setIsTokenVisible] = useState<boolean>(false);
    const params = useParams();
    // The project that the page is for: it deploys the model or imports it
    const paramProjectName = params.projectName ?? '';
    const paramModelName = params['*'] ?? '';
    const [searchParams] = useSearchParams();

    const { model, isLoading, error, isNotFound, hasMetering } = useModel(paramProjectName, paramModelName);
    const { currentData: gateways } = useGetProjectGatewaysQuery({ projectName: paramProjectName });

    // The prices and quotas that the project gets for a model it imports
    const hasExportPolicy = product.hasBilling && !!model && !model.run;

    const { currentData: importPolicies } = useGetProjectImportPoliciesQuery(
        { project_name: paramProjectName },
        { skip: !hasExportPolicy },
    );

    const exportPolicy = importPolicies?.find(({ model_name }) => model_name === paramModelName)?.policy;

    useBreadcrumbs([
        {
            text: t('navigation.project_other'),
            href: ROUTES.PROJECT.LIST,
        },
        {
            text: paramProjectName,
            href: ROUTES.PROJECT.DETAILS.FORMAT(paramProjectName),
        },
        {
            text: t('navigation.models'),
            href: ROUTES.MODELS.LIST,
        },
        {
            text: paramModelName,
            href: ROUTES.MODELS.DETAILS.FORMAT(paramProjectName, paramModelName),
        },
    ]);

    useEffect(() => {
        if (isNotFound) {
            riseRouterException();
        }
    }, [isNotFound]);

    const displayedToken = isTokenVisible ? token : TOKEN_MASK;
    const region = model && getModelRegion(model, gateways);
    const modelUrl = getModelUrl(model);
    const codeParams = { model };

    const pythonCode = getPythonModelCode({ ...codeParams, token: displayedToken });

    const curlCode = getCurlModelCode({ ...codeParams, token: displayedToken });

    const javaScriptCode = getJavaScriptModelCode({ ...codeParams, token: displayedToken });

    const copyProps = {
        variant: 'inline',
        copyButtonAriaLabel: t('common.copy'),
        copySuccessText: t('common.copied'),
        copyErrorText: t('common.copy_failed'),
    } as const;

    const onCopyCode = () => {
        switch (codeTab) {
            case CodeTab.Python:
                return copyToClipboard(getPythonModelCode({ ...codeParams, token }));
            case CodeTab.Curl:
                return copyToClipboard(getCurlModelCode({ ...codeParams, token }));
            case CodeTab.JavaScript:
                return copyToClipboard(getJavaScriptModelCode({ ...codeParams, token }));
        }
    };

    const tabs = [
        {
            label: t('models.details.title'),
            id: ModelTab.Details,
            href: ROUTES.MODELS.DETAILS.FORMAT(paramProjectName, paramModelName),
        },
        // Exports exist only where the server enables them, and are of a model that the project deploys
        product.hasExports &&
            !!model?.run && {
                label: t('models.exports.title'),
                id: ModelTab.Exports,
                href: ROUTES.MODELS.DETAILS.EXPORTS.FORMAT(paramProjectName, paramModelName),
            },
        hasMetering && {
            label: t('models.metering.title'),
            id: ModelTab.Metering,
            href: ROUTES.MODELS.DETAILS.METERING.FORMAT(paramProjectName, paramModelName),
        },
        {
            label: t('models.chat'),
            id: ModelTab.Chat,
            href: ROUTES.MODELS.DETAILS.CHAT.FORMAT(paramProjectName, paramModelName),
        },
    ].filter(Boolean) as {
        label: string;
        id: ModelTab;
        href: string;
    }[];

    // A user who doesn't get a tab gets the Details tab at its address
    const activeTabId = tabs.find(({ id }) => id === searchParams.get('tab'))?.id ?? ModelTab.Details;
    const modelKey = `${paramProjectName}/${paramModelName}`;

    return (
        <div className={styles.page}>
            <ContentLayout header={<DetailsHeader title={paramModelName} />}>
                {isLoading && (
                    <Container>
                        <Loader />
                    </Container>
                )}

                {error && <Alert type="error">{t('common.server_error', { error: getServerError(error) })}</Alert>}

                {model && (
                    <>
                        <div className={styles.tabs}>
                            <Tabs withNavigation tabs={tabs} activeTabId={activeTabId} />
                        </div>

                        {activeTabId === ModelTab.Details && (
                            <>
                                <Container header={<Header variant="h2">{t('common.general')}</Header>}>
                                    <KeyValuePairs
                                        columns={4}
                                        items={[
                                            ...(region ? [{ label: t('models.region'), value: region }] : []),
                                            ...(model.run
                                                ? [
                                                      {
                                                          label: t('models.run'),
                                                          value: (
                                                              <NavigateLink
                                                                  href={ROUTES.PROJECT.DETAILS.RUNS.DETAILS.FORMAT(
                                                                      model.project_name,
                                                                      model.run.id,
                                                                  )}
                                                              >
                                                                  {model.run.run_name}
                                                              </NavigateLink>
                                                          ),
                                                      },
                                                  ]
                                                : []),
                                            { label: t('models.status'), value: <ModelStatus model={model} /> },
                                        ]}
                                    />
                                </Container>

                                {hasExportPolicy && (
                                    <Container header={<Header variant="h2">{t('models.export_policy')}</Header>}>
                                        <KeyValuePairs
                                            columns={4}
                                            items={[
                                                ...PRICES.map((price) => ({
                                                    label: t(`models.exports.${price}_price`),
                                                    value: importPolicies
                                                        ? formatPrice(exportPolicy?.prices?.[price] ?? 0)
                                                        : '-',
                                                })),
                                                {
                                                    label: t('models.exports.quotas'),
                                                    value: (exportPolicy?.quotas && formatQuotas(exportPolicy.quotas)) || '-',
                                                },
                                            ]}
                                        />
                                    </Container>
                                )}

                                {modelUrl && (
                                    <Container header={<Header variant="h2">{t('models.endpoint')}</Header>}>
                                        <SpaceBetween size="l">
                                            <KeyValuePairs
                                                columns={3}
                                                items={[
                                                    {
                                                        label: t('models.base_url'),
                                                        value: <CopyToClipboard {...copyProps} textToCopy={modelUrl} />,
                                                    },
                                                    {
                                                        label: t('models.model'),
                                                        value: <CopyToClipboard {...copyProps} textToCopy={model.name} />,
                                                    },
                                                    {
                                                        label: t('models.api_key'),
                                                        value: (
                                                            <>
                                                                <CopyToClipboard
                                                                    {...copyProps}
                                                                    textToCopy={token ?? ''}
                                                                    textToDisplay={TOKEN_MASK}
                                                                />

                                                                <Box
                                                                    variant="small"
                                                                    color="text-body-secondary"
                                                                    display="block"
                                                                >
                                                                    {t('models.api_key_description')}
                                                                </Box>
                                                            </>
                                                        ),
                                                    },
                                                ]}
                                            />

                                            <div className={styles.viewCodeControls}>
                                                <div className={styles.copyButton}>
                                                    <SpaceBetween direction="horizontal" size="xs">
                                                        <TokenVisibilityButton
                                                            visible={isTokenVisible}
                                                            onChange={setIsTokenVisible}
                                                        />
                                                        <Button iconName="copy" onClick={onCopyCode}></Button>
                                                    </SpaceBetween>
                                                </div>

                                                <Tabs
                                                    onChange={({ detail }) => setCodeTab(detail.activeTabId as CodeTab)}
                                                    activeTabId={codeTab}
                                                    tabs={[
                                                        {
                                                            label: 'Python',
                                                            id: CodeTab.Python,
                                                            content: <Code>{pythonCode}</Code>,
                                                        },
                                                        {
                                                            label: 'cURL',
                                                            id: CodeTab.Curl,
                                                            content: <Code>{curlCode}</Code>,
                                                        },
                                                        {
                                                            label: 'JavaScript',
                                                            id: CodeTab.JavaScript,
                                                            content: <Code>{javaScriptCode}</Code>,
                                                        },
                                                    ]}
                                                />
                                            </div>
                                        </SpaceBetween>
                                    </Container>
                                )}
                            </>
                        )}

                        {/* Remount tabs on model change so the chat and the filters of one model don't show for another */}
                        {activeTabId === ModelTab.Exports && <ModelExports key={modelKey} model={model} />}
                        {activeTabId === ModelTab.Metering && <ModelMetering key={modelKey} model={model} />}
                        {activeTabId === ModelTab.Chat && <ModelChat key={modelKey} model={model} />}
                    </>
                )}
            </ContentLayout>
        </div>
    );
};
