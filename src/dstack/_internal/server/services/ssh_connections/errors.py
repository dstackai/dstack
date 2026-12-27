from dstack._internal.core.errors import DstackError


class PeerConnectionError(DstackError):
    """
    The peer behind an SSH connection could not be reached: the SSH connection could not be
    established or broke, or the request did not get through. The counterpart of errors
    reported by the peer itself (e.g. the shim's or the runner's `*ResponseError` families):
    nothing is known about the peer's state, and retrying may help.
    """
