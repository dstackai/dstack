export const getPresetReference = (preset: IPreset) => `${preset.project_name}/${preset.name ?? preset.id}`;

export const getPresetCommands = (preset: IPreset, reference: string) => {
    // An ID link must still pull that exact version if the name moves.
    const byName = preset.name && reference === preset.name;
    const remote = byName ? getPresetReference(preset) : `${preset.project_name}/${preset.id}`;
    const file = 'preset.dstack.yml';
    return {
        pull: `dstack preset pull ${remote}`,
        exportCommand: `dstack preset export ${byName ? remote : preset.id} -f ${file}`,
        file,
    };
};

// Only pass-through entries need values from the user's shell.
export const getRequiredEnv = (env: Record<string, string | { key: string }> = {}) =>
    Array.from(new Set(Object.values(env).flatMap((value) => (typeof value === 'string' ? [] : [value.key]))));

// Use the Offers hardware:count notation for one replica, then count matching replicas across groups.
// Verified resources have exact counts. A zero GPU count means we show the CPU count instead.
export const getVerifiedHardware = (groups: IPresetVerificationReplicaGroup[]): string[] => {
    const gpus = new Map<string, number>();
    const cpus = new Map<string, number>();

    for (const group of groups) {
        for (const { cpu, gpu } of group.replicas) {
            const isCpu = gpu?.count?.min === 0;
            const count = isCpu ? cpu?.count?.min : gpu?.count?.min;
            const model = isCpu ? 'CPU' : gpu?.name?.[0];
            if (!model || typeof count !== 'number') continue;

            const key = `${model}:${count}`;
            const hardware = isCpu ? cpus : gpus;
            hardware.set(key, (hardware.get(key) ?? 0) + 1);
        }
    }

    return [gpus, cpus].flatMap((hardware) => Array.from(hardware, ([key, replicas]) => `${replicas} × ${key}`));
};
