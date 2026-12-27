import uuid
from datetime import datetime, timezone
from typing import Optional

import pytest
import time_machine

from dstack._internal.proxy.gateway.schemas.metering import MeteringBatch, MeteringRecord
from dstack._internal.proxy.gateway.schemas.registry import ImportMetering, ImportQuotas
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


def make_metering(
    tokens_this_hour: int = 0, tokens_today: int = 0, requests_today: int = 0
) -> ImportMetering:
    """Returns what the gateway has metered for the caller's project and the model."""
    return ImportMetering(
        project_id=CALLER.project_id,
        export_id=EXPORT_ID,
        name=MODEL_NAME,
        tokens_this_hour=tokens_this_hour,
        tokens_today=tokens_today,
        requests_today=requests_today,
    )


def make_batch(batch_no: int, hour: datetime, tokens: int = 0, requests: int = 0) -> MeteringBatch:
    """Returns a batch of the replica with the caller's requests to the model."""
    return MeteringBatch(
        batch_no=batch_no,
        created_at=hour,
        records=[
            MeteringRecord(
                hour=hour,
                project_id=CALLER.project_id,
                user_id=CALLER.user_id,
                run_id=uuid.uuid4(),
                export_id=EXPORT_ID,
                model_name=MODEL_NAME,
                input_tokens=tokens,
                cached_input_tokens=0,
                output_tokens=0,
                requests=requests,
            )
        ],
    )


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

    def test_counts_tokens_of_the_whole_gateway_per_hour_and_day(self):
        quotas = GatewayProxyQuotas()
        import_quotas = [make_quotas(tokens_per_hour=100, tokens_per_day=550)]
        hour = datetime(2026, 11, 20, 13, tzinfo=timezone.utc)
        with time_machine.travel(hour.replace(minute=59), tick=False) as t:
            # Until the server sends the gateway's metering, the replica counts alone.
            quotas.set(import_quotas, None)
            check(quotas)
            add_tokens(quotas, 20)
            # The gateway has served 60 tokens this hour, the replica's 20 among them.
            quotas.set(
                import_quotas,
                None,
                [make_metering(tokens_this_hour=60, tokens_today=500)],
                hour,
                0,
            )
            check(quotas)
            add_tokens(quotas, 30)
            quotas.add_batch(make_batch(1, hour, tokens=30))
            # The gateway's metering has the replica's batch now, and 5 tokens of another replica.
            # The batch is not counted twice: the hour is at 95 tokens, not at 125.
            quotas.set(
                import_quotas,
                None,
                [make_metering(tokens_this_hour=95, tokens_today=535)],
                hour,
                1,
            )
            check(quotas)
            add_tokens(quotas, 5)
            assert get_refusal(quotas).detail == (
                "The project's hourly token quota for this model is used up."
                " It resets at 14:00 UTC."
            )

            # The last sync is of the hour that has passed, so it adds nothing to the new hour:
            # with its 95 tokens, the 5 of the new hour would reach the hourly quota.
            t.shift(60)
            check(quotas)
            add_tokens(quotas, 5)
            check(quotas)
            # It still counts for the day: 535 tokens, and 15 that the replica has counted since.
            add_tokens(quotas, 5)
            assert get_refusal(quotas).detail == (
                "The project's daily token quota for this model is used up."
                " It resets at 00:00 UTC."
            )

            # And it adds nothing to the new day: with its 535 tokens,
            # the 15 of the new day would reach the daily quota.
            t.shift(10 * 3600)
            check(quotas)
            add_tokens(quotas, 15)
            check(quotas)

    def test_takes_what_the_other_replicas_served_out_of_the_buckets(self):
        quotas = GatewayProxyQuotas()
        import_quotas = [make_quotas(requests_per_minute=60, tokens_per_minute=600)]
        hour = datetime(2026, 11, 20, 10, tzinfo=timezone.utc)
        with time_machine.travel(hour, tick=False):
            # The first sync has no earlier total to compare with, so it takes nothing out.
            quotas.set(
                import_quotas,
                None,
                [make_metering(tokens_today=1000, requests_today=100)],
                hour,
                0,
            )
            for _ in range(10):
                check(quotas)
            add_tokens(quotas, 100)
            quotas.add_batch(make_batch(1, hour, tokens=100, requests=10))

            # Since the first sync, the gateway has served 40 requests and 300 tokens,
            # of which 10 requests and 100 tokens are the replica's own, in its batch 1.
            # The others' 30 requests come out of the 50 that the bucket holds.
            quotas.set(
                import_quotas,
                None,
                [make_metering(tokens_today=1300, requests_today=140)],
                hour,
                1,
            )
            for _ in range(20):
                check(quotas)
            assert get_refusal(quotas).headers == {"Retry-After": "1"}

            # However much comes late, the bucket goes down to minus a minute's worth at most.
            quotas.set(
                import_quotas,
                None,
                [make_metering(tokens_today=1300, requests_today=9000)],
                hour,
                1,
            )
            assert get_refusal(quotas).headers == {"Retry-After": "61"}
