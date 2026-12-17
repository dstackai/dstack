import type { PropertyFilterProps } from 'components';

import { getPresetReference } from '../helpers';

export const filterKeys = {
    PROJECT: 'project_name',
    REPO: 'repo',
    BASE: 'base',
    USER: 'username',
};

export const getFilterParams = (tokens: PropertyFilterProps.Query['tokens']) => {
    const params = new URLSearchParams();
    for (const { propertyKey, value } of tokens) {
        if (propertyKey) params.set(propertyKey, value);
        else params.append('q', value);
    }
    return params;
};

export const filterPresets = (items: IPreset[], params: URLSearchParams) => {
    const project = params.get('project_name');
    const user = params.get('username');
    const base = params.get('base');
    const repo = params.get('repo');
    const words = params.getAll('q').join(' ').toLowerCase().trim().split(/\s+/);
    return items.filter((preset) => {
        if (project && project !== preset.project_name) return false;
        if (user && user !== preset.pushed_by) return false;
        if (base && base !== preset.base) return false;
        if (repo && repo !== preset.repo) return false;
        if (!words[0]) return true;

        const text = [preset.base, getPresetReference(preset), preset.repo, preset.pushed_by, preset.id]
            .join(' ')
            .toLowerCase();
        return words.every((word) => text.includes(word));
    });
};

export const pageNumber = (params: URLSearchParams, pages: number) => {
    const page = Number(params.get('page'));
    return Number.isInteger(page) && page > 0 ? Math.min(page, Math.max(1, pages)) : 1;
};
