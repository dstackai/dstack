"""
Reusable SSH master connections with forwarded ports.

The package is generic: it knows nothing about instances, jobs, or dstack's SSH topology.
What to connect to is described by `SSHConnectionSpec`s built elsewhere
(see `dstack._internal.server.services.ssh_targets`).
"""
