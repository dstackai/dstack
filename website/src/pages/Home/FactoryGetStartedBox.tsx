import { ReactNode, useEffect, useState } from 'react';
import { Logo, LOGOS, Nodes } from '../../components/CapacityDiagram';

// The "Get started" box for dstack Factory: what the operator runs next to what tenants get. Every few
// seconds the fleet moves on to the next silicon and the exported models change with it (fleet names
// are examples); never for readers who ask for reduced motion. Hovering a row colours it, as in the
// landing diagrams.

type ModelLogo = keyof typeof LOGOS;

const STEPS: {
  vendor: 'nvidia' | 'amd' | 'tenstorrent' | 'custom';
  fleet: string;
  models: [ModelLogo, string][];
}[] = [
  { vendor: 'nvidia', fleet: 'gb200-fleet', models: [['glm', 'GLM-5.3'], ['deepseek', 'DeepSeek-V4-Flash']] },
  { vendor: 'amd', fleet: 'mi355x-fleet', models: [['qwen', 'Qwen3.8-27B'], ['kimi', 'Kimi K3']] },
  { vendor: 'tenstorrent', fleet: 'galaxy-fleet', models: [['deepseek', 'DeepSeek-V4-Pro'], ['qwen', 'Qwen3.5-397B-A17B']] },
  { vendor: 'custom', fleet: 'custom-fleet', models: [['kimi', 'Kimi K3'], ['glm', 'GLM-5.3']] },
];

const ROTATE_MS = 4000;
const NODES = 10;
// A tenant's metering: tokens first, then GPU-hours.
const TOKENS = 22;
const GPU_HOURS = 10;

function Row({ label, brand, children }: { label: string; brand?: string; children: ReactNode }) {
  return (
    <div className={brand ? `fgs__row cap-brand ${brand}` : 'fgs__row'}>
      <span>{label}</span>
      <div>{children}</div>
    </div>
  );
}

function Models({ models }: { models: [ModelLogo, string][] }) {
  return (
    <div className="fgs__inline">
      {models.map(([logo, name]) => (
        <span key={name}>
          <Logo name={logo} />
          {name}
        </span>
      ))}
    </div>
  );
}

export function FactoryGetStartedBox({ footer }: { footer?: ReactNode }) {
  const [step, setStep] = useState(0);
  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const timer = window.setInterval(() => setStep(s => (s + 1) % STEPS.length), ROTATE_MS);
    return () => window.clearInterval(timer);
  }, []);
  const { vendor, fleet, models } = STEPS[step];

  return (
    <div className="gs-box gs-box--split">
      <div className="gs-skybody">
        <div className="fgs">
          <div className="fgs__side">
            <div className="fgs__head">
              <b>Operator</b>
              <span>runs the data centers and models</span>
            </div>
            <Row label="Fleets" brand={vendor === 'custom' ? 'cap-brand--ink' : `cap-brand--${vendor}`}>
              <div className="fgs__inline">
                {vendor === 'custom' ? <span className="cap-muted">Custom</span> : <Logo name={vendor} />}
                <span className="fgs__code">{fleet}</span>
              </div>
              <div className="fgs__nodes"><Nodes count={NODES} /></div>
            </Row>
            <Row label="Presets" brand="cap-brand--ink"><Models models={models} /></Row>
            <Row label="Exports">
              <div className="fgs__pills">
                {['team-a', 'team-b', 'team-c'].map(team => <span className="fgs__pill" key={team}>{team}</span>)}
              </div>
            </Row>
            <Row label="Events">Across all projects</Row>
          </div>
          <div className="fgs__side">
            <div className="fgs__head">
              <b>Tenants</b>
              <span>each in its own project</span>
            </div>
            <Row label="Endpoint">One per tenant, serverless, with its own keys</Row>
            <Row label="Models" brand="cap-brand--ink"><Models models={models} /></Row>
            <Row label="Metered">
              <div className="fgs__sq">
                {Array.from({ length: TOKENS + GPU_HOURS }, (_, i) => <i key={i} className={i < TOKENS ? undefined : 'fgs__sq--gpu'} />)}
              </div>
              <div className="fgs__legend">
                <span><i />Tokens</span>
                <span><i className="fgs__sq--gpu" />GPU-hours</span>
              </div>
            </Row>
            <Row label="Billing">Per token or GPU-hour, from the tenant's balance</Row>
          </div>
        </div>
      </div>
      {footer != null && <div className="gs-boxfoot">{footer}</div>}
    </div>
  );
}
