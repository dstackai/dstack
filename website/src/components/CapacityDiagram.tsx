import { CSSProperties, useEffect, useState } from 'react';
import { asset } from '../asset';

// Parts that the diagrams below share: marks, and scale-up domains of GPUs (an NVIDIA NVLink or AMD UALink domain
// of 18 four-GPU nodes, or a Tenstorrent Galaxy of 32 chips in an Ethernet mesh). Their styles are .cap-* in
// styles.css, in cqw of .cap-diagram-wrap. The capacity picture of the landing page itself is a HostedVisual.

// Marks drawn as masks in the text colour; on hover they take their brand colour (--logo-brand).
export const LOGOS = {
  nvidia: { file: 'nvidia.svg', brand: '#76b900' },
  amd: { file: 'amd-symbol.svg', brand: 'currentColor' },
  tenstorrent: { file: 'tenstorrent.svg', brand: '#3eb7de' },
  glm: { file: 'glm.svg', brand: 'currentColor' },
  deepseek: { file: 'deepseek.svg', brand: '#536dfe' },
  qwen: { file: 'qwen.svg', brand: 'currentColor' },
  kimi: { file: 'kimi.svg', brand: 'currentColor' },
  aws: { file: 'aws.svg', brand: 'currentColor' },
  gcp: { file: 'gcp.svg', brand: 'currentColor' },
  nebius: { file: 'nebius.svg', brand: 'currentColor' },
  lambda: { file: 'lambda.svg', brand: 'currentColor' },
  runpod: { file: 'runpod.svg', brand: 'currentColor' },
  verda: { file: 'verda.svg', brand: 'currentColor' },
  azure: { file: 'azure.svg', brand: 'currentColor' },
  oci: { file: 'oci.svg', brand: 'currentColor' },
  crusoe: { file: 'crusoe.svg', brand: 'currentColor' },
  digitalocean: { file: 'digitalocean.svg', brand: 'currentColor' },
  hotaisle: { file: 'hotaisle.svg', brand: 'currentColor' },
  jarvislabs: { file: 'jarvislabs.png', brand: 'currentColor' },
  cloudrift: { file: 'cloudrift.png', brand: 'currentColor' },
  massedcompute: { file: 'massedcompute.png', brand: 'currentColor' },
  vultr: { file: 'vultr.svg', brand: 'currentColor' },
  seeweb: { file: 'seeweb.png', brand: 'currentColor' },
  daytona: { file: 'daytona.png', brand: 'currentColor' },
  lium: { file: 'lium.svg', brand: 'currentColor' },
  vastai: { file: 'vastai.svg', brand: 'currentColor' },
  ssh: { file: 'ssh.svg', brand: 'currentColor' },
  kubernetes: { file: 'kubernetes.svg', brand: '#326ce5' },
};

// label names the mark for screen readers and on hover, where no text next to it does.
export function Logo({ name, label }: { name: keyof typeof LOGOS; label?: string }) {
  const { file, brand } = LOGOS[name];
  const src = `url(${asset(`/static/logos/${file}`)})`;
  return (
    <span
      className={`cap-logo cap-logo--${name}`}
      style={{ WebkitMaskImage: src, maskImage: src, '--logo-brand': brand } as CSSProperties}
      {...(label ? { role: 'img', 'aria-label': label, title: label } : {})}
    />
  );
}

// The vendors a domain rotates through, in order.
export const VENDORS = ['nvidia', 'amd', 'tenstorrent'] as const;
export type Vendor = (typeof VENDORS)[number];

export const VENDOR_LABELS: Record<Vendor, string> = { nvidia: 'NVIDIA', amd: 'AMD', tenstorrent: 'Tenstorrent' };
const VENDOR_LINKS: Record<Vendor, string> = { nvidia: 'NVLink', amd: 'UALink', tenstorrent: 'Galaxy' };

const ROTATE_MS = 4000;

// Maps a domain's first vendor to its vendor now, moving one vendor on every few seconds; never moves
// for readers who ask for reduced motion.
export function useVendorRotation(): (vendor: Vendor) => Vendor {
  const [step, setStep] = useState(0);
  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const timer = window.setInterval(() => setStep(s => (s + 1) % VENDORS.length), ROTATE_MS);
    return () => window.clearInterval(timer);
  }, []);
  return vendor => VENDORS[(VENDORS.indexOf(vendor) + step) % VENDORS.length];
}

// A GB200 NVL72 or AMD Helios rack: 18 nodes of four GPUs. A Tenstorrent Galaxy: 32 chips, 4×8.
const NODES_PER_DOMAIN = 18;
const GALAXY_CHIPS = 32;

// count nodes of four GPUs each; --i staggers the hover light-up node by node.
export function Nodes({ count, failedNode }: { count: number; failedNode?: number }) {
  return (
    <>
      {Array.from({ length: count }, (_, node) => (
        <span
          className={`cap-node${node === failedNode ? ' cap-node--failed' : ''}`}
          style={{ '--i': node } as CSSProperties}
          key={node}
        >
          {[0, 1, 2, 3].map(gpu => (
            <span className={`cap-gpu${node === failedNode && gpu === 1 ? ' cap-gpu--failed' : ''}`} key={gpu} />
          ))}
        </span>
      ))}
    </>
  );
}

export function Domain({ vendor, failedNode }: { vendor: Vendor; failedNode?: number }) {
  return (
    <div className="cap-deck">
      {/* Two more domains behind this one: a data center holds several. */}
      <span className="cap-deck__card" />
      <span className="cap-deck__card" />
      <div className="cap-domain">
        <div className="cap-domain__label">
          <Logo name={vendor} />
          {VENDOR_LABELS[vendor]}
          <span className="cap-muted">{VENDOR_LINKS[vendor]}</span>
        </div>
        <div className="cap-domain__body">
          {/* A Galaxy is drawn over the node grid, which stays (hidden) to keep the domain's size. */}
          <div className={`cap-nodes${vendor === 'tenstorrent' ? ' cap-nodes--sizer' : ''}`}>
            <Nodes count={NODES_PER_DOMAIN} failedNode={failedNode} />
          </div>
          {vendor === 'tenstorrent' && (
            <div className="cap-mesh">
              {Array.from({ length: GALAXY_CHIPS }, (_, chip) => (
                <span
                  className={`cap-chip${chip === failedNode ? ' cap-chip--failed' : ''}`}
                  style={{ '--i': chip } as CSSProperties}
                  key={chip}
                />
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
