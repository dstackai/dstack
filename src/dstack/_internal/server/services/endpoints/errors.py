from dstack._internal.core.errors import ServerClientError


class EndpointError(ServerClientError):
    pass


class GenerationMismatch(EndpointError):
    def __init__(self, message: str = "Endpoint generation mismatch"):
        super().__init__(message)


class EndpointNotReusable(EndpointError):
    def __init__(self, message: str = "Endpoint is not in a reusable state"):
        super().__init__(message)


class ReservationExpired(EndpointError):
    def __init__(self, message: str = "Endpoint reservation expired"):
        super().__init__(message)


class EndpointNotFound(EndpointError):
    def __init__(self, message: str = "Endpoint not found"):
        super().__init__(message)


class UntrustedTarget(EndpointError):
    def __init__(self, message: str = "Target must be resolved from trusted dstack ids"):
        super().__init__(message)


class EndpointsDisabled(EndpointError):
    def __init__(self, message: str = "Endpoint Controller is disabled"):
        super().__init__(message)
