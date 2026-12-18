import uuid
from datetime import datetime, timezone
from typing import Optional

import pytest
import time_machine

from dstack._internal.proxy.gateway.schemas.registry import ImportQuotas
from dstack._internal.proxy.gateway.services.quotas import GatewayProxyQuotas
from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.errors import ProxyError

CALLER = ProxyCaller(project_id=uuid.uuid4(), user_id=uuid.uuid4(), owner_id=uuid.uuid4())
EXPORT_ID = uuid.uuid4()
MODEL_NAME = "test-model"


def make_quotas(
    priced: bool = False,
    requests_per_minute: Optional[int] = None,
    tokens_per_minute: Optional[int] = None,
    tokens_per_hour: Optional[int] = None,
    tokens_per_day: Optional[int] = None,
) -> ImportQuotas:
    return ImportQuotas(
        export_id=EXPORT_ID,
        name=MODEL_NAME,
        priced=priced,
        requests_per_minute=requests_per_minute,
        tokens_per_minute=tokens_per_minute,
        tokens_per_hour=tokens_per_hour,
        tokens_per_day=tokens_per_day,
    )


def check(
    quotas: GatewayProxyQuotas, caller: ProxyCaller = CALLER, stream: bool = False, n: int = 1
) -> None:
    quotas.check_request(caller, EXPORT_ID.hex, MODEL_NAME, stream=stream, n=n)


def get_refusal(
    quotas: GatewayProxyQuotas, caller: ProxyCaller = CALLER, stream: bool = False, n: int = 1
) -> ProxyError:
    with pytest.raises(ProxyError) as exc_info:
        check(quotas, caller, stream=stream, n=n)
    return exc_info.value


def add_tokens(quotas: GatewayProxyQuotas, tokens: int) -> None:
    quotas.add_tokens(CALLER, EXPORT_ID.hex, MODEL_NAME, tokens)


class TestGatewayProxyQuotas:
    def test_allows_a_minute_of_requests_at_once_and_then_the_steady_rate(self):
        quotas = GatewayProxyQuotas()
        quotas.set([make_quotas(requests_per_minute=6)], None)
        other_caller = ProxyCaller(
            project_id=uuid.uuid4(), user_id=CALLER.user_id, owner_id=CALLER.owner_id
        )
        with time_machine.travel(datetime(2026, 11, 20, 10, tzinfo=timezone.utc), tick=False) as t:
            for _ in range(6):
                check(quotas)
            refusal = get_refusal(quotas)
            assert refusal.status_code == 429
            assert refusal.detail == (
                "The project's quota of 6 requests per minute for this model is reached."
            )
            assert refusal.headers == {"Retry-After": "10"}
            # Each importer project has the quotas separately.
            check(quotas, other_caller)

            t.shift(9)
            assert get_refusal(quotas).headers == {"Retry-After": "1"}
            t.shift(1)
            check(quotas)
            assert get_refusal(quotas).headers == {"Retry-After": "10"}

            # The bucket holds a minute of requests at most.
            t.shift(3600)
            for _ in range(6):
                check(quotas)
            assert get_refusal(quotas).status_code == 429

    def test_requests_wait_until_tokens_past_the_quota_are_refilled(self):
        quotas = GatewayProxyQuotas()
        quotas.set([make_quotas(tokens_per_minute=600)], None)
        with time_machine.travel(datetime(2026, 11, 20, 10, tzinfo=timezone.utc), tick=False) as t:
            # Requests are let in while the bucket is above zero, whatever they then count.
            check(quotas)
            add_tokens(quotas, 500)
            check(quotas)
            add_tokens(quotas, 400)
            refusal = get_refusal(quotas)
            assert refusal.status_code == 429
            assert refusal.detail == (
                "The project's quota of 600 tokens per minute for this model is reached."
            )
            assert refusal.headers == {"Retry-After": "31"}

            # The bucket is back at zero, which is not above it yet.
            t.shift(30)
            assert get_refusal(quotas).headers == {"Retry-After": "1"}
            t.shift(1)
            check(quotas)

    def test_counts_tokens_per_clock_hour_and_utc_day(self):
        quotas = GatewayProxyQuotas()
        quotas.set([make_quotas(tokens_per_hour=100, tokens_per_day=150)], None)
        now = datetime(2026, 11, 20, 13, 59, 30, tzinfo=timezone.utc)
        with time_machine.travel(now, tick=False) as t:
            check(quotas)
            add_tokens(quotas, 100)
            refusal = get_refusal(quotas)
            assert refusal.status_code == 429
            assert refusal.detail == (
                "The project's hourly token quota for this model is used up."
                " It resets at 14:00 UTC."
            )
            assert refusal.headers == {"Retry-After": "30"}

            t.shift(30)
            check(quotas)
            add_tokens(quotas, 100)
            # Both quotas refuse now. The answer is for the one with the longest wait.
            refusal = get_refusal(quotas)
            assert refusal.detail == (
                "The project's daily token quota for this model is used up."
                " It resets at 00:00 UTC."
            )
            assert refusal.headers == {"Retry-After": "36000"}

            t.shift(36000)
            check(quotas)

    def test_keeps_counts_when_a_sync_leaves_the_import_out(self):
        quotas = GatewayProxyQuotas()
        quotas.set([make_quotas(tokens_per_day=100)], None)
        with time_machine.travel(datetime(2026, 11, 20, 10, tzinfo=timezone.utc), tick=False) as t:
            check(quotas)
            add_tokens(quotas, 100)
            assert get_refusal(quotas).status_code == 429

            # No quotas while the import is left out, e.g. while its service is stopped.
            quotas.set([], None)
            check(quotas)
            t.shift(600)
            quotas.set([make_quotas(tokens_per_day=100)], None)
            assert get_refusal(quotas).status_code == 429

    def test_drops_counts_that_no_request_has_touched_for_a_day(self):
        quotas = GatewayProxyQuotas()
        quotas.set([make_quotas(tokens_per_day=100)], None)
        other_caller = ProxyCaller(
            project_id=uuid.uuid4(), user_id=CALLER.user_id, owner_id=CALLER.owner_id
        )
        with time_machine.travel(datetime(2026, 11, 20, 10, tzinfo=timezone.utc), tick=False) as t:
            check(quotas)
            t.shift(2 * 3600)
            check(quotas, other_caller)

            # 25 hours after the request of the first project, 23 after the other's.
            t.shift(23 * 3600)
            quotas.set([make_quotas(tokens_per_day=100)], None)
            # No request shows the drop: counts this old would start anew anyway.
            (project_counts,) = quotas._counts.values()
            assert list(project_counts) == [other_caller.project_id]

    def test_checks_balance_of_priced_import_once_it_has_the_list_of_owners(self):
        quotas = GatewayProxyQuotas()
        quotas.set([make_quotas(priced=True)], None)
        check(quotas)

        quotas.set([make_quotas(priced=True)], [])
        refusal = get_refusal(quotas)
        assert refusal.status_code == 402
        assert refusal.detail == (
            "No credits on the project owner's balance. Top up the balance to use imported models."
        )

        quotas.set([make_quotas(priced=True)], [CALLER.owner_id])
        check(quotas)

    def test_refuses_stream_with_n_above_one_and_owner_without_balance_only_if_priced(self):
        quotas = GatewayProxyQuotas()
        quotas.set([make_quotas(priced=False)], [])
        check(quotas)
        check(quotas, stream=True, n=2)

        quotas.set([make_quotas(priced=True)], [CALLER.owner_id])
        check(quotas, stream=True, n=1)
        check(quotas, stream=False, n=2)
        refusal = get_refusal(quotas, stream=True, n=2)
        assert refusal.status_code == 400
        assert refusal.detail == (
            "Streaming requests with n above 1 are not supported for this model."
            " Use n=1 or a non-streaming request."
        )
