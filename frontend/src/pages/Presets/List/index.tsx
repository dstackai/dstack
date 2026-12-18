import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';
import { format } from 'date-fns';
import { usePresetViewer } from 'PublicApp/PresetApp';

import { Alert, Button, Cards, Header, ListEmptyMessage, NavigateLink, Pagination } from 'components';

import { DATE_TIME_FORMAT, PRESETS_DOCS_URL } from 'consts';
import { useBreadcrumbs } from 'hooks';
import { ROUTES } from 'routes';
import { useGetAllPresetsQuery } from 'services/preset';

import { getPresetReference } from '../helpers';
import { PresetFilter } from './Filter';
import { filterKeys, filterPresets, pageNumber } from './filters';
import { VerifiedOnSummary } from './VerifiedOnSummary';

import styles from './styles.module.scss';

const PAGE_SIZE = 9;

export const PresetList: React.FC = () => {
    const { t } = useTranslation();
    const [params, setParams] = useSearchParams();
    const { currentData, error, isFetching: loading, refetch } = useGetAllPresetsQuery();
    const presets = error ? [] : (currentData ?? []);
    const filtered = useMemo(() => filterPresets(presets, params), [presets, params]);
    const pageCount = Math.ceil(filtered.length / PAGE_SIZE);
    const page = pageNumber(params, pageCount);
    const start = (page - 1) * PAGE_SIZE;
    const items = filtered.slice(start, start + PAGE_SIZE);
    useBreadcrumbs([{ text: t('navigation.presets'), href: ROUTES.PRESETS.LIST }]);

    const changePage = (nextPage: number) => {
        const next = new URLSearchParams(params);
        if (nextPage === 1) next.delete('page');
        else next.set('page', String(nextPage));
        setParams(next);
    };

    const hasFilters = ['q', ...Object.values(filterKeys)].some((key) => params.get(key));

    return (
        <Cards
            variant="full-page"
            stickyHeader
            header={
                <Header
                    variant="awsui-h1-sticky"
                    counter={!loading && !error ? `(${filtered.length})` : undefined}
                    actions={<Button iconName="refresh" disabled={loading} ariaLabel={t('common.refresh')} onClick={refetch} />}
                >
                    {t('presets.list_page_title')}
                </Header>
            }
            filter={
                <div className={styles.propertyFilter}>
                    <PresetFilter params={params} presets={presets} onChange={(next) => setParams(next, { replace: true })} />
                </div>
            }
            pagination={
                pageCount > 1 && (
                    <Pagination
                        currentPageIndex={page}
                        pagesCount={pageCount}
                        onChange={({ detail }) => changePage(detail.currentPageIndex)}
                    />
                )
            }
            trackBy="id"
            items={items}
            loading={loading}
            loadingText={t('common.loading')}
            empty={
                error ? (
                    <Alert type="error" header={t('presets.load_error_title')}>
                        {t('presets.load_error_message')}
                    </Alert>
                ) : (
                    <EmptyMessage onClear={hasFilters ? () => setParams({}) : undefined} />
                )
            }
            cardsPerRow={[{ cards: 1 }, { cards: 2, minWidth: 660 }, { cards: 3, minWidth: 1020 }]}
            firstIndex={start + 1}
            totalItemsCount={filtered.length}
            cardDefinition={{
                header: (preset) => (
                    <NavigateLink
                        className={styles.cardLink}
                        fontSize="inherit"
                        href={ROUTES.PRESETS.DETAILS.FORMAT(preset.project_name, preset.name ?? preset.id)}
                        ariaLabel={`${preset.repo} — ${getPresetReference(preset)}`}
                    >
                        {preset.repo}
                    </NavigateLink>
                ),
                sections: [
                    {
                        id: 'reference',
                        content: getPresetReference,
                    },
                    {
                        id: 'hardware',
                        header: t('presets.verified_on'),
                        width: 64,
                        content: (preset) => <VerifiedOnSummary preset={preset} />,
                    },
                    {
                        id: 'created',
                        header: t('presets.created_at'),
                        width: 36,
                        content: ({ created_at }) => (
                            <time dateTime={created_at} title={format(new Date(created_at), DATE_TIME_FORMAT)}>
                                {format(new Date(created_at), 'MMM d, yyyy')}
                            </time>
                        ),
                    },
                ],
            }}
        />
    );
};

const EmptyMessage: React.FC<{ onClear?: () => void }> = ({ onClear }) => {
    const { t } = useTranslation();
    const { isAuthenticated } = usePresetViewer();

    if (onClear) {
        return (
            <ListEmptyMessage title={t('presets.nomatch_message_title')} message={t('presets.nomatch_message_text')}>
                <Button onClick={onClear}>{t('common.clearFilter')}</Button>
            </ListEmptyMessage>
        );
    }

    if (!isAuthenticated) {
        return (
            <ListEmptyMessage
                title={t('presets.public_empty_message_title')}
                message={t('presets.public_empty_message_text')}
            />
        );
    }

    return (
        <ListEmptyMessage title={t('presets.empty_message_title')} message={t('presets.empty_message_text')}>
            <Button variant="primary" href={PRESETS_DOCS_URL} target="_blank" external>
                {t('presets.documentation')}
            </Button>
        </ListEmptyMessage>
    );
};
