import { CSSProperties } from 'react';
import { Domain, Logo, VENDOR_LABELS, VENDORS, useVendorRotation } from './CapacityDiagram';

// The token factory diagram, in the capacity diagram's language: raw GPU capacity on the left, the
// layers of the stack in the middle, billable tokens per tenant and model on the right, tokens per
// megawatt in the bottom bar. The capacity cell's domain moves between NVIDIA, AMD and Tenstorrent
// every few seconds; the marks below it name the other silicon. Hovering the capacity cell lights its
// GPUs up in the vendor's colour and its marks in theirs; hovering the tokens cell does the same for
// DeepSeek's tokens, one by one.
// The landing page itself no longer shows it. The dstack Factory docs have it as an SVG.

const LAYERS = [
  { title: 'Multi-tenancy and billing', note: 'Serverless endpoints · metering · quotas · billing' },
  { title: 'Inference optimization', note: 'Registry · agent-based toolkit' },
  { title: 'Production-grade inference', note: 'Routing · PD disaggregation · multi-node' },
  { title: 'Training', note: 'Distributed training · fine-tuning · RL' },
  { title: 'Capacity management', note: 'Bare metal or Kubernetes · observability' },
];

// Tokens per tenant: how many of GLM-5.3 and of DeepSeek-V4-Pro.
const TENANTS = [
  { name: 'Tenant A', glm: 64, deepseek: 0 },
  { name: 'Tenant B', glm: 30, deepseek: 34 },
];

function Tokens({ glm, deepseek }: { glm: number; deepseek: number }) {
  return (
    <span className="tf-tokens">
      {Array.from({ length: glm }, (_, i) => <i className="tf-tok" key={`g${i}`} />)}
      {Array.from({ length: deepseek }, (_, i) => (
        <i className="tf-tok tf-tok--alt" style={{ '--i': i } as CSSProperties} key={`d${i}`} />
      ))}
    </span>
  );
}

export function TokenFactoryDiagram() {
  const vendor = useVendorRotation()('nvidia');
  return (
    <div className="cap-diagram-wrap cap-diagram-wrap--color">
      <div
        className="arch-diagram tf-diagram"
        role="img"
        aria-label={
          'dstack Factory, from raw GPU capacity to billable tokens: NVIDIA, AMD, Tenstorrent or custom capacity, ' +
          'owned or rented; multi-tenancy and billing, inference optimization, production-grade inference, training ' +
          'and capacity management; tokens of GLM-5.3 and DeepSeek-V4-Pro billed per tenant and model; tokens per ' +
          'megawatt maximized for the hardware, model and workload.'
        }
      >
        <div className="arch-diagram__title">dstack Factory</div>

        <div className="arch-body">
          <div className="tf-cols">
            <div className={`cap-dc cap-brand cap-brand--${vendor} tf-capacity`}>
              <div className="cap-dc__head">
                <span className="arch-cell__label">Raw GPU capacity</span>
                <span className="cap-note">Owned or rented</span>
              </div>
              <Domain vendor={vendor} key={vendor} />
              <div className="tf-marks">
                {VENDORS.filter(other => other !== vendor).map(other => (
                  <span className="tf-swap" key={other}>
                    <Logo name={other} />
                    {VENDOR_LABELS[other]}
                  </span>
                ))}
                <span className="cap-muted">Custom</span>
              </div>
              <span className="cap-note">InfiniBand or RoCE · storage</span>
            </div>

            <div className="cap-dc tf-layers">
              {LAYERS.map(({ title, note }) => (
                <div key={title}>
                  <b>{title}</b>
                  <span>{note}</span>
                </div>
              ))}
            </div>

            <div className="cap-dc cap-brand cap-brand--deepseek tf-billed">
              <div className="cap-dc__head">
                <span className="arch-cell__label">Billable tokens</span>
                <span className="cap-note">Per tenant, per model</span>
              </div>
              {TENANTS.map(({ name, glm, deepseek }) => (
                <div key={name}>
                  <span className="tf-who">{name}</span>
                  <Tokens glm={glm} deepseek={deepseek} />
                </div>
              ))}
              <div className="tf-legend">
                <span><i className="tf-tok" /><Logo name="glm" />GLM-5.3</span>
                <span><i className="tf-tok tf-tok--alt" /><Logo name="deepseek" />DeepSeek-V4-Pro</span>
              </div>
            </div>
          </div>
        </div>

        <div className="cap-base cap-base--one">
          <div>
            <span className="cap-base__title">Tokens per megawatt</span>
            <span className="cap-base__note">Maximized for the operator's hardware, model and workload</span>
          </div>
        </div>
      </div>
    </div>
  );
}
