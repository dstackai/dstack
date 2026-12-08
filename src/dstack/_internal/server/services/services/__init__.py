"""
Application logic related to `type: service` runs.
"""

from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import (
    GatewayError,
    ResourceNotExistsError,
    ServerClientError,
)
from dstack._internal.core.models.configurations import (
    SERVICE_HTTPS_DEFAULT,
    EntityReference,
    ServiceConfiguration,
)
from dstack._internal.core.models.gateways import GatewayConfiguration, GatewayStatus
from dstack._internal.core.models.runs import RunSpec, ServiceModelSpec, ServiceSpec
from dstack._internal.core.models.services import OpenAIChatModel
from dstack._internal.core.services.gateways import is_tls_terminated_at_load_balancer
from dstack._internal.server import settings
from dstack._internal.server.models import GatewayModel, RunModel
from dstack._internal.server.services import events
from dstack._internal.server.services.gateways import (
    get_gateway_configuration,
    get_gateway_replica_models,
    get_project_default_gateway_model,
    get_project_gateway_model_by_reference,
)
from dstack._internal.server.services.gateways.client import get_gateway_endpoint_domain
from dstack._internal.server.services.services.options import get_service_options
from dstack._internal.utils.common import interpolate_gateway_domain
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def assign_service(
    session: AsyncSession,
    run_model: RunModel,
    run_spec: RunSpec,
    is_new_service_submission: bool,
) -> None:
    assert isinstance(run_spec.configuration, ServiceConfiguration)

    if isinstance(run_spec.configuration.gateway, EntityReference) or isinstance(
        run_spec.configuration.gateway, str
    ):
        gateway_reference = EntityReference.parse(run_spec.configuration.gateway)
        gateway = await get_project_gateway_model_by_reference(
            session=session,
            project=run_model.project,
            ref=gateway_reference,
            load_gateway_replica=True,
            load_backend_type=True,
        )
        if gateway is None:
            raise ResourceNotExistsError(
                f"Gateway {gateway_reference.format()} does not exist"
                f" in project {run_model.project.name}"
            )
        if gateway.to_be_deleted:
            raise ResourceNotExistsError(
                f"Gateway {gateway_reference.format()} was marked for deletion"
            )
    elif run_spec.configuration.gateway == False:
        gateway = None
    else:
        gateway = await get_project_default_gateway_model(
            session=session,
            project=run_model.project,
            load_gateway_replica=True,
            load_backend_type=True,
        )
        if gateway is None and run_spec.configuration.gateway == True:
            raise ResourceNotExistsError(
                "The service requires a gateway, but there is no default gateway in the project"
            )

    if (
        not is_new_service_submission
        and (gateway.id if gateway is not None else None) == run_model.gateway_id
    ):
        return

    if gateway is not None:
        service_spec = await _assign_service_to_gateway(session, run_model, run_spec, gateway)
        run_model.gateway = gateway
        # For faster registration
        for replica_model in get_gateway_replica_models(gateway):
            replica_model.skip_min_processing_interval = True
    elif not settings.FORBID_SERVICES_WITHOUT_GATEWAY:
        service_spec = _assign_service_to_in_server_proxy(session, run_model, run_spec)
        run_model.gateway = None
    else:
        raise ResourceNotExistsError(
            "This dstack-server installation forbids services without a gateway."
            " Please configure a gateway."
        )
    if settings.ENDPOINTS_ENABLED:
        from dstack._internal.server.services.endpoints.hooks import allocate_for_service_submit

        service_spec = await allocate_for_service_submit(
            session, run_model, run_spec.configuration, service_spec
        )
    if settings.DIRECT_ORIGINS_ENABLED:
        from dstack._internal.server.services.direct_endpoints.hooks import (
            allocate_for_service_submit as allocate_direct_for_service_submit,
        )
        from dstack._internal.server.services.direct_endpoints.hooks import (
            direct_endpoints_active,
        )

        if direct_endpoints_active(run_spec.configuration):
            # Direct-Origin owns the public URL; native gateway is not the data plane.
            service_spec = await allocate_direct_for_service_submit(
                session, run_model, run_spec.configuration, service_spec
            )
    run_model.service_spec = service_spec.model_dump_json()


async def _assign_service_to_gateway(
    session: AsyncSession, run_model: RunModel, run_spec: RunSpec, gateway: GatewayModel
) -> ServiceSpec:
    assert run_spec.configuration.type == "service"

    if not get_gateway_replica_models(gateway):
        raise ServerClientError("Gateway has no instance associated with it")

    if gateway.status != GatewayStatus.RUNNING:
        raise ServerClientError("Gateway status is not running")

    if gateway.forbid_new_services:
        raise ServerClientError("Gateway does not accept new services")

    gateway_configuration = get_gateway_configuration(gateway)

    show_service_https = _should_show_service_https(run_spec, gateway_configuration)
    service_protocol = "https" if show_service_https else "http"

    if not show_service_https and is_tls_terminated_at_load_balancer(
        gateway_configuration.certificate
    ):
        # SSL termination is done globally at load balancer so cannot runs only some services via http.
        raise ServerClientError(
            "Cannot run HTTP service on gateway with load balancer certificates configured"
        )

    if show_service_https and gateway_configuration.certificate is None:
        raise ServerClientError(
            "Cannot run HTTPS service on gateway with no SSL certificates configured"
        )

    wildcard_domain = gateway.wildcard_domain.lstrip("*.") if gateway.wildcard_domain else None
    if wildcard_domain is None:
        raise ServerClientError("Domain is required for gateway")
    wildcard_domain = interpolate_gateway_domain(
        domain=wildcard_domain,
        run_project_name=run_model.project.name,
        exception_type=GatewayError,
    )
    service_domain = f"{run_model.run_name}.{wildcard_domain}"
    if service_domain == get_gateway_endpoint_domain(service_domain):
        raise ServerClientError(
            f"Domain name {service_domain!r} is taken by the gateway's model endpoint."
            " Please use a different run name"
        )
    service_url = f"{service_protocol}://{service_domain}"
    model_url = get_gateway_endpoint_url(
        service_url=service_url,
        configuration=gateway_configuration,
        project_name=run_model.project.name,
    )
    service_spec = _get_service_spec(
        configuration=run_spec.configuration,
        service_url=service_url,
        model_url=model_url,
    )
    events.emit(
        session,
        "Service assigned to gateway",
        actor=events.SystemActor(),
        targets=[events.Target.from_model(run_model), events.Target.from_model(gateway)],
    )
    return service_spec


def _assign_service_to_in_server_proxy(
    session: AsyncSession, run_model: RunModel, run_spec: RunSpec
) -> ServiceSpec:
    assert run_spec.configuration.type == "service"
    if run_spec.configuration.https not in (
        None,
        "auto",
        True,  # Default set by pre-0.20.12 clients. TODO(0.21.0?): forbid True too.
    ):
        raise ServerClientError(
            f"Setting `https: {run_spec.configuration.https}` is not allowed without a gateway."
            " Please configure a gateway or remove the `https` property from the service configuration"
        )
    # Check if any group has autoscaling (min != max)
    has_autoscaling = any(
        group.replicas.min != group.replicas.max for group in run_spec.configuration.replica_groups
    )
    if has_autoscaling:
        raise ServerClientError(
            "Auto-scaling is not supported when running services without a gateway."
            " Please configure a gateway or set `replicas` to a fixed value in the service configuration"
        )
    if run_spec.configuration.rate_limits:
        raise ServerClientError(
            "Rate limits are not supported when running services without a gateway."
            " Please configure a gateway or remove `rate_limits` from the service configuration"
        )
    service_url = f"/proxy/services/{run_model.project.name}/{run_model.run_name}/"
    if isinstance(run_spec.configuration.model, OpenAIChatModel):
        model_url = service_url.rstrip("/") + run_spec.configuration.model.prefix
    else:
        model_url = f"/proxy/models/{run_model.project.name}/"
    events.emit(
        session,
        "Service assigned to run without a gateway",
        actor=events.SystemActor(),
        targets=[events.Target.from_model(run_model)],
    )
    return _get_service_spec(
        configuration=run_spec.configuration,
        service_url=service_url,
        model_url=model_url,
    )


def _get_service_spec(
    configuration: ServiceConfiguration, service_url: str, model_url: str
) -> ServiceSpec:
    service_spec = ServiceSpec(url=service_url)
    if configuration.model is not None:
        service_spec.model = ServiceModelSpec(
            name=configuration.model.name,
            base_url=model_url,
            type=configuration.model.type,
        )
        service_spec.options = get_service_options(configuration)
    return service_spec


def get_gateway_endpoint_url(
    service_url: str, configuration: GatewayConfiguration, project_name: str
) -> str:
    """
    Returns the URL where the project accesses models
    on the gateway that publishes the service at `service_url`.
    """
    service_domain = urlparse(service_url).hostname
    assert service_domain is not None
    protocol = "https" if configuration.certificate is not None else "http"
    return f"{protocol}://{get_gateway_endpoint_domain(service_domain)}/{project_name}"


def should_configure_service_https_on_gateway_replica(
    run_spec: RunSpec, configuration: GatewayConfiguration
) -> bool:
    """
    Returns `True` if the gateway replica needs to serve the service with HTTPS.
    May be `False` for HTTPS services, e.g. SSL termination is done on a load balancer.
    """
    assert run_spec.configuration.type == "service"
    https = run_spec.configuration.https
    if https is None:
        https = SERVICE_HTTPS_DEFAULT
    if https == "auto":
        if configuration.certificate is None:
            return False
        if is_tls_terminated_at_load_balancer(configuration.certificate):
            return False
        return True
    if not https:
        return False
    if is_tls_terminated_at_load_balancer(configuration.certificate):
        return False
    return True


def should_configure_gateway_endpoint_https_on_gateway_replica(
    configuration: GatewayConfiguration,
) -> bool:
    return (
        configuration.certificate is not None and configuration.certificate.type == "lets-encrypt"
    )


def _should_show_service_https(run_spec: RunSpec, configuration: GatewayConfiguration) -> bool:
    """
    Returns `True` if the service needs to be accessed via https://.
    """
    assert run_spec.configuration.type == "service"
    https = run_spec.configuration.https
    if https is None:
        https = SERVICE_HTTPS_DEFAULT
    if https == "auto":
        if configuration.certificate is None:
            return False
        return True
    return https
