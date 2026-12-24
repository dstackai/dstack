import re
import urllib.parse
from dataclasses import dataclass
from typing import Dict, List, Optional

from dstack._internal.core.models.runs import AppSpec
from dstack._internal.utils.common import concat_url_path


@dataclass(frozen=True)
class URLTarget:
    """Where the client reaches a job's port: a local forward or the service URL."""

    hostname: str
    port: int
    secure: bool = False
    path_prefix: str = ""


class URLReplacer:
    def __init__(
        self,
        app_specs: List[AppSpec],
        targets: Dict[int, URLTarget],
        ip_address: Optional[str] = None,
    ):
        """
        Args:
            targets: Job's port to where the client reaches it.
            ip_address: Job's IP address. URLs with it are replaced as well as localhost URLs.
        """
        self.app_specs = {app_spec.port: app_spec for app_spec in app_specs}
        self.targets = targets

        hosts = ["localhost", "0.0.0.0", "127.0.0.1"]
        if ip_address and ip_address not in hosts:
            hosts.append(ip_address)
        hosts_re = "|".join(hosts)
        self._url_re = re.compile(
            rf"http://(?:{hosts_re}):(\d+)\b([-a-zA-Z0-9()@:%_\+.~#?&//=]*)".encode()
        )

    def _replace_url(self, match: re.Match) -> bytes:
        remote_port = int(match.group(1))
        target = self.targets.get(remote_port)
        if target is None:
            return match.group(0)
        omit_port = (not target.secure and target.port == 80) or (
            target.secure and target.port == 443
        )

        app_spec = self.app_specs.get(remote_port)
        url = urllib.parse.urlparse(match.group(0))
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if app_spec and app_spec.url_query_params is not None:
            qs.update({k.encode(): v.encode() for k, v in app_spec.url_query_params.items()})
        path = url.path
        path_prefix = target.path_prefix.encode()
        if not path.startswith(path_prefix.removesuffix(b"/")):
            path = concat_url_path(path_prefix, path)

        url = url._replace(
            scheme=("https" if target.secure else "http").encode(),
            netloc=(target.hostname if omit_port else f"{target.hostname}:{target.port}").encode(),
            path=path,
            query=urllib.parse.urlencode(qs).encode(),
        )
        return url.geturl()

    def __call__(self, entry: bytes) -> bytes:
        return self._url_re.sub(self._replace_url, entry)
