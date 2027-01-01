import { datacenter } from './stories/datacenter';
import type { Story } from './stage';

export const scenes = { datacenter } satisfies Record<string, Story>;
export type SceneName = keyof typeof scenes;
