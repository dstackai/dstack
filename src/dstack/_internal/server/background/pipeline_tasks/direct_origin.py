"""Direct-Origin background pipelines.

P0 registers these as named scheduled ticks (see scheduled_tasks/direct_endpoints.py)
because `direct_endpoints` rows do not yet carry pipeline lock columns. The class
names match Design.md / LLD so call sites and ops docs stay aligned with
PipelineManager-style naming.
"""

from dstack._internal.server.background.scheduled_tasks.direct_endpoints import (
    process_direct_origin_health,
    process_direct_origin_reconcile,
    process_direct_origin_recovery,
)

# Aliases used by ops / docs
DirectOriginHealthPipeline = process_direct_origin_health
DirectOriginReconcilePipeline = process_direct_origin_reconcile
DirectOriginRecoveryPipeline = process_direct_origin_recovery

__all__ = [
    "DirectOriginHealthPipeline",
    "DirectOriginReconcilePipeline",
    "DirectOriginRecoveryPipeline",
]
