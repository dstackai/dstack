import { namesOf, patchbay } from '../patchbay';
import { anyModel } from './anymodel';

export const datacenterRuns = patchbay('datacenter', {
  ...anyModel,
  title: 'The orchestration stack, with a building for every platform',
  labels: namesOf('datacenter', 'tag'),
});
export const datacenter = datacenterRuns.story;
