const mibToGB = (mib: number): string => `${Math.round(mib / 1024)}GB`;

/** The GPU part of `formatResources` without the `gpu=` prefix, e.g. `H100:80GB:2`. */
export const formatGpu = (resources: IResources): string | null => {
    if (!resources.gpus.length) return null;

    const gpu = resources.gpus[0];
    const gpuParts: string[] = [];

    if (gpu.memory_mib > 0) {
        gpuParts.push(mibToGB(gpu.memory_mib));
    }

    gpuParts.push(String(resources.gpus.length));

    return [gpu.name, ...gpuParts].filter(Boolean).join(':');
};

export const formatResources = (resources: IResources, includeSpot = true): string => {
    const parts: string[] = [];

    if (resources.cpus > 0) {
        const archPrefix = resources.cpu_arch === 'arm' ? 'arm:' : '';
        parts.push(`cpu=${archPrefix}${resources.cpus}`);
    }

    if (resources.memory_mib > 0) {
        parts.push(`mem=${mibToGB(resources.memory_mib)}`);
    }

    if (resources.disk && resources.disk.size_mib > 0) {
        parts.push(`disk=${mibToGB(resources.disk.size_mib)}`);
    }

    const gpu = formatGpu(resources);

    if (gpu) {
        parts.push('gpu=' + gpu);
    }

    let output = parts.join(' ');

    if (includeSpot && resources.spot) {
        output += ' (spot)';
    }

    return output || '-';
};
