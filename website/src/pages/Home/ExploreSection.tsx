import { AlternatingDocBlock } from '../../components/AlternatingDocBlock';
import { HostedVisual } from '../../components/HostedVisual';
import { InferenceDiagram } from '../../components/InferenceDiagram';
import { TrainingDiagram } from '../../components/TrainingDiagram';
import { MeteringDiagram } from '../../components/MeteringDiagram';

// The main marketing content: a sequence of alternating documentation blocks.
export function ExploreSection() {
  return (
    <section className="docs-section explore-section" id="explore">
      <CapacityBlock />

      <InferenceBlock />

      <TrainingBlock />

      <MeteringBlock />
    </section>
  );
}

// One control plane for every data center: scheduling, and GPU and network health.
function CapacityBlock() {
  return (
    <AlternatingDocBlock
      visual={<HostedVisual name="dstack-capacity" />}
      title="Capacity management across data centers and clouds"
      imageFirst
      paragraphs={[
        "From one control plane, dstack manages capacity on any silicon across data centers, up to hundreds of thousands of GPUs, and provisions cloud GPUs on demand. On bare metal and VMs, it schedules runs itself, with no Kubernetes to install. On existing Kubernetes clusters, it runs on top, and the cluster's scheduler places the pods.",
        'Training and inference share the same fleet: queued runs start as capacity frees up, and dstack keeps new work off hosts with failing GPUs. GPU and network health are tracked alongside utilization, so operators can find a faulty GPU or a slow link and repair it while the rest of the fleet keeps working.',
      ]}
    />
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
