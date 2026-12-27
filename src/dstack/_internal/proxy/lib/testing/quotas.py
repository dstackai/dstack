from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.quotas import BaseProxyQuotas


class ProxyTestQuotas(BaseProxyQuotas):
    """Lets every request through."""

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
