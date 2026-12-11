import { CSSProperties, useState } from 'react';
import { Logo } from './CapacityDiagram';

// Multi-node training, in the capacity diagram's language: running runs on NVLink and UALink domains of
// 18 four-GPU nodes, the job queue beside them, and a bottom bar. train-moe spans two NVIDIA domains;
// rl-agents runs on the AMD domain, left of the node whose GPU failed its health check. Hovering a run,
// in the queue or on its domains, lights its GPUs up node by node and marks its row in the queue.

type Run = 'train-moe' | 'rl-agents';

const NODES = 18;
const FAILED_NODE = 9; // the AMD domain's node in the last column of the second row

const DOMAINS: { vendor: 'nvidia' | 'amd'; run: Run }[] = [
  { vendor: 'nvidia', run: 'train-moe' },
  { vendor: 'nvidia', run: 'train-moe' },
  { vendor: 'amd', run: 'rl-agents' },
];

const QUEUE: { name: string; note: string; run?: Run }[] = [
  { name: 'train-moe', note: 'running', run: 'train-moe' },
  { name: 'rl-agents', note: 'running', run: 'rl-agents' },
  { name: 'pretrain-llm', note: 'priority 80' },
  { name: 'fine-tune-qwen', note: 'priority 50' },
  { name: 'eval-suite', note: 'priority 50' },
  { name: 'distill-small', note: 'priority 40' },
  { name: 'reward-model', note: 'priority 40' },
];

const BASE = [
  { title: 'Topology-aware scheduling', note: 'NVLink / UALink, InfiniBand / RoCE' },
  { title: 'GPU health', note: 'Faulty nodes out of scheduling' },
  { title: 'Fault recovery', note: 'A failed run resubmitted whole' },
];

function Domain({ vendor, failed }: { vendor: 'nvidia' | 'amd'; failed: boolean }) {
  return (
    <div className="cap-domain trn-domain">
      <div className="cap-domain__label">
        <Logo name={vendor} />
        {vendor === 'nvidia' ? 'NVIDIA' : 'AMD'}
        <span className="cap-muted">{vendor === 'nvidia' ? 'NVLink' : 'UALink'}</span>
      </div>
      <div className="cap-nodes">
        {Array.from({ length: NODES }, (_, node) => {
          const bad = failed && node === FAILED_NODE;
          // rl-agents takes the AMD domain's first four columns, the failed node's column left out
          const idle = failed && node % 5 === 4;
          return (
            <span
              className={`cap-node${bad ? ' cap-node--failed' : ''}${idle ? ' trn-node--idle' : ''}`}
              style={{ '--i': node } as CSSProperties}
              key={node}
            >
              {[0, 1, 2, 3].map(gpu => (
                <span className={`cap-gpu${bad && gpu === 1 ? ' cap-gpu--failed' : ''}`} key={gpu} />
              ))}
            </span>
          );
        })}
      </div>
      {failed && <span className="trn-frame trn-frame--part" />}
    </div>
  );
}

export function TrainingDiagram() {
  const [active, setActive] = useState<Run | null>(null);
  const hover = (run: Run | null) => ({
    onMouseEnter: () => setActive(run),
    onMouseLeave: () => setActive(null),
  });

  return (
    <div className="cap-diagram-wrap">
      <div
        className="arch-diagram trn-diagram"
        role="img"
        aria-label={
          'Multi-node training: train-moe runs across two NVIDIA NVLink domains and rl-agents on an AMD UALink ' +
          'domain, left of a node whose GPU failed its health check; five more runs wait in the job queue by ' +
          'priority. Topology-aware scheduling, GPU health and fault recovery.'
        }
      >
        <div className="arch-diagram__title">Multi-node training</div>

        <div className="arch-body">
          <div className="trn-cols">
            <div className="cap-dc">
              <span className="arch-cell__label">Running</span>
              <div className="trn-area">
                {DOMAINS.map(({ vendor, run }, index) => (
                  <div
                    className={`trn-slot trn-run--${run}${active === run ? ' is-active' : ''}`}
                    {...hover(run)}
                    key={index}
                  >
                    <Domain vendor={vendor} failed={vendor === 'amd'} />
                  </div>
                ))}
                <span className={`trn-frame trn-frame--moe${active === 'train-moe' ? ' is-active' : ''}`} />
                <span className="trn-run-label trn-run-label--moe">train-moe</span>
                <span className="trn-run-label trn-run-label--rl">rl-agents</span>
              </div>
            </div>

            <div className="cap-dc">
              <span className="arch-cell__label">Job queue</span>
              <div className="trn-runs">
                {QUEUE.map(({ name, note, run }) => (
                  <div
                    className={`trn-row${run ? ' trn-row--running' : ''}${run && active === run ? ' is-active' : ''}`}
                    {...(run ? hover(run) : {})}
                    key={name}
                  >
                    <b>{name}</b>
                    <span>{note}</span>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>

        <div className="cap-base">
          {BASE.map(({ title, note }) => (
            <div key={title}>
              <span className="cap-base__title">{title}</span>
              <span className="cap-base__note">{note}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
