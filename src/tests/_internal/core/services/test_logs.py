import pytest

from dstack._internal.core.models.runs import AppSpec
from dstack._internal.core.services.logs import URLReplacer, URLTarget

localhost = "127.0.0.1"


def _local(port: int) -> URLTarget:
    return URLTarget(hostname=localhost, port=port)


class TestTaskURLReplacer:
    def test_empty_mapping(self):
        replacer = URLReplacer(
            targets={},
            app_specs=[AppSpec(port=3001, app_name="qwerty")],
        )
        assert replacer(b"http://0.0.0.0:3001/qwerty") == b"http://0.0.0.0:3001/qwerty"

    def test_hostname(self):
        replacer = URLReplacer(
            targets={3001: URLTarget(hostname="host.name", port=3001)},
            app_specs=[AppSpec(port=3001, app_name="qwerty")],
        )
        assert replacer(b"http://0.0.0.0:3001/qwerty") == b"http://host.name:3001/qwerty"

    def test_unique_mapping(self):
        replacer = URLReplacer(
            targets={4000: _local(5000), 3001: _local(5501)},
            app_specs=[AppSpec(port=3001, app_name="qwerty")],
        )
        assert replacer(b"http://0.0.0.0:3001/qwerty") == b"http://127.0.0.1:5501/qwerty"

    def test_with_query_params(self):
        replacer = URLReplacer(
            targets={4000: _local(5000), 3001: _local(5501)},
            app_specs=[AppSpec(port=3001, app_name="qwerty", url_query_params={"q": "foobar"})],
        )
        assert replacer(b"http://0.0.0.0:3001/qwerty") == b"http://127.0.0.1:5501/qwerty?q=foobar"

    def test_same_url(self):
        replacer = URLReplacer(
            targets={4000: _local(5000), 3001: _local(5501)},
            app_specs=[AppSpec(port=3001, app_name="qwerty")],
        )
        assert (
            replacer(b"http://0.0.0.0:3001/qwerty and http://0.0.0.0:3001/foobar")
            == b"http://127.0.0.1:5501/qwerty and http://127.0.0.1:5501/foobar"
        )

    def test_different_urls(self):
        replacer = URLReplacer(
            targets={4000: _local(5000), 3001: _local(5501), 3002: _local(5502)},
            app_specs=[
                AppSpec(port=3001, app_name="qwerty"),
                AppSpec(port=3002, app_name="foobar"),
            ],
        )
        assert (
            replacer(b"http://0.0.0.0:3001/qwerty and http://0.0.0.0:3002/foobar")
            == b"http://127.0.0.1:5501/qwerty and http://127.0.0.1:5502/foobar"
        )

    def test_circular_mapping(self):
        replacer = URLReplacer(
            targets={
                4000: _local(5000),
                3001: _local(3002),
                3002: _local(3003),
                3003: _local(3001),
            },
            app_specs=[
                AppSpec(port=3001, app_name="qwerty"),
                AppSpec(port=3002, app_name="foobar"),
                AppSpec(port=3003, app_name="asdasd"),
            ],
        )
        assert (
            replacer(
                b"http://0.0.0.0:3001/qwerty and http://0.0.0.0:3002/foobar and http://0.0.0.0:3003/asdasd"
            )
            == b"http://127.0.0.1:3002/qwerty and http://127.0.0.1:3003/foobar and http://127.0.0.1:3001/asdasd"
        )

    def test_fastapi(self):
        replacer = URLReplacer(
            targets={3615: _local(53615)},
            app_specs=[AppSpec(port=3615, app_name="fastapi")],
        )
        assert (
            replacer(
                b"\x1b[32mINFO\x1b[0m:     Uvicorn running on \x1b[1mhttp://0.0.0.0:3615\x1b[0m (Press CTRL+C to quit)"
            )
            == b"\x1b[32mINFO\x1b[0m:     Uvicorn running on \x1b[1mhttp://127.0.0.1:53615\x1b[0m (Press CTRL+C to quit)"
        )

    def test_ip_address(self):
        replacer = URLReplacer(
            targets={3001: _local(3002)},
            app_specs=[AppSpec(port=3001, app_name="qwerty")],
            ip_address="1.2.3.4",
        )
        assert replacer(b"http://1.2.3.4:3001/qwerty") == b"http://127.0.0.1:3002/qwerty"


class TestServiceURLReplacer:
    def test_no_apps(self):
        replacer = URLReplacer(
            targets={8000: URLTarget(hostname="1.2.3.4", port=8080)}, app_specs=[]
        )
        assert replacer(b"http://0.0.0.0:8000") == b"http://1.2.3.4:8080"

    def test_omit_http_default_port(self):
        replacer = URLReplacer(
            targets={8000: URLTarget(hostname="1.2.3.4", port=80)}, app_specs=[]
        )
        assert replacer(b"http://0.0.0.0:8000/qwerty") == b"http://1.2.3.4/qwerty"

    def test_omit_https_default_port(self):
        replacer = URLReplacer(
            targets={8000: URLTarget(hostname="secure.host.com", port=443, secure=True)},
            app_specs=[],
        )
        assert replacer(b"http://0.0.0.0:8000/qwerty") == b"https://secure.host.com/qwerty"

    @pytest.mark.parametrize(
        ("in_path", "out_path"),
        [
            ("", "/proxy/services/main/service/"),
            ("/", "/proxy/services/main/service/"),
            ("/a/b/c", "/proxy/services/main/service/a/b/c"),
            ("/proxy/services/main/service", "/proxy/services/main/service"),
            ("/proxy/services/main/service/", "/proxy/services/main/service/"),
            ("/proxy/services/main/service/a/b/c", "/proxy/services/main/service/a/b/c"),
        ],
    )
    def test_adds_prefix_unless_already_present(self, in_path: str, out_path: str) -> None:
        replacer = URLReplacer(
            targets={
                8888: URLTarget(
                    hostname="0.0.0.0", port=3000, path_prefix="/proxy/services/main/service/"
                )
            },
            app_specs=[],
        )
        assert (
            replacer(f"http://0.0.0.0:8888{in_path}".encode())
            == f"http://0.0.0.0:3000{out_path}".encode()
        )

    def test_forwarded_port_stays_local(self):
        replacer = URLReplacer(
            targets={
                8000: URLTarget(
                    hostname="gateway.example.com",
                    port=443,
                    secure=True,
                    path_prefix="/proxy/services/main/service/",
                ),
                9090: _local(19090),
            },
            app_specs=[],
        )
        assert (
            replacer(b"http://0.0.0.0:8000/v1 and http://0.0.0.0:9090/metrics")
            == b"https://gateway.example.com/proxy/services/main/service/v1"
            b" and http://127.0.0.1:19090/metrics"
        )
