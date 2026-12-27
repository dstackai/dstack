from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.quotas import BaseProxyQuotas


class ServerProxyQuotas(BaseProxyQuotas):
    """Lets every request through: the in-server proxy serves only a project's own models."""

    def check_request(
        self,
        caller: ProxyCaller,
        export_id: str,
        model_name: str,
        stream: bool,
        n: int,
    ) -> None:
        pass

    def add_tokens(
        self,
        caller: ProxyCaller,
        export_id: str,
        model_name: str,
        tokens: int,
    ) -> None:
        pass
