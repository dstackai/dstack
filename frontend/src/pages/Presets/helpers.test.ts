import { getPresetCommands } from './helpers';

test('a link by ID pins both pull and export even when the preset has a name', () => {
    const preset: IPreset = {
        id: '356111fe-74d2-43ee-8c1c-a02263e6019e',
        name: 'quick',
        project_name: 'team',
        base: 'Publisher/Model',
        repo: 'Publisher/Weights',
        pushed_by: 'alice',
        created_at: '2026-01-01T00:00:00Z',
    };
    const { pull, exportCommand } = getPresetCommands(preset, preset.id);
    expect(pull).toBe(`dstack preset pull team/${preset.id}`);
    expect(exportCommand).toBe(`dstack preset export ${preset.id} -f preset.dstack.yml`);
});
