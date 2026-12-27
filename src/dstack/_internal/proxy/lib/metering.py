from abc import ABC, abstractmethod
from typing import Optional

from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.models import Service


class BaseProxyMeter(ABC):
    """
    Meters the requests to models and their tokens.

    `export_id` is the export that a request came through, `None` for a request
    to the project's own model. `model_name` is the model's name in the request,
    which for an imported model is its name in the exporter project.
    """

    @abstractmethod
    def add_request(
        self,
        caller: ProxyCaller,
        service: Service,
        export_id: Optional[str],
        model_name: str,
    ) -> None:
        """Counts a request of the caller that is about to be forwarded to the service."""
        pass

    @abstractmethod
    def add(
        self,
        caller: ProxyCaller,
        service: Service,
        export_id: Optional[str],
        model_name: str,
        input_tokens: int,
        cached_input_tokens: int,
        output_tokens: int,
    ) -> None:
        """
        Adds tokens newly counted for the caller's request to the service.
        `input_tokens` includes `cached_input_tokens`.
        """
        pass
