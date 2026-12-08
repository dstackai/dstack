from dstack._internal.core.errors import ServerClientError


class DirectOriginError(ServerClientError):
    pass


class DirectOriginsDisabled(DirectOriginError):
    def __init__(self, message: str = "Direct-Origin Endpoint Controller is disabled"):
        super().__init__(message)


class DirectOriginsRequirePostgres(DirectOriginError):
    def __init__(
        self,
        message: str = (
            "Direct-Origin requires PostgreSQL. "
            "Set DSTACK_DATABASE_URL to postgresql+asyncpg://... "
            "(see docker-compose.direct-origin-dev.yml)"
        ),
    ):
        super().__init__(message)


class DirectEndpointNotFound(DirectOriginError):
    def __init__(self, message: str = "Direct endpoint not found"):
        super().__init__(message)


class DirectGenerationMismatch(DirectOriginError):
    def __init__(self, message: str = "Direct endpoint generation mismatch"):
        super().__init__(message)


class DirectDnsQuotaExceeded(DirectOriginError):
    def __init__(self, message: str = "Direct-Origin DNS soft limit exceeded"):
        super().__init__(message)


class DirectHostAgentError(DirectOriginError):
    def __init__(self, message: str = "Host agent operation failed"):
        super().__init__(message)
