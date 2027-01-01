import type { Plan } from '../patchbay';

/** What happens in `datacenter` and `datacenterpads`. They only differ in where the names are. */
export const anyModel: Omit<Plan, 'title'> = {
  description:
    'Four open models share one long gateway into dstack. Behind dstack stands one building for each platform: bare-metal racks, a Kubernetes cluster under its helm wheel, virtual machines in glass, and the clouds. Tokens run in front as a stream of dashes, compute runs behind as a solid line. GLM is served on Kubernetes, bare metal and in a cloud at once, and Kimi joins it. DeepSeek is optimized on the machines that are still free, and Qwen is fine-tuned wherever there is room. Everything green is in use.',
  // The words on the panel and the light say enough.
  captions: false,
  starts: [
    {
      title: 'Serve GLM on several platforms at once',
      seconds: 4.8,
      model: 'glm',
      work: 'infer',
      uses: ['k8s 0', 'metal 0', 'cloud'],
    },
    {
      title: 'Serve Kimi alongside GLM',
      seconds: 4.6,
      model: 'kimi',
      work: 'infer',
      uses: ['k8s 1', 'vms 0 1', 'metal 1'],
    },
    {
      title: 'Optimize DeepSeek on machines still free',
      seconds: 4.8,
      model: 'deepseek',
      work: 'tune',
      uses: ['metal 2 3', 'vms 2', 'cloud'],
    },
    {
      title: 'Fine-tune Qwen wherever there is room',
      seconds: 4.8,
      model: 'qwen',
      work: 'train',
      uses: ['k8s 2 3', 'vms 3', 'cloud'],
    },
    { title: 'Any model, any platform, any silicon', seconds: 4.8, model: 'kimi', work: 'infer' },
  ],
};
