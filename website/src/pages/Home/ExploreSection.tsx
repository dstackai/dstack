import { AlternatingDocBlock } from '../../components/AlternatingDocBlock';
import { ArchitectureDiagram } from '../../components/ArchitectureDiagram';
import { CapacityDiagram } from '../../components/CapacityDiagram';
import { TokenFactoryDiagram } from '../../components/TokenFactoryDiagram';
import { InferenceDiagram } from '../../components/InferenceDiagram';
import { TrainingDiagram } from '../../components/TrainingDiagram';
import { MeteringDiagram } from '../../components/MeteringDiagram';

// The main marketing content: a sequence of alternating documentation blocks.
export function ExploreSection() {
  return (
    <section className="docs-section explore-section" id="explore">
      <AlternatingDocBlock
        visual={<ArchitectureDiagram />}
        title={
          <>
            The orchestration stack
            <br />
            for heterogeneous AI compute
          </>
        }
        imageFirst
        paragraphs={[
          'dstack supports any silicon, including NVIDIA, AMD, Tenstorrent and Google TPU, behind the same interface.',
          'It manages capacity on owned and rented GPUs alike, whether over Kubernetes, on bare-metal servers or on VMs.',
        ]}
      />

      <TokenFactoryBlock />

      <ControlPlaneBlock />

      <InferenceBlock />

      <TrainingBlock />

      <MeteringBlock />
    </section>
  );
}

// Frontier models from day 0: presets, and production-grade inference on the operator's own GPUs.
function InferenceBlock() {
  return (
    <AlternatingDocBlock
      visual={<InferenceDiagram />}
      title="Frontier models, day 0"
      paragraphs={[
        "dstack provides a registry of presets for frontier open models, and an agent-based toolkit that optimizes any model for the operator's hardware and workload.",
        'Services add cache-aware routing, prefill-decode disaggregation and multi-node inference, with autoscaling, rolling updates and fault recovery, on any open-source engine and router.',
      ]}
    />
  );
}

// Multi-node training and fine-tuning, with any training stack on any silicon.
function TrainingBlock() {
  return (
    <AlternatingDocBlock
      visual={<TrainingDiagram />}
      title="Training and fine-tuning"
      imageFirst
      paragraphs={[
        'dstack streamlines multi-node training and fine-tuning, handling fault recovery, proactive GPU health monitoring, efficient GPU utilization and queueing, with any training stack on any silicon.',
        "Every node gets its rank and its peers' addresses, so PyTorch, Ray, Megatron-LM and Primus start with their own launchers. TRL and Axolotl fine-tune the same way, and Miles runs RL with rollouts and sandboxes in one run.",
      ]}
    />
  );
}

// dstack Factory: tokens and GPU-hours metered per tenant, quotas and billing.
function MeteringBlock() {
  return (
    <AlternatingDocBlock
      visual={<MeteringDiagram />}
      title="Metering, quotas, and billing"
      paragraphs={[
        "dstack Factory serves the operator's models and fleets to many tenants, meters each tenant's tokens and GPU-hours, enforces its quotas and automates billing.",
        'Each tenant gets its own project, members, endpoint and keys. Models are serverless for tenants, and the operator deploys each model once for all of them.',
      ]}
    />
  );
}

function ControlPlaneBlock() {
  return (
    <AlternatingDocBlock
      visual={<CapacityDiagram />}
      title="One control plane across data centers and GPU clouds"
      imageFirst
      paragraphs={[
        'dstack supports any type of cluster, bare metal, VMs or Kubernetes, owned or rented, with one control plane and observability across any number of data centers.',
        'It scales out to hundreds of thousands of GPUs and also provisions cloud GPUs.',
      ]}
    />
  );
}

// From raw capacity to billable tokens: the token factory diagram.
function TokenFactoryBlock() {
  return (
    <AlternatingDocBlock
      visual={<TokenFactoryDiagram />}
      title="From raw GPU capacity to billable tokens"
      paragraphs={[
        'dstack offers the open inference stack for operators of GPU data centers and inference providers to go from raw capacity to billable tokens, maximizing tokens per megawatt.',
        'Serve tokens internally, metered per team, or sell them as serverless endpoints, billed per customer.',
      ]}
    />
  );
}
