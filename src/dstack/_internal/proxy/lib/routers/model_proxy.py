import asyncio
import math
from typing import Annotated, Any, AsyncIterator, Callable, Coroutine, Mapping, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError

from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.deps import (
    MAX_LARGE_REQUEST_SLOTS,
    LargeRequestSlots,
    get_large_request_slots,
    get_proxy_caller,
    get_proxy_meter,
    get_proxy_quotas,
    get_proxy_repo,
    get_service_connection_pool,
)
from dstack._internal.proxy.lib.errors import ProxyError, UnexpectedProxyError
from dstack._internal.proxy.lib.metering import BaseProxyMeter
from dstack._internal.proxy.lib.models import OpenAIChatModelFormat
from dstack._internal.proxy.lib.quotas import BaseProxyQuotas
from dstack._internal.proxy.lib.repo import BaseProxyRepo
from dstack._internal.proxy.lib.schemas.model_proxy import (
    ChatCompletionsChunk,
    ChatCompletionsPassthroughRequest,
    ChatCompletionsRequest,
    Model,
    ModelsResponse,
)
from dstack._internal.proxy.lib.services.model_proxy.model_proxy import get_chat_client
from dstack._internal.proxy.lib.services.model_proxy.passthrough import forward_chat_completions
from dstack._internal.proxy.lib.services.service_connection import (
    ServiceConnectionPool,
    get_service_replica_client,
)


class _OpenAIErrorRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route_handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route_handler(request)
            except ProxyError as e:
                return _openai_error_response(
                    message=str(e.detail),
                    detail=e.detail,
                    status_code=e.status_code,
                    headers=e.headers,
                )
            except RequestValidationError as e:
                details = e.errors()
                message = "; ".join(
                    f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in details
                )
                return _openai_error_response(
                    message=message,
                    detail=jsonable_encoder(details),
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                )

        return handle


def _openai_error_response(
    message: str,
    detail: object,
    status_code: int,
    headers: Optional[Mapping[str, str]] = None,
) -> JSONResponse:
    # Keep the existing detail field for clients that already read it.
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": detail,
            "error": {"message": message, "type": None, "param": None, "code": None},
        },
        headers=headers,
    )


router = APIRouter(dependencies=[Depends(get_proxy_caller)], route_class=_OpenAIErrorRoute)

LARGE_REQUEST_SIZE = 2**20
# Nginx has the whole request before it sends it to the app, so a longer pause means that it gave
# up on the request. The app may not be told, since it does not read a request that waits.
LARGE_REQUEST_STALL_TIMEOUT = 30


@router.get("/{project_name}/models")
async def get_models(
    project_name: str, repo: Annotated[BaseProxyRepo, Depends(get_proxy_repo)]
) -> ModelsResponse:
    models = await repo.list_models(project_name)
    data = [
        Model(id=m.name, created=int(m.created_at.timestamp()), owned_by=project_name)
        for m in models
    ]
    return ModelsResponse(data=data)


@router.post(
    "/{project_name}/chat/completions",
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "model": {"type": "string"},
                            "stream": {"type": "boolean"},
                        },
                        "required": ["model"],
                        "additionalProperties": True,
                    }
                }
            },
            "required": True,
        }
    },
)
async def post_chat_completions(
    project_name: str,
    request: Request,
    caller: Annotated[ProxyCaller, Depends(get_proxy_caller)],
    repo: Annotated[BaseProxyRepo, Depends(get_proxy_repo)],
    service_conn_pool: Annotated[ServiceConnectionPool, Depends(get_service_connection_pool)],
    meter: Annotated[BaseProxyMeter, Depends(get_proxy_meter)],
    quotas: Annotated[BaseProxyQuotas, Depends(get_proxy_quotas)],
    large_request_slots: Annotated[Optional[LargeRequestSlots], Depends(get_large_request_slots)],
):
    # The body is not a parameter, since FastAPI would read it before the request can wait
    # for its turn, and would keep it while the response is streamed.
    let_next_large_request_in = await _wait_for_large_request_turn(request, large_request_slots)
    try:
        body = await _read_chat_completions_request(
            request, None if large_request_slots is None else LARGE_REQUEST_STALL_TIMEOUT
        )
        model = await repo.get_model(project_name, body.model)
        if model is None:
            raise ProxyError(
                f"Model {body.model} not found in project {project_name}",
                status.HTTP_404_NOT_FOUND,
            )
        service = await repo.get_service(model.project_name, model.run_name)
        if service is None or not service.replicas:
            raise UnexpectedProxyError(
                f"Model {model.name} in project {project_name} references run {model.run_name}"
                " that does not exist or has no replicas"
            )
        if isinstance(model.format_spec, OpenAIChatModelFormat):
            return await forward_chat_completions(
                request=request,
                body=body,
                prefix=model.format_spec.prefix,
                service=service,
                export_id=model.export_id,
                caller=caller,
                repo=repo,
                service_conn_pool=service_conn_pool,
                meter=meter,
                quotas=quotas,
                on_request_sent=let_next_large_request_in,
            )
        # Models with other formats are converted to and from typed schemas and are not metered.
        try:
            typed_body = ChatCompletionsRequest.model_validate(body.model_dump(exclude_unset=True))
        except ValidationError as e:
            raise RequestValidationError(e.errors())
        http_client = await get_service_replica_client(service, repo, service_conn_pool)
        client = get_chat_client(model, http_client)
        if not typed_body.stream:
            return await client.generate(typed_body)
        else:
            return StreamingResponse(
                await StreamingAdaptor(client.stream(typed_body)).get_stream(),
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no"},
            )
    finally:
        let_next_large_request_in()


async def _wait_for_large_request_turn(
    request: Request, slots: Optional[LargeRequestSlots]
) -> Callable[[], None]:
    """
    With slots, requests with a large body are read, parsed, and sent to the service together
    only while their total size fits in the slots, so that their memory does not grow with
    the number of requests in flight.

    Returns the function that lets the next large requests in. It can be called more than once.
    """
    content_length = request.headers.get("content-length", "")
    size = int(content_length) if content_length.isdigit() else math.inf
    if slots is None or size <= LARGE_REQUEST_SIZE:
        return lambda: None
    taken = 0

    def release() -> None:
        nonlocal taken
        while taken > 0:
            taken -= 1
            slots.free.release()

    try:
        async with slots.turn:
            while taken < min(size / LARGE_REQUEST_SIZE, MAX_LARGE_REQUEST_SLOTS):
                await slots.free.acquire()
                taken += 1
    except BaseException:
        release()
        raise
    return release


async def _read_chat_completions_request(
    request: Request, stall_timeout: Optional[float]
) -> ChatCompletionsPassthroughRequest:
    """
    Reads the request from the stream, so that the request object keeps no copy of it
    while the response is streamed.
    """
    data = bytearray()
    try:
        async with asyncio.timeout(stall_timeout) as timeout:
            async for chunk in request.stream():
                data += chunk
                if stall_timeout is not None:
                    timeout.reschedule(asyncio.get_running_loop().time() + stall_timeout)
    except TimeoutError:
        raise ProxyError("The request was not received in time", status.HTTP_408_REQUEST_TIMEOUT)
    try:
        return ChatCompletionsPassthroughRequest.model_validate_json(data)
    except ValidationError as e:
        # The same `loc` as FastAPI gives for a body parameter. The request is not sent back.
        raise RequestValidationError(
            [
                {**error, "loc": ("body", *error["loc"])}
                for error in e.errors(include_input=False, include_url=False)
            ]
        )


class StreamingAdaptor:
    """
    Converts a stream of ChatCompletionsChunk to an SSE stream.
    Also pre-fetches the first chunk **before** starting streaming to downstream,
    so that upstream request errors can propagate to the downstream client.
    """

    def __init__(self, stream: AsyncIterator[ChatCompletionsChunk]) -> None:
        self._stream = stream

    async def get_stream(self) -> AsyncIterator[bytes]:
        try:
            first_chunk = await self._stream.__anext__()
        except StopAsyncIteration:
            first_chunk = None
        return self._adaptor(first_chunk)

    async def _adaptor(self, first_chunk: Optional[ChatCompletionsChunk]) -> AsyncIterator[bytes]:
        if first_chunk is not None:
            yield self._encode_chunk(first_chunk)

            try:
                async for chunk in self._stream:
                    yield self._encode_chunk(chunk)
            except ProxyError as e:
                # No standard way to report errors while streaming,
                # but we'll at least send them as comments
                yield f": {e.detail!r}\n\n".encode()  # !r to avoid line breaks
                return

        yield "data: [DONE]\n\n".encode()

    @staticmethod
    def _encode_chunk(chunk: ChatCompletionsChunk) -> bytes:
        return f"data:{chunk.model_dump_json()}\n\n".encode()
