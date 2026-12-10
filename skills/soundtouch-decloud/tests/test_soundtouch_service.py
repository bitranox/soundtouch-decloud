"""Tests for the Docker preflight and the compose file it renders.

The compose rules are the ones that silently produce a service which starts, answers HTTP and
discovers nothing, so they are asserted rather than trusted.
"""
import json
import socket
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import soundtouch_service as S


def test_render_uses_host_networking():
    """Discovery is SSDP and mDNS multicast, which Docker's bridge does not forward."""
    assert "network_mode: host" in S.render_compose("192.0.2.10")


def test_render_never_emits_a_ports_block():
    """A ports block is invalid with host networking and Docker only warns, so it reads as applying."""
    assert "ports:" not in S.render_compose("192.0.2.10")


def test_render_advertises_the_given_host_not_loopback():
    out = S.render_compose("192.0.2.10")
    assert 'SERVER_URL: "http://192.0.2.10:8000"' in out
    assert "127.0.0.1" not in out and "localhost" not in out


# Every variable upstream's soundtouch-service reads from the environment, checked at v0.138.0
# (cmd/soundtouch-service/main.go). A name missing here that render emits is one upstream ignores.
UPSTREAM_ENV = {
    "AMAZON_CLIENT_ID", "AMAZON_CLIENT_SECRET", "AMAZON_PROFILE_URL", "AMAZON_REDIRECT_URI",
    "AMAZON_TOKEN_URL", "BASE_URL", "BIND_ADDR", "DATA_DIR", "DEPLOYMENT_MODE",
    "DEVICE_SEED_RETRY_INTERVAL", "DEVICE_SEED_RETRY_WINDOW", "DISCOVERY_ENABLED",
    "DISCOVERY_INTERVAL", "DNS_BIND_ADDR", "DNS_UPSTREAM", "ENABLE_DNS_DISCOVERY", "HTTPS_PORT",
    "HTTPS_SERVER_URL", "INTERNAL_PATHS", "LOG_PROXY_BODY", "MGMT_PASSWORD", "MGMT_USERNAME",
    "MIGRATION_DRY_RUN", "MIGRATION_ENABLED", "PORT", "RECORD_INTERACTIONS", "REDACT_PROXY_LOGS",
    "SERVER_URL", "SPOTIFY_API_BASE", "SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI", "SPOTIFY_TOKEN_URL", "STOCKHOLM_BASE_PATH", "STOCKHOLM_DIR",
    "TLS_EXTRA_HOST", "TTS_APP_KEY", "TTS_GOOGLE_API_KEY", "TTS_GOOGLE_ENDPOINT", "TTS_LANGUAGE",
    "TTS_PROVIDER", "TTS_VOICE", "TTS_VOLUME", "TUNEIN_API_URL", "TUNEIN_OPML_URL",
    "UPDATE_CHECK_ENABLED", "UPDATE_CHECK_INTERVAL",
}


def _env_keys(compose: str) -> set[str]:
    block = compose.split("    environment:\n", 1)[1].split("    volumes:", 1)[0]
    return {line.strip().split(":", 1)[0] for line in block.splitlines() if line.strip()}


def test_render_emits_exactly_the_variables_it_means_to():
    assert _env_keys(S.render_compose("192.0.2.10")) == {
        "PORT", "HTTPS_PORT", "DATA_DIR", "SERVER_URL", "MGMT_USERNAME", "MGMT_PASSWORD",
        "RECORD_INTERACTIONS", "DISCOVERY_INTERVAL"}


def test_every_rendered_variable_is_one_upstream_reads():
    assert _env_keys(S.render_compose("192.0.2.10")) <= UPSTREAM_ENV


def test_render_leaves_the_https_url_to_be_derived():
    """Upstream derives it from SERVER_URL when unset. Setting it pins a second copy of the
    address that goes stale the day SERVER_URL is changed without it."""
    assert "HTTPS_SERVER_URL" not in S.render_compose("192.0.2.10")


def test_render_pins_the_requested_version():
    assert "bose-soundtouch:1.2.3" in S.render_compose("192.0.2.10", version="1.2.3")


@pytest.mark.parametrize("bad", ["127.0.0.1", "localhost", "::1", "0.0.0.0", ""])
def test_validate_host_rejects_addresses_a_speaker_cannot_call_back_to(bad: str) -> None:
    ok, _ = S.validate_host(bad)
    assert ok is False


@pytest.mark.parametrize("good", ["192.0.2.10", "198.51.100.4", "nas.example.com"])
def test_validate_host_accepts_a_real_address(good: str) -> None:
    ok, _ = S.validate_host(good)
    assert ok is True


def test_render_refuses_a_loopback_host():
    with pytest.raises(ValueError):
        S.render_compose("127.0.0.1")


def test_install_hint_is_specific_per_platform():
    assert "Docker Desktop" in S.install_hint("windows")
    assert "get.docker.com" in S.install_hint("debian")
    assert "Container Manager" in S.install_hint("nas")


def test_install_hint_for_an_unknown_platform_asks_which_one():
    hint = S.install_hint("plan9")
    assert "Ask which system" in hint and "debian" in hint


def test_install_hint_is_case_insensitive():
    assert S.install_hint("Windows") == S.install_hint("windows")


def test_docker_report_reports_absence_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine with no Docker is the normal case this walks the owner through, not an error."""
    def no_tool(_name: str) -> None:
        return None

    monkeypatch.setattr(S.shutil, "which", no_tool)
    rep = S.docker_report()
    assert rep.docker is False and rep.compose is False
    assert rep.to_json() == {"docker": False, "compose": False}


def test_docker_report_serialises_only_the_keys_its_path_filled():
    assert S.DockerReport(docker=True, compose=True, compose_version="v2").to_json() == {
        "docker": True, "compose": True, "compose_version": "v2"}
    assert S.DockerReport(docker=True, compose=False, compose_error="boom").to_json() == {
        "docker": True, "compose": False, "compose_error": "boom"}


def test_render_in_ports_mode_publishes_ports_and_drops_host_networking():
    out = S.render_compose("192.0.2.10", network=S.Network.PORTS)
    assert '"8000:8000"' in out and "network_mode" not in out


def test_render_refuses_an_unknown_network_by_name():
    with pytest.raises(ValueError, match="network must be 'host' or 'ports', got 'bridge'"):
        S.render_compose("192.0.2.10", network="bridge")  # type: ignore[arg-type]


def test_the_device_listing_counts_every_entry_but_names_only_objects():
    listing = S.parse_devices([{"name": "Kitchen"}, 7, {"id": 1}])
    assert listing == S.DeviceListing(count=3, names=("Kitchen", None))
    assert listing is not None
    assert listing.to_json() == {"devices": 3, "names": ["Kitchen", None]}


def test_a_payload_that_is_not_a_list_is_not_a_device_listing():
    assert S.parse_devices({"name": "x"}) is None


# --- what render writes into the YAML -------------------------------------------------------


def _scalar(compose: str, key: str) -> str:
    """The value of `key:` in the rendered text, read back as the YAML double-quoted scalar it is.

    A JSON string is a valid YAML double-quoted scalar, so json.loads reads it exactly as compose
    does; an unquoted value fails here instead of passing as text that compose reads differently.
    """
    line = next(line for line in compose.splitlines() if line.strip().startswith(f"{key}:"))
    return json.loads(line.split(":", 1)[1].strip())


@pytest.mark.parametrize("password", ["s3cret #2024", "a: b", "*abc", "true", "x$y", 'q"uo\\te'])
def test_a_password_survives_the_yaml_exactly(password: str) -> None:
    """Unquoted, '#' starts a comment (a shorter password, silently), ': ' and '*' break the file,
    and 'true' becomes a boolean. A '$' is compose interpolation, so it is doubled."""
    compose = S.render_compose("192.0.2.10", mgmt_password=password)
    assert _scalar(compose, "MGMT_PASSWORD") == password.replace("$", "$$")


def test_the_service_url_is_a_quoted_scalar() -> None:
    assert _scalar(S.render_compose("192.0.2.10"), "SERVER_URL") == "http://192.0.2.10:8000"


def test_an_ipv6_host_is_bracketed_in_the_service_url() -> None:
    assert _scalar(S.render_compose("2001:db8::10"), "SERVER_URL") == "http://[2001:db8::10]:8000"


@pytest.mark.parametrize("bad", [
    "svc\n    privileged: true",  # a key injected into the service definition
    "http://192.0.2.10",
    "192.0.2.10:8000",
    "192.0.2.10/x",
    "nas example",
    "nas.example.com#x",
    "-nas.example.com",
])
def test_validate_host_refuses_anything_but_an_address_or_a_host_name(bad: str) -> None:
    ok, _ = S.validate_host(bad)
    assert ok is False


@pytest.mark.parametrize("bad", ["[2001:db8::10]", "[2001:db8::10", "2001:db8::10]", "[::1]"])
def test_a_bracketed_ipv6_host_is_refused_rather_than_bracketed_twice(bad: str) -> None:
    """render brackets an IPv6 address itself; one given in brackets came out as
    http://[[2001:db8::10]]:8000, a SERVER_URL no speaker can call (R8-7)."""
    ok, why = S.validate_host(bad)
    assert ok is False and ("brackets" in why or "SPEAKERS" in why)
    with pytest.raises(ValueError):
        S.render_compose(bad)


@pytest.mark.parametrize("version", ["latest\n    privileged: true", "1.2 .3", "v1;x", ""])
def test_render_refuses_a_version_that_is_not_a_tag(version: str) -> None:
    with pytest.raises(ValueError, match="version"):
        S.render_compose("192.0.2.10", version=version)


@pytest.mark.parametrize("data_dir", ["/opt/x\n    privileged: true", "/opt/x\ty", ""])
def test_render_refuses_a_data_dir_with_control_characters(data_dir: str) -> None:
    with pytest.raises(ValueError, match="data"):
        S.render_compose("192.0.2.10", data_dir=data_dir)


def test_a_data_dir_with_spaces_is_written_as_one_quoted_entry() -> None:
    compose = S.render_compose("192.0.2.10", data_dir="/opt/sound touch")
    volume = compose.split("    volumes:\n", 1)[1].strip().removeprefix("- ")
    assert json.loads(volume) == "/opt/sound touch:/app/data"


# --- check-docker asks the daemon, not just the client (R3-8) ---------------------------------

DAEMON_DOWN = ("", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                   "Is the docker daemon running?\n", 1)
DAEMON_DENIED = ("", "permission denied while trying to connect to the Docker daemon socket at "
                     "unix:///var/run/docker.sock: Get \"http://%2Fvar%2Frun%2Fdocker.sock/v1.47/info\": "
                     "dial unix /var/run/docker.sock: connect: permission denied\n", 1)


@pytest.mark.parametrize(("info", "hint"), [(DAEMON_DOWN, "systemctl start docker"),
                                            (DAEMON_DENIED, "usermod -aG docker")],
                         ids=["daemon-down", "not-in-docker-group"])
def test_check_docker_is_a_no_when_the_daemon_does_not_answer(
        docker_standin: Callable[..., Path], capsys: pytest.CaptureFixture[str],
        info: tuple[str, str, int], hint: str) -> None:
    """`docker compose version` needs no daemon, so it said ready on a machine where the next
    `docker compose up` fails: Docker Desktop not started, or a user not yet in the docker group."""
    calls = docker_standin(info=info)
    rc = S.main(["check-docker"])
    body = json.loads(capsys.readouterr().out)
    assert ["info", "--format", "{{.ServerVersion}}"] in [json.loads(line) for line in
                                                          calls.read_text(encoding="utf-8").splitlines()]
    assert (rc, body["ok"], body["data"]["compose"], body["data"]["daemon"]) == (1, False, True, False)
    assert info[1].strip() in body["data"]["daemon_error"]
    assert hint in body["data"]["next"]


def test_check_docker_is_ready_when_compose_and_the_engine_answer(
        docker_standin: Callable[..., Path], capsys: pytest.CaptureFixture[str]) -> None:
    docker_standin()
    rc = S.main(["check-docker"])
    data = json.loads(capsys.readouterr().out)["data"]
    assert (rc, data["docker"], data["compose"], data["daemon"]) == (0, True, True, True)
    assert data["compose_version"] == "Docker Compose version v2.0.0-test"
    assert "next" not in data


def test_check_docker_is_a_no_when_compose_does_not_run(
        docker_standin: Callable[..., Path], capsys: pytest.CaptureFixture[str]) -> None:
    """Docker without the compose plugin: `docker compose up` would fail, so it is not ready (R5-8)."""
    docker_standin(compose=("", "docker: 'compose' is not a docker command.\n", 1))
    rc = S.main(["check-docker"])
    body = json.loads(capsys.readouterr().out)
    assert (rc, body["ok"], body["data"]["docker"], body["data"]["compose"]) == (1, False, True, False)
    assert "Docker is not usable here" in body["data"]["next"]


def test_render_warns_while_the_management_password_is_upstream_s_default(
        capsys: pytest.CaptureFixture[str]) -> None:
    """The default is published in upstream's own docs (R5-8)."""
    assert S.main(["render", "--host", "192.0.2.10"]) == 0
    warnings = json.loads(capsys.readouterr().out)["data"]["warnings"]
    assert any("MGMT_PASSWORD is the default" in w for w in warnings)
    assert S.main(["render", "--host", "192.0.2.10", "--mgmt-password", "example-not-default"]) == 0
    warnings = json.loads(capsys.readouterr().out)["data"]["warnings"]
    assert not any("MGMT_PASSWORD" in w for w in warnings)


# --- health waits out a service that is still starting (R3-10) ---------------------------------

_DEVICES = json.dumps([{"name": "Room1"}]).encode()
_REGISTRY = json.dumps({"bmx_services": [
    {"id": {"name": "TUNEIN"}, "baseUrl": "http://192.0.2.10:8000/bmx/tunein"},
    {"id": {"name": "LOCAL_INTERNET_RADIO"},
     "baseUrl": "http://192.0.2.10:8000/core02/svc-bmx-adapter-orion/prod/orion"}]}).encode()


def _free_port() -> int:
    """A loopback port nothing listens on: a connect to it is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _one_refusal_s(port: int) -> float:
    """How long one refused connect to this port takes here.

    Linux and macOS refuse a closed loopback port at once; Windows retries the SYN and reports
    the refusal only after about 2 s. A bound on how long `health` takes has to be counted in
    refusals, or it measures the platform instead of how often `health` asked.
    """
    started = time.monotonic()
    with socket.socket() as sock, pytest.raises(OSError):
        sock.connect(("127.0.0.1", port))
    return time.monotonic() - started


class _Service(BaseHTTPRequestHandler):
    status = 200
    requests: list[str] = []

    def do_GET(self) -> None:
        type(self).requests.append(self.path)
        body = _DEVICES if self.path.endswith("/api/setup/devices") else _REGISTRY
        self.send_response(self.status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output quiet."""


@contextmanager
def _service_on(port: int, *, after: float, status: int = 200) -> Generator[type[_Service]]:
    """The service's HTTP edge on `port`, listening only `after` seconds from now."""
    handler = type("Handler", (_Service,), {"status": status, "requests": []})
    servers: list[ThreadingHTTPServer] = []
    listening = threading.Event()

    def start() -> None:
        time.sleep(after)
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
        servers.append(server)
        listening.set()
        server.serve_forever(poll_interval=0.05)
    thread = threading.Thread(target=start, daemon=True)
    thread.start()
    try:
        yield handler
    finally:
        # Wait for the server to exist before stopping it, so none starts after the test ended.
        assert listening.wait(after + 5), "the test service never started"
        for server in servers:
            server.shutdown()
            server.server_close()
        thread.join(5)


def test_health_waits_while_a_starting_service_refuses_the_connection(
        capsys: pytest.CaptureFixture[str]) -> None:
    """Run right after `docker compose up`, the port refuses until the service listens."""
    port = _free_port()
    with _service_on(port, after=1.0):
        rc = S.main(["health", "--service", f"http://127.0.0.1:{port}"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out


def test_health_gives_up_on_a_refused_connection_after_its_wait(
        capsys: pytest.CaptureFixture[str]) -> None:
    port = _free_port()
    refusal = _one_refusal_s(port)
    started = time.monotonic()
    rc = S.main(["health", "--service", f"http://127.0.0.1:{port}", "--wait", "1"])
    elapsed = time.monotonic() - started
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and "refused" in out["data"]["error"] and "1 s" in out["data"]["error"]
    assert 1.0 <= elapsed < 3.0 + 2 * refusal


def test_health_asks_once_with_no_wait(capsys: pytest.CaptureFixture[str]) -> None:
    port = _free_port()
    refusal = _one_refusal_s(port)
    started = time.monotonic()
    rc = S.main(["health", "--service", f"http://127.0.0.1:{port}", "--wait", "0"])
    assert rc == 2 and time.monotonic() - started < 1.0 + 1.5 * refusal
    assert "refused" in json.loads(capsys.readouterr().out)["data"]["error"]


def test_health_does_not_retry_a_service_that_answers_with_an_error(
        capsys: pytest.CaptureFixture[str]) -> None:
    """Only a refused connection means "still starting"; an answer, even a 500, is the verdict."""
    port = _free_port()
    with _service_on(port, after=0.0, status=500) as handler:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        started = time.monotonic()
        rc = S.main(["health", "--service", f"http://127.0.0.1:{port}"])
        elapsed = time.monotonic() - started
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and "500" in out["data"]["error"]
    assert handler.requests == ["/api/setup/devices"] and elapsed < 2.0
