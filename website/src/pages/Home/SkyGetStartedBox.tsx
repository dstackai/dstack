import { ReactNode } from 'react';
import { Logo, LOGOS, Nodes } from '../../components/CapacityDiagram';
import { gpuPrices } from './skyPricing';

// The "Get started" box for dstack Sky: the marketplace first (on-demand and spot GPUs from many clouds,
// with one billing), then the user's own clouds and clusters. Hovering a row or card colours it, as in
// the landing diagrams.

const MARKETPLACE_GPUS = gpuPrices.slice(0, 6);
type Cloud = { logo: keyof typeof LOGOS; name: string };
// Default marketplace clouds from dstack Sky's /api/backends/list_base_types.
const MARKETPLACE_CLOUDS: Cloud[] = [
  { logo: 'aws', name: 'AWS' },
  { logo: 'gcp', name: 'GCP' },
  { logo: 'nebius', name: 'Nebius' },
  { logo: 'lambda', name: 'Lambda' },
  { logo: 'runpod', name: 'Runpod' },
  { logo: 'verda', name: 'Verda' },
  { logo: 'massedcompute', name: 'MassedCompute' },
];
// Every cloud backend in the docs (concepts/backends.md), in its order there.
const OWN_CLOUDS: Cloud[] = [
  { logo: 'aws', name: 'AWS' },
  { logo: 'azure', name: 'Azure' },
  { logo: 'gcp', name: 'GCP' },
  { logo: 'lambda', name: 'Lambda' },
  { logo: 'nebius', name: 'Nebius' },
  { logo: 'crusoe', name: 'Crusoe' },
  { logo: 'verda', name: 'Verda' },
  { logo: 'amd', name: 'AMD Developer Cloud' },
  { logo: 'digitalocean', name: 'DigitalOcean' },
  { logo: 'hotaisle', name: 'Hot Aisle' },
  { logo: 'jarvislabs', name: 'JarvisLabs' },
  { logo: 'cloudrift', name: 'CloudRift' },
  { logo: 'massedcompute', name: 'MassedCompute' },
  { logo: 'vultr', name: 'Vultr' },
  { logo: 'seeweb', name: 'Seeweb' },
  { logo: 'oci', name: 'OCI' },
  { logo: 'daytona', name: 'Daytona' },
  { logo: 'lium', name: 'Lium' },
  { logo: 'runpod', name: 'Runpod' },
  { logo: 'vastai', name: 'Vast.ai' },
];
const CLUSTERS: { kind: string; logo: keyof typeof LOGOS }[] = [
  { kind: 'SSH fleets', logo: 'ssh' },
  { kind: 'Kubernetes', logo: 'kubernetes' },
];
const CLUSTER_NODES = 6;

export function SkyGetStartedBox({ footer }: { footer?: ReactNode }) {
  return (
    <div className="gs-box gs-box--split">
      <div className="gs-skybody">
        <div className="fgs sgs">
          <div className="fgs__side">
            <div className="fgs__head">
              <b>Marketplace</b>
              <span>on-demand and spot GPUs, one billing</span>
            </div>
            <div className="sgs__prices" role="table" aria-label="GPU prices in USD per GPU-hour">
              <div className="sgs__price sgs__price--head" role="row">
                <span role="columnheader">GPU</span>
                <span role="columnheader">On-demand</span>
                <span role="columnheader">Spot</span>
              </div>
              {MARKETPLACE_GPUS.map(gpu => (
                <div
                  className={`sgs__price cap-brand cap-brand--${gpu.name.startsWith('MI') ? 'amd' : 'nvidia'}`}
                  role="row"
                  key={`${gpu.name} ${gpu.memory}`}
                >
                  <span role="rowheader" className="fgs__inline">
                    <span>
                      <Logo name={gpu.name.startsWith('MI') ? 'amd' : 'nvidia'} />
                      {gpu.name}
                      <span className="cap-muted sgs__mem">{gpu.memory}</span>
                    </span>
                  </span>
                  <span role="cell">{gpu.onDemand}</span>
                  <span role="cell">{gpu.spot ?? '—'}</span>
                </div>
              ))}
            </div>
            <div className="sgs__clouds">
              {MARKETPLACE_CLOUDS.map(cloud => <Logo name={cloud.logo} label={cloud.name} key={cloud.name} />)}
            </div>
          </div>
          <div className="fgs__side">
            <div className="fgs__head">
              <b>Bring your own compute</b>
            </div>
            <div className="sgs__group">
              <span className="sgs__sub">Connect your own cloud accounts</span>
              <div className="sgs__own">
                {OWN_CLOUDS.map(cloud => <Logo name={cloud.logo} label={cloud.name} key={cloud.name} />)}
              </div>
            </div>
            <div className="sgs__group">
              <span className="sgs__sub">Bring your own clusters, rented or owned</span>
              <div className="sgs__dcs">
                {CLUSTERS.map(cluster => (
                  <div className="sgs__dc cap-brand cap-brand--ink" key={cluster.kind}>
                    <span className="sgs__dc-kind">
                      <Logo name={cluster.logo} />
                      {cluster.kind}
                    </span>
                    <div className="sgs__nodes"><Nodes count={CLUSTER_NODES} /></div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      </div>
      {footer != null && <div className="gs-boxfoot">{footer}</div>}
    </div>
  );
}
