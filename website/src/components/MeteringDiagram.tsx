import { CSSProperties } from 'react';
import { Logo } from './CapacityDiagram';

// Metering, quotas and billing in dstack Factory, in the other diagrams' language: Tokens and Compute
// as the two main cells, each holding the tenants that use it. Token tenants show their tokens per
// model (as the token factory diagram does); compute tenants sit in a dashed frame around the domain
// they run on (as runs do in the training diagram). Hovering a tenant fades the others and lights its
// tokens or its GPUs up in the brand's colour.

const NODES = 18;

// Tokens per tenant: how many of GLM-5.3 and of DeepSeek-V4-Pro. The squares are the token factory
// diagram's, at its size: 31 to a row here, where that cell is narrower and holds 17.
const TOKEN_TENANTS = [
  { name: 'Tenant A', kind: 'Internal', glm: 93, deepseek: 0 },
  { name: 'Tenant C', kind: 'External', glm: 44, deepseek: 49 },
];

const COMPUTE_TENANTS = [
  { name: 'Tenant B', kind: 'Internal', vendor: 'nvidia', label: 'NVIDIA', link: 'NVLink' },
  { name: 'Tenant D', kind: 'External', vendor: 'amd', label: 'AMD', link: 'UALink' },
] as const;

const BASE = [
  { title: 'Metering', note: 'Per tenant, user and model' },
  { title: 'Quotas', note: 'Per minute, hour or day' },
  { title: 'Billing', note: 'Optional, per token or GPU-hour' },
];

// A tenant's name as the token factory diagram writes it, with internal or external after it.
function TenantName({ name, kind }: { name: string; kind: string }) {
  return (
    <span className="tf-who">
      {name} <span className="cap-muted">{kind}</span>
    </span>
  );
}

export function MeteringDiagram() {
  return (
    <div className="cap-diagram-wrap cap-diagram-wrap--color">
      <div
        className="arch-diagram mtr-diagram"
        role="img"
        aria-label={
          "dstack Factory exports models and fleets to every tenant's project. Tokens: Tenant A and Tenant C, " +
          'metered as input, cached input and output tokens of GLM-5.3 and DeepSeek-V4-Pro. Compute: Tenant B on ' +
          'an NVIDIA NVLink domain and Tenant D on an AMD UALink domain, metered in GPU-hours. Metering per tenant, ' +
          'user and model; quotas per minute, hour or day; optional billing per token or GPU-hour.'
        }
      >
        <div className="arch-diagram__title inf-gw">
          dstack Factory
          <span className="inf-gw__note">Models and fleets exported to every tenant's project</span>
        </div>

        <div className="arch-body">
          <div className="mtr-cols">
            <div className="cap-dc">
              <div className="cap-dc__head">
                <span className="arch-cell__label">Tokens</span>
                <span className="cap-note">Input, cached input and output</span>
              </div>
              {TOKEN_TENANTS.map(({ name, kind, glm, deepseek }) => (
                <div className="mtr-tenant cap-brand cap-brand--deepseek" key={name}>
                  <TenantName name={name} kind={kind} />
                  <span className="tf-tokens">
                    {Array.from({ length: glm }, (_, i) => <i className="tf-tok" key={`g${i}`} />)}
                    {Array.from({ length: deepseek }, (_, i) => (
                      <i className="tf-tok tf-tok--alt" style={{ '--i': i } as CSSProperties} key={`d${i}`} />
                    ))}
                  </span>
                </div>
              ))}
              <div className="tf-legend cap-brand cap-brand--deepseek">
                <span><i className="tf-tok" /><Logo name="glm" />GLM-5.3</span>
                <span><i className="tf-tok tf-tok--alt" /><Logo name="deepseek" />DeepSeek-V4-Pro</span>
              </div>
            </div>

            <div className="cap-dc">
              <div className="cap-dc__head">
                <span className="arch-cell__label">Compute</span>
                <span className="cap-note">GPU-hours of every run</span>
              </div>
              <div className="mtr-runs">
                {COMPUTE_TENANTS.map(({ name, kind, vendor, label, link }) => (
                  <div className={`mtr-tenant cap-brand cap-brand--${vendor}`} key={name}>
                    <TenantName name={name} kind={kind} />
                    <div className="mtr-frame">
                      <div className="cap-domain">
                        <div className="cap-domain__label">
                          <Logo name={vendor} />
                          {label}
                          <span className="cap-muted">{link}</span>
                        </div>
                        <div className="cap-domain__body">
                          <div className="cap-nodes">
                            {Array.from({ length: NODES }, (_, node) => (
                              <span className="cap-node" style={{ '--i': node } as CSSProperties} key={node}>
                                {[0, 1, 2, 3].map(gpu => <span className="cap-gpu" key={gpu} />)}
                              </span>
                            ))}
                          </div>
                        </div>
                      </div>
                    </div>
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
