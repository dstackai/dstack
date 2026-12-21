import itertools
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import pytest

from dstack._internal.utils.common import (
    batched,
    concat_url_path,
    format_duration_multiunit,
    format_price,
    get_lowest_unused_nums,
    has_duplicates,
    local_time,
    make_proxy_url,
    parse_datetime,
    parse_memory,
    parse_since,
    pretty_date,
    pretty_resources,
    render_datetime_as_api,
    sizeof_fmt,
)


@pytest.mark.parametrize(
    ("dt", "result"),
    [
        (datetime.fromisoformat("1970-01-01T12:34"), "12:34"),
        (datetime.fromisoformat("2024-12-01T01:02:03"), "01:02"),
    ],
)
def test_local_time(dt: datetime, result: str) -> None:
    assert local_time(dt) == result


@pytest.mark.time_machine(datetime(2023, 10, 4, 12, 0, tzinfo=timezone.utc), tick=False)
class TestPrettyDate:
    def test_now(self):
        now = datetime.now(tz=timezone.utc)
        assert pretty_date(now) == "now"

    def test_seconds_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(seconds=30)
        assert pretty_date(past_time) == "30 sec ago"

    def test_one_minute_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(minutes=1)
        assert pretty_date(past_time) == "1 min ago"

    def test_minutes_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(minutes=45)
        assert pretty_date(past_time) == "45 mins ago"

    def test_one_hour_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(hours=1)
        assert pretty_date(past_time) == "1 hour ago"

    def test_hours_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(hours=5)
        assert pretty_date(past_time) == "5 hours ago"

    def test_yesterday(self):
        now = datetime.now(tz=timezone.utc)
        yesterday = now - timedelta(days=1)
        assert pretty_date(yesterday) == "yesterday"

    def test_days_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(days=5)
        assert pretty_date(past_time) == "5 days ago"

    def test_week_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(days=7)
        assert pretty_date(past_time) == "1 week ago"

    def test_weeks_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(days=21)
        assert pretty_date(past_time) == "3 weeks ago"

    def test_month_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(days=31)
        assert pretty_date(past_time) == "1 month ago"

    def test_months_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(days=90)
        assert pretty_date(past_time) == "3 months ago"

    def test_year_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(days=400)
        assert pretty_date(past_time) == "1 year ago"

    def test_years_ago(self):
        now = datetime.now(tz=timezone.utc)
        past_time = now - timedelta(days=700)
        assert pretty_date(past_time) == "2 years ago"

    def test_future_time(self):
        now = datetime.now(tz=timezone.utc)
        future_time = now + timedelta(hours=1)
        assert pretty_date(future_time) == ""


class TestFormatPrice:
    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            (16.94678, "$16.947"),
            (0.4, "$0.4"),
            (2.0, "$2"),
            (10.0, "$10"),
        ],
    )
    def test_formats_price(self, price: float, expected: str) -> None:
        assert format_price(price) == expected


class TestFormatDurationMultiunit:
    @pytest.mark.parametrize(
        ("input", "output"),
        [
            (0, "0s"),
            (59, "59s"),
            (60, "1m"),
            (61, "1m 1s"),
            (694861, "1w 1d 1h 1m 1s"),
            (86401, "1d 1s"),
        ],
    )
    def test(self, input: int, output: str) -> None:
        assert format_duration_multiunit(input) == output

    def test_forbids_negative(self) -> None:
        with pytest.raises(ValueError):
            format_duration_multiunit(-1)


@pytest.mark.parametrize(
    "iterable, expected",
    [
        ([1, 2, 3, 4], False),
        ([1, 2, 3, 4, 2], True),
        (iter([1, 2, 3, 4]), False),
        (iter([1, 2, 3, 4, 2]), True),
        ("abcde", False),
        ("hello", True),
        ([1, "a"], False),
        ([1, "a", 1], True),
        ([[1, 2], [3, 4]], False),
        ([[1, 2], [1, 2]], True),
        ([{"a": "b"}, {"a": "c"}], False),
        ([{"a": "b"}, {"a": "b"}], True),
        ([{}, {}], True),
        ([], False),
        ([1], False),
    ],
)
def test_has_duplicates(iterable, expected):
    assert has_duplicates(iterable) == expected


class TestParseDatetime:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2026-10-23T10:00:00Z", datetime(2026, 10, 23, 10, 0, tzinfo=timezone.utc)),
            (
                "2026-10-23T10:00:00.12345Z",
                datetime(2026, 10, 23, 10, 0, 0, 123450, tzinfo=timezone.utc),
            ),
            (
                "2026-10-23T12:00:00+02:00",
                datetime(2026, 10, 23, 10, 0, tzinfo=timezone.utc),
            ),
            ("2026-10-23T10:00:00", datetime(2026, 10, 23, 10, 0)),
        ],
    )
    def test_parses(self, value: str, expected: datetime) -> None:
        assert parse_datetime(value) == expected

    def test_roundtrips_render_datetime_as_api(self) -> None:
        dt = datetime(2026, 10, 23, 10, 0, 0, 123456, tzinfo=timezone.utc)
        assert parse_datetime(render_datetime_as_api(dt)) == dt

    @pytest.mark.parametrize("value", ["invalid", "", "2026-13-01T00:00:00Z"])
    def test_raises_value_error(self, value: str) -> None:
        with pytest.raises(ValueError):
            parse_datetime(value)


class TestParseSince:
    @pytest.mark.time_machine(datetime(2023, 10, 4, 12, 0, tzinfo=timezone.utc), tick=False)
    def test_duration(self) -> None:
        assert parse_since("5m") == datetime(2023, 10, 4, 11, 55, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        "value", ["2023-09-24T15:30:00Z", "2023-09-24T15:30:00+00:00", "2023-09-24T17:30:00+02:00"]
    )
    def test_datetime(self, value: str) -> None:
        assert parse_since(value) == datetime(2023, 9, 24, 15, 30, tzinfo=timezone.utc)

    def test_naive_datetime(self) -> None:
        with pytest.raises(ValueError):
            parse_since("2023-09-24T15:30:00")

    def test_invalid(self) -> None:
        with pytest.raises(ValueError, match="Invalid datetime format"):
            parse_since("invalid")


class TestParseMemory:
    @pytest.mark.parametrize(
        "memory,as_units,expected",
        [
            ("1024Ki", "M", 1),
            ("512Ki", "M", 0.5),
            ("2Gi", "M", 2048),
            ("1024Ki", "K", 1024),
        ],
    )
    def test_parses_memory(self, memory, as_units, expected):
        assert parse_memory(memory, as_untis=as_units) == expected


class TestBatched:
    @pytest.mark.parametrize(
        ("iterable", "n", "expected_batches"),
        [
            ([1, 2, 3, 4], 2, [[1, 2], [3, 4]]),
            ([1, 2, 3], 2, [[1, 2], [3]]),
            ([1, 2], 2, [[1, 2]]),
            ([1], 2, [[1]]),
            ([], 2, []),
            ({"a": 1, "b": 2, "c": 3}, 2, [["a", "b"], ["c"]]),
            ((x for x in range(5)), 3, [[0, 1, 2], [3, 4]]),
        ],
    )
    def test_batched(
        self, iterable: Iterable[Any], n: int, expected_batches: list[list[Any]]
    ) -> None:
        assert list(batched(iterable, n)) == expected_batches

    @pytest.mark.parametrize("n", [0, -1])
    def test_raises_on_invalid_n(self, n: int) -> None:
        with pytest.raises(ValueError):
            list(batched([1, 2, 3], n))


@pytest.mark.parametrize(
    ("a", "b", "result"),
    [
        ("/a/b", "c/d", "/a/b/c/d"),
        ("/a/b/", "/c/d", "/a/b/c/d"),
        ("/a/b//", "//c/d", "/a/b///c/d"),
        ("/a", "", "/a"),
        ("/a", "/", "/a/"),
        ("", "a", "/a"),
        ("/", "a", "/a"),
        ("", "", ""),
    ],
)
def test_concat_url_path(a: str, b: str, result: str) -> None:
    assert concat_url_path(a, b) == result
    assert concat_url_path(a.encode(), b.encode()) == result.encode()


@pytest.mark.parametrize(
    ("server_url", "proxy_url", "expected_url"),
    [
        pytest.param(
            "http://localhost:3000",
            "https://gateway.mycompany.example/",
            "https://gateway.mycompany.example/",
        ),
        (
            "https://dstack.mycompany.example/",
            "http://gateway.mycompany.example/some/path",
            "http://gateway.mycompany.example/some/path",
        ),
        (
            "http://localhost:3000",
            "/proxy/services/main/service/",
            "http://localhost:3000/proxy/services/main/service/",
        ),
        (
            "http://localhost:3000/",
            "/proxy/models/main",
            "http://localhost:3000/proxy/models/main",
        ),
        (
            "https://dstack.mycompany.example/some/prefix",
            "/proxy/models/main",
            "https://dstack.mycompany.example/some/prefix/proxy/models/main",
        ),
    ],
)
def test_make_proxy_url(server_url, proxy_url, expected_url):
    assert make_proxy_url(server_url, proxy_url) == expected_url


class TestPrettyResources:
    def test_cpu_and_memory(self):
        assert pretty_resources(cpus=4, memory="16GB") == "cpu=4 mem=16GB"

    def test_gpu_count_without_name(self):
        assert pretty_resources(cpus=4, memory="16GB", gpu_count=1) == "cpu=4 mem=16GB gpu=1"

    def test_gpu_count_with_vendor(self):
        assert (
            pretty_resources(cpus=4, memory="16GB", gpu_count=1, gpu_vendor="nvidia")
            == "cpu=4 mem=16GB gpu=nvidia:1"
        )

    def test_gpu_count_with_name(self):
        assert (
            pretty_resources(cpus=4, memory="16GB", gpu_count=1, gpu_name="A100")
            == "cpu=4 mem=16GB gpu=A100:1"
        )

    def test_gpu_with_name_and_memory(self):
        assert (
            pretty_resources(
                cpus=4, memory="16GB", gpu_count=1, gpu_name="A100", gpu_memory="40GB"
            )
            == "cpu=4 mem=16GB gpu=A100:40GB:1"
        )

    def test_gpu_with_total_memory_without_name(self):
        assert (
            pretty_resources(cpus=4, memory="16GB", gpu_count=1, total_gpu_memory="80GB")
            == "cpu=4 mem=16GB gpu=1:80GB"
        )

    def test_gpu_with_name_memory_and_total_memory(self):
        assert (
            pretty_resources(
                cpus=4,
                memory="16GB",
                gpu_count=2,
                gpu_name="A100",
                gpu_memory="40GB",
                total_gpu_memory="80GB",
            )
            == "cpu=4 mem=16GB gpu=A100:40GB:2:80GB"
        )

    def test_gpu_with_compute_capability(self):
        assert pretty_resources(gpu_count=1, compute_capability="8.0") == "gpu=1:8.0"

    def test_disk(self):
        assert (
            pretty_resources(cpus=2, memory="8GB", disk_size="100GB") == "cpu=2 mem=8GB disk=100GB"
        )

    def test_gpu_zero_count_range(self):
        """Default GPU spec (0..) should display gpu=0.."""
        assert (
            pretty_resources(cpus=2, memory="8GB", disk_size="100GB", gpu_count="0..")
            == "cpu=2 mem=8GB disk=100GB gpu=0.."
        )

    def test_gpu_zero_count_range_with_vendor(self):
        """Default GPU spec with nvidia vendor should display gpu=nvidia:0.."""
        assert (
            pretty_resources(
                cpus=2, memory="8GB", disk_size="100GB", gpu_count="0..", gpu_vendor="nvidia"
            )
            == "cpu=2 mem=8GB disk=100GB gpu=nvidia:0.."
        )


class TestGetLowestUnusedNums:
    @pytest.mark.parametrize(
        ("used_nums", "count", "expected"),
        [
            (set(), 1, [0]),
            (set(), 3, [0, 1, 2]),
            ({0, 1, 2}, 3, [3, 4, 5]),
            ({0, 2, 4}, 3, [1, 3, 5]),
            ({1, 2, 3}, 2, [0, 4]),
        ],
    )
    def test_get_lowest_unused_nums(
        self, used_nums: set[int], count: int, expected: list[int]
    ) -> None:
        assert list(itertools.islice(get_lowest_unused_nums(used_nums), count)) == expected

    def test_does_not_mutate_used_nums(self) -> None:
        used_nums = {0, 1}
        next(get_lowest_unused_nums(used_nums))
        assert used_nums == {0, 1}


class TestSizeofFmt:
    @pytest.mark.parametrize(
        ("num", "suffix", "expected"),
        [
            (0, "B", "0.0B"),
            (1023, "B", "1023.0B"),
            (1024, "B", "1.0KiB"),
            (1536, "B", "1.5KiB"),
            (1048576, "B", "1.0MiB"),
            (1073741824, "B", "1.0GiB"),
            (1099511627776, "B", "1.0TiB"),
            (1125899906842624, "B", "1.0PiB"),
            (1152921504606846976, "B", "1.0EiB"),
            (1180591620717411303424, "B", "1.0ZiB"),
            (1208925819614629174706176, "B", "1.0YiB"),
            (2000, "", "2.0Ki"),
            (3000000, "Hz", "2.9MiHz"),
        ],
    )
    def test_sizeof_fmt(self, num: int, suffix: str, expected: str) -> None:
        assert sizeof_fmt(num, suffix) == expected
