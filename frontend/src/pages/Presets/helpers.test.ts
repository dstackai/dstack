import { filterPresets, getFilterParams, pageNumber } from './List/filters';
import { getPresetCommands, getPresetReference, getRequiredEnv, getVerifiedHardware } from './helpers';

const preset: IPreset = {
    id: 'a',
    name: 'quick',
    base: 'Publisher/Model',
    repo: 'Other/Weights-FP8',
    project_name: 'first',
    pushed_by: 'alice',
    created_at: '2026-01-01T01:00:00Z',
};
const copy = { ...preset, id: 'b', project_name: 'second', pushed_by: 'bob' };
const archived = { ...preset, id: 'c', name: null, base: 'Other/Model' };

describe('Preset CLI instructions', () => {
    it('keeps a name qualified for both pull and export', () => {
        const commands = getPresetCommands(preset, 'quick');
        expect(commands.pull).toBe('dstack preset pull first/quick');
        expect(commands.exportCommand).toBe('dstack preset export first/quick -f preset.dstack.yml');
    });

    it('uses the exact ID for ID links even when the preset still has a name', () => {
        for (const item of [preset, archived]) {
            const commands = getPresetCommands(item, item.id);
            expect(commands.pull).toBe(`dstack preset pull first/${item.id}`);
            expect(commands.exportCommand).toBe(`dstack preset export ${item.id} -f preset.dstack.yml`);
        }
    });

    it('lists each shell variable once and omits fixed values', () => {
        expect(getRequiredEnv({ A: { key: 'TOKEN' }, B: { key: 'TOKEN' }, C: 'fixed' })).toEqual(['TOKEN']);
        expect(getRequiredEnv()).toEqual([]);
    });
});

describe('Preset cards', () => {
    it('filters base models and serving repos independently or together', () => {
        const variant = { ...preset, id: 'v', repo: 'Other/Weights' };
        const catalog = [preset, variant, archived];
        expect(filterPresets(catalog, new URLSearchParams({ base: preset.base }))).toEqual([preset, variant]);
        expect(filterPresets(catalog, new URLSearchParams({ repo: preset.repo }))).toEqual([preset, archived]);
        expect(filterPresets(catalog, new URLSearchParams({ base: preset.base, repo: preset.repo }))).toEqual([preset]);
    });

    it('counts equal configurations across groups while keeping different CPU and GPU counts separate', () => {
        const gpu = (name: string, count: number) => ({ gpu: { name: [name], count: { min: count, max: count } } });
        const cpu = (count: number) => ({ ...gpu('', 0), cpu: { count: { min: count, max: count } } });
        const groups = [
            { name: 'router', replicas: [cpu(8), cpu(16), cpu(8)] },
            { name: 'prefill', replicas: [gpu('A', 4)] },
            { name: 'decode', replicas: [gpu('A', 4), gpu('A', 2), gpu('B', 1)] },
        ];
        expect(getVerifiedHardware(groups)).toEqual(['2 × A:4', '1 × A:2', '1 × B:1', '2 × CPU:8', '1 × CPU:16']);
    });

    it('keeps same-named presets project-qualified and superseded presets addressable by ID', () => {
        expect([preset, copy, archived].map(getPresetReference)).toEqual(['first/quick', 'second/quick', 'first/c']);
        const catalog = [preset, copy, archived];
        expect(filterPresets(catalog, new URLSearchParams({ base: preset.base }))).toEqual([preset, copy]);
        expect(filterPresets(catalog, new URLSearchParams({ q: 'MODEL fp8', project_name: 'second' }))).toEqual([copy]);
        expect(filterPresets(catalog, new URLSearchParams({ username: 'bob', project_name: 'first' }))).toEqual([]);
        expect(filterPresets(catalog, new URLSearchParams({ q: 'first/c' }))).toEqual([archived]);
    });

    it('combines free text and property filters and replaces a changed project', () => {
        const params = getFilterParams([
            { propertyKey: 'project_name', operator: '=', value: 'first' },
            { operator: ':', value: 'publisher' },
            { operator: ':', value: 'quick' },
            { operator: ':', value: 'FP8' },
            { propertyKey: 'project_name', operator: '=', value: 'second' },
        ]);
        expect(params.getAll('q')).toEqual(['publisher', 'quick', 'FP8']);
        expect(params.getAll('project_name')).toEqual(['second']);
        expect(filterPresets([preset, copy, { ...copy, name: 'other' }], params)).toEqual([copy]);
    });

    it('bounds the requested page after a filtered result shrinks', () => {
        expect(pageNumber(new URLSearchParams('page=5'), 2)).toBe(2);
        expect(pageNumber(new URLSearchParams('page=1.5'), 2)).toBe(1);
    });
});
