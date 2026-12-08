from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.server.models import DirectEndpointAuditEventModel


async def record_audit(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    event_type: str,
    message: str,
    endpoint_id: Optional[uuid.UUID] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    session.add(
        DirectEndpointAuditEventModel(
            project_id=project_id,
            endpoint_id=endpoint_id,
            event_type=event_type,
            message=message,
            details_json=json.dumps(details or {}),
        )
    )
