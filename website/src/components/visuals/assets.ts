import { pictures } from './plates';
import type { Texture } from './draw';

export const assets: Partial<Record<Texture, string>> = {
  ...pictures,
};
