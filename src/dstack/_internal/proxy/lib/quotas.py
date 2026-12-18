from abc import ABC, abstractmethod

from dstack._internal.proxy.lib.auth import ProxyCaller


class BaseProxyQuotas(ABC):
    """
    Checks requests to imported models before they are forwarded
    and counts them against the quotas of the importer project.
    """

    @abstractmethod
    def check_request(
        self,
        caller: ProxyCaller,
        export_id: str,
        model_name: str,
        stream: bool,
        n: int,
    ) -> None:
        """
        Raises `ProxyError` if the caller's request to the model that the caller's project
        imports through the export cannot be forwarded. Otherwise counts the request
        against the project's quotas.
        `model_name` is the model's name in the exporter project.
        `stream` and `n` are the ones of the request.
        """
        pass

    @abstractmethod
    def add_tokens(
        self,
        caller: ProxyCaller,
        export_id: str,
        model_name: str,
        tokens: int,
    ) -> None:
        """
        Counts tokens newly counted for the caller's request to the imported model
        against the quotas of the caller's project.
        `tokens` are input tokens, cached ones included, plus output tokens.
        """
        pass
