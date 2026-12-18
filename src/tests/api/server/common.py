from dataclasses import dataclass, field
from typing import Any, Optional, Union

import httpx2


@dataclass
class RequestRecorder:
    payload: Any
    last_path: Optional[str] = None
    last_body: Optional[Union[str, bytes]] = None
    last_kwargs: dict[str, Any] = field(default_factory=dict)

    def __call__(
        self,
        path: str,
        body: Optional[Union[str, bytes]] = None,
        raise_for_status: bool = True,
        method: str = "POST",
        stream: bool = False,
        **kwargs,
    ) -> httpx2.Response:
        self.last_path = path
        self.last_body = body
        self.last_kwargs = kwargs
        return httpx2.Response(200, json=self.payload)
