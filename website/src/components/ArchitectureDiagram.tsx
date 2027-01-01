import { asset } from '../asset';
import { docsUrl } from '../routes';

// Layered "AI factory" architecture diagram, rebuilt as HTML/CSS (replaces the previous
// static SVG). Logos are recolored to the current text color via CSS masking (see .arch-logo in
// styles.css) so they read monochrome and flip with the light/dark theme. Per-logo size/aspect
// lives in CSS (.arch-logo--<key>); only the mask image URL is set inline, since it must carry
// the runtime base path (asset()).
//
// NOTE: This component is the SOURCE for the static SVG pair published in
// https://github.com/dstackai/static-assets (static-assets/images/dstack-architecture-diagram-v13*.svg,
// served via https://dstack.ai/static-assets/static-assets/images/) and embedded by the docs
// index ("How does it work?") and the README. If you change this component (markup, logos, or
// sizing), regenerate the SVGs from it as the next -vN pair and point the docs index and the README at it.
// The landing page itself no longer shows it.

type Logo = { key: string; label: string; src?: string; initials?: string };

const logoSrc = (file: string) => asset(`/static/logos/${file}`);

const MODELS: Logo[] = [
  { key: 'glm', label: 'GLM', src: logoSrc('glm.svg') },
  { key: 'deepseek', label: 'DeepSeek', src: logoSrc('deepseek.svg') },
  { key: 'qwen', label: 'Qwen', src: logoSrc('qwen.svg') },
  { key: 'kimi', label: 'Kimi', src: logoSrc('kimi.svg') },
];

// What the orchestration layer gives, named by value; each links to the concept behind it.
const ORCHESTRATION = [
  { label: 'Capacity management', href: docsUrl('concepts/fleets/') },
  { label: 'Inference', href: docsUrl('concepts/services/') },
  { label: 'Optimization', href: docsUrl('concepts/presets/') },
  { label: 'Training', href: docsUrl('concepts/tasks/') },
  { label: 'Multi-tenancy', href: docsUrl('concepts/projects/') },
];

const PLATFORMS = [
  { label: 'VMs', href: docsUrl('concepts/fleets/#ssh-fleets') },
  { label: 'Bare-metal', href: docsUrl('concepts/fleets/#ssh-fleets') },
  { label: 'K8S', href: docsUrl('concepts/backends/#kubernetes') },
  { label: 'Slurm', href: docsUrl('concepts/backends/#slurm') },
];

const CLOUDS: Logo[] = [
  { key: 'nebius', label: 'Nebius', src: logoSrc('nebius.svg') },
  { key: 'crusoe', label: 'Crusoe', src: logoSrc('crusoe.svg') },
  { key: 'runpod', label: 'Runpod', src: logoSrc('runpod.svg') },
  { key: 'aws', label: 'AWS', src: logoSrc('aws.svg') },
];

const HARDWARE: Logo[] = [
  { key: 'nvidia', label: 'NVIDIA', src: logoSrc('nvidia.svg') },
  { key: 'amd', label: 'AMD', src: logoSrc('amd.webp') },
  { key: 'tenstorrent', label: 'Tenstorrent', src: logoSrc('tenstorrent.svg') },
  { key: 'tpu', label: 'Google TPU', src: logoSrc('gcp.svg') }, // TPU shares the GCP mark
];

function LogoMark({ logo }: { logo: Logo }) {
  if (logo.src) {
    return (
      <span
        className={`arch-logo arch-logo--${logo.key}`}
        role="img"
        aria-label={logo.label}
        style={{ WebkitMaskImage: `url(${logo.src})`, maskImage: `url(${logo.src})` }}
      />
    );
  }
  return (
    <span className={`arch-logo arch-logo--placeholder arch-logo--${logo.key}`} role="img" aria-label={logo.label}>
      {logo.initials}
    </span>
  );
}

function LogoRow({ logos }: { logos: Logo[] }) {
  return (
    <span className="arch-logos">
      {logos.map(logo => (
        <LogoMark key={logo.key} logo={logo} />
      ))}
    </span>
  );
}

export function ArchitectureDiagram() {
  return (
    <div className="arch-diagram-wrap">
      <div className="arch-diagram" role="group" aria-label="AI factory: the dstack orchestration layer (capacity management, inference, optimization, training, multi-tenancy) between any model served as tokens on top, and any cloud, VMs, bare-metal, Kubernetes, Slurm, and silicon below.">
        <div className="arch-diagram__title">AI factory</div>

        <div className="arch-body">
          {/* Top: what the factory produces. */}
          <div className="arch-cell arch-cell--tokens">
            <span className="arch-cell__label">Any model, served as tokens</span>
            <LogoRow logos={MODELS} />
          </div>

          {/* The orchestration layer and the infrastructure it runs on. */}
          <div className="arch-orchestration">
            <div className="arch-orchestration__title">dstack orchestration</div>
            <div className="arch-orchestration__cells">
              {ORCHESTRATION.map(({ label, href }) => (
                <a className="arch-subcell arch-link" href={href} key={label}>
                  {label}
                </a>
              ))}
            </div>
          </div>

          <div className="arch-row arch-row--compute">
            <a
              className="arch-cell arch-cell--cloud arch-link"
              href={docsUrl('concepts/backends/#vm-based')}
              aria-label="Any cloud"
            >
              <span className="arch-cell__label">Any cloud</span>
              <LogoRow logos={CLOUDS} />
            </a>
            {PLATFORMS.map(({ label, href }) => (
              <a className="arch-cell arch-cell--platform arch-link" href={href} key={label}>
                <span className="arch-cell__label">{label}</span>
              </a>
            ))}
          </div>
        </div>

        <div className="arch-silicon">
          <span className="arch-silicon__text">
            <span className="arch-cell__label">Any silicon</span>
            <span className="arch-silicon__note">NVIDIA, AMD, Tenstorrent, Google TPU and new accelerators</span>
          </span>
          <LogoRow logos={HARDWARE} />
        </div>
      </div>
    </div>
  );
}
