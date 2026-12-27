import React from 'react';
import { useTranslation } from 'react-i18next';

import { PropertyFilter } from 'components';

import { requestParamsToTokens } from 'libs/filters';

import { filterKeys, getFilterParams } from './filters';

interface Props {
    params: URLSearchParams;
    onChange: (params: URLSearchParams) => void;
    presets: IPreset[];
}

export const PresetFilter: React.FC<Props> = ({ params, onChange, presets }) => {
    const { t } = useTranslation();
    const properties = [
        { key: filterKeys.PROJECT, label: t('presets.project'), values: presets.map(({ project_name }) => project_name) },
        { key: filterKeys.REPO, label: t('presets.repo'), values: presets.map(({ repo }) => repo) },
        { key: filterKeys.BASE, label: t('presets.base_model'), values: presets.map(({ base }) => base) },
        { key: filterKeys.USER, label: t('presets.user'), values: presets.map(({ pushed_by }) => pushed_by) },
    ];

    const tokens = requestParamsToTokens({ searchParams: params, filterKeys }).tokens;
    const text = params.getAll('q').map((value) => ({ operator: ':', value }));
    const options = properties.flatMap(({ key, values }) =>
        Array.from(new Set(values))
            .sort()
            .map((value) => ({ propertyKey: key, value })),
    );

    return (
        <PropertyFilter
            query={{ operation: 'and', tokens: [...tokens, ...text] }}
            onChange={({ detail }) => onChange(getFilterParams(detail.tokens))}
            hideOperations
            expandToViewport
            filteringProperties={properties.map(({ key, label }) => ({
                key,
                propertyLabel: label,
                groupValuesLabel: label,
                operators: ['='],
            }))}
            filteringOptions={options}
            freeTextFiltering={{ operators: [':'] }}
            i18nStrings={{
                clearFiltersText: t('common.clearFilter'),
                filteringPlaceholder: t('presets.search'),
                filteringAriaLabel: t('presets.search'),
            }}
        />
    );
};
