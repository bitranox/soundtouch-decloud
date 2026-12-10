#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Check Docker, render the service compose file, and check the service is alive.

    uv run scripts/soundtouch_service.py check-docker
    uv run scripts/soundtouch_service.py install-hint ubuntu
    uv run scripts/soundtouch_service.py render --host 192.0.2.10 --out docker-compose.yml
    uv run scripts/soundtouch_service.py health --service http://192.0.2.10:8000

`health` also reads the BMX registry the speakers are sent to and says no when it names another
address. While the connection is refused, as it is for a service still starting, it asks again
for up to --wait seconds (30 by default). Every subcommand prints a JSON envelope: exit 0 yes, 1
no, 2 error.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
from dataclasses import dataclass
from enum import StrEnum

try:
    from soundtouch_core import (
        RegistryVerdict,
        SpeakerError,
        canonical_host,
        emit_envelope,
        http_get,
        json_list,
        json_object,
        parse_service,
        registry_verdict,
        speakers_cannot_reach,
    )
except ModuleNotFoundError:  # pragma: no cover - direct execution from another directory
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    from soundtouch_core import (
        RegistryVerdict,
        SpeakerError,
        canonical_host,
        emit_envelope,
        http_get,
        json_list,
        json_object,
        parse_service,
        registry_verdict,
        speakers_cannot_reach,
    )


_DESKTOP = "Install Docker Desktop from docker.com, start it, then run the check again."
_DEB = ("Run: curl -fsSL https://get.docker.com | sh    then: sudo usermod -aG docker $USER "
        "and log out and back in.")
_RPM = "Run: sudo dnf install docker docker-compose-plugin    then: sudo systemctl enable --now docker"
# The engine behind the client: `docker compose version` answers without it, `docker compose up`
# does not. The two hints are told apart by the client's own error text, which Docker does not
# translate.
DAEMON_DOWN_HINT = ("Docker is installed but its engine is not running or does not answer. Start "
                    "it (Docker Desktop: open it and wait until it says it is running; Linux: "
                    "`sudo systemctl start docker`), then run the check again.")
DAEMON_DENIED_HINT = ("Docker is running, but this user may not use it yet. Run: sudo usermod -aG "
                      "docker $USER, then log out and back in, and run the check again.")
_NAS = ("Install the Container Manager (Synology) or Container Station (QNAP) package from the "
        "vendor's package centre, then run the check again.")

# Keyed by what an owner actually answers when asked what the machine runs, not by packaging
# family: "ubuntu" and "raspberry pi os" are the two commonest answers, so each is a key of its own.
INSTALL_HINTS = {
    "windows": _DESKTOP,
    "macos": _DESKTOP,
    "mac": _DESKTOP,
    "debian": _DEB,
    "ubuntu": _DEB,
    "raspberry pi os": _DEB,
    "raspbian": _DEB,
    "linux mint": _DEB,
    "pop os": _DEB,
    "fedora": _RPM,
    "rhel": _RPM,
    "centos": _RPM,
    "rocky": _RPM,
    "almalinux": _RPM,
    "synology": _NAS,
    "qnap": _NAS,
    "nas": _NAS,
}

__all__ = ["Command", "DockerReport", "Network", "build_parser", "install_hint", "render_compose",
           "validate_host", "docker_report", "daemon_problem", "daemon_hint", "main",
           "DEFAULT_MGMT_PASSWORD", "DAEMON_DOWN_HINT", "DAEMON_DENIED_HINT"]


class Command(StrEnum):
    """The subcommands, spelled once: the argparse names and the envelope's "command" field."""

    CHECK_DOCKER = "check-docker"
    INSTALL_HINT = "install-hint"
    RENDER = "render"
    HEALTH = "health"


class Network(StrEnum):
    """The two compose networking modes; they exclude each other in the rendered file."""

    HOST = "host"
    PORTS = "ports"


@dataclass(frozen=True)
class DockerReport:
    """What `docker compose version` and `docker info` told us, with only the fields that path
    could fill.

    `compose_version` is set when the command ran, `compose_error` when it could not be run at all;
    `daemon` says whether the engine answered `docker info`, and `daemon_error` what the client
    said when it did not. All stay None when Docker itself is missing, so the JSON carries exactly
    the keys that apply.
    """

    docker: bool
    compose: bool
    compose_version: str | None = None
    compose_error: str | None = None
    daemon: bool | None = None
    daemon_error: str | None = None

    @property
    def ready(self) -> bool:
        return self.docker and self.compose and self.daemon is True

    def to_json(self) -> dict[str, object]:
        out: dict[str, object] = {"docker": self.docker, "compose": self.compose}
        optional = {"compose_version": self.compose_version, "compose_error": self.compose_error,
                    "daemon": self.daemon, "daemon_error": self.daemon_error}
        out.update({key: value for key, value in optional.items() if value is not None})
        return out


@dataclass(frozen=True)
class DeviceListing:
    """The service's device list: how many entries it held, and the names of the object entries.

    `count` includes entries that are not objects, so it is the length of the list the service
    sent; a device without a name contributes None to `names`.
    """

    count: int
    names: tuple[object, ...]

    def to_json(self) -> dict[str, object]:
        return {"devices": self.count, "names": list(self.names)}


def parse_devices(payload: object) -> DeviceListing | None:
    """The device listing in a decoded JSON payload, or None when it is not a list."""
    entries = json_list(payload)
    if entries is None:
        return None
    names = tuple(o.get("name") for o in map(json_object, entries) if o is not None)
    return DeviceListing(count=len(entries), names=names)


def install_hint(system: str) -> str:
    """The instruction for one platform, or a prompt to name the platform."""
    return INSTALL_HINTS.get(system.strip().lower(),
                             "Ask which system this machine runs: "
                             + ", ".join(sorted(INSTALL_HINTS)))


def validate_host(host: str) -> tuple[bool, str]:
    """Reject an address the speakers could never call back to.

    A loopback address here is the quiet killer: the service starts, the owner can browse it, and
    every speaker is told to call itself.
    """
    if not host or host != host.strip():
        return False, "empty or padded address"
    if "[" in host or "]" in host:
        # render brackets an IPv6 address itself; a bracketed one would come out bracketed twice,
        # http://[[2001:db8::10]]:8000, which no speaker can call.
        return False, f"{host!r}: give an IPv6 address without the brackets"
    # The same rule parse_service applies to an address written into a speaker.
    unreachable = speakers_cannot_reach(host)
    if unreachable is not None:
        return False, unreachable
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            canonical_host(host)
        except ValueError:
            # Written into the compose file, so anything but a bare address or name - a scheme, a
            # port, a line break - would change what the file says rather than which host it names.
            return False, (f"{host!r} is not an IP address or a host name; give the address "
                           f"alone, without http:// or a port")
        return True, "hostname (make sure it resolves to the LAN address on every speaker)"
    return True, "ok"


DEFAULT_MGMT_PASSWORD = "change_me!"  # what upstream ships, and publishes in its own docs

# An image tag: what a registry accepts, and nothing that could end the line it is written on.
_VERSION = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)


def _has_control(text: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)


def _scalar(value: str) -> str:
    """A value as a YAML double-quoted scalar that compose reads back unchanged.

    JSON's string syntax is valid YAML, so json.dumps quotes and escapes for YAML; the `$` is
    doubled because compose interpolates `$name` in every value before using it.
    """
    return json.dumps(value.replace("$", "$$"))


def render_compose(host: str, version: str = "latest", data_dir: str = "/opt/soundtouch/data",
                   *, network: Network = Network.HOST, mgmt_password: str = DEFAULT_MGMT_PASSWORD) -> str:
    """The compose file, in either networking mode.

    `host` networking is what makes automatic discovery work: it is SSDP and mDNS multicast, which
    Docker's bridge does not forward into a container, so on a bridge the service answers HTTP and
    finds no speakers by itself. It is LINUX ONLY - on Docker Desktop for Windows and macOS it does
    not behave the same way, and the supported route there is published ports plus adding each
    speaker by IP address. Choosing it by platform rather than declaring one mode mandatory is the
    difference between a setup that works and one that looks installed.

    The two modes are mutually exclusive: a `ports:` block alongside `network_mode: host` is
    invalid, Docker only warns, and the leftover block reads as though it applies.

    HTTPS_SERVER_URL is left out on purpose: the service derives it from SERVER_URL (same host,
    https, HTTPS_PORT), so setting it only adds a second copy of the address to keep in step.
    """
    try:
        mode = Network(network)
    except ValueError:
        # A caller outside the CLI may still hand over a bare string; refuse it by name.
        raise ValueError(f"network must be 'host' or 'ports', got {network!r}") from None
    ok, why = validate_host(host)
    if not ok:
        raise ValueError(why)
    if not _VERSION.fullmatch(version):
        raise ValueError(f"version {version!r} is not an image tag ([A-Za-z0-9._-], 1-128 chars)")
    if not data_dir or _has_control(data_dir):
        raise ValueError(f"data dir {data_dir!r} is empty or holds a control character")
    url_host = f"[{host}]" if ":" in host else host
    net = ("    network_mode: host\n" if mode is Network.HOST
           else '    ports:\n      - "8000:8000"\n      - "8443:8443"\n')
    return f"""services:
  soundtouch-service:
    image: {_scalar(f"ghcr.io/gesellix/bose-soundtouch:{version}")}
    container_name: soundtouch-service
    restart: unless-stopped
{net}    environment:
      PORT: 8000
      HTTPS_PORT: 8443
      DATA_DIR: /app/data
      SERVER_URL: {_scalar(f"http://{url_host}:8000")}
      MGMT_USERNAME: admin
      MGMT_PASSWORD: {_scalar(mgmt_password)}
      RECORD_INTERACTIONS: "true"
      DISCOVERY_INTERVAL: 5m
    volumes:
      - {_scalar(f"{data_dir}:/app/data")}
"""


def daemon_problem(docker: str, timeout: float = 20.0) -> str | None:
    """None when the Docker engine answers `docker info`, else what the client said.

    `docker` is the client's full path: on Windows a bare name finds only a docker.exe, never the
    docker.cmd a PATH lookup can name.
    """
    try:
        proc = subprocess.run([docker, "info", "--format", "{{.ServerVersion}}"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return f"`docker info` did not answer within {timeout:g} s"
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if proc.returncode == 0:
        return None
    said = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    return " ".join(said) or f"`docker info` exited {proc.returncode}"


def daemon_hint(error: str) -> str:
    """What to do about an engine that did not answer: start it, or let this user use it."""
    return DAEMON_DENIED_HINT if "permission denied" in error.lower() else DAEMON_DOWN_HINT


def docker_report() -> DockerReport:
    """What is installed, whether compose is usable, and whether the engine answers."""
    docker = shutil.which("docker")
    if docker is None:
        return DockerReport(docker=False, compose=False)
    try:
        proc = subprocess.run([docker, "compose", "version"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return DockerReport(docker=True, compose=False, compose_error=str(exc))
    version = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
    problem = daemon_problem(docker)
    return DockerReport(docker=True, compose=proc.returncode == 0, compose_version=version,
                        daemon=problem is None, daemon_error=problem)


def _emit(command: Command, ok: bool, data: dict[str, object], code: int = 1) -> int:
    """One JSON envelope on every path, including failure.

    `code` separates the two ways of not being ok: 1 is a definite NO that the walkthrough knows
    how to act on (Docker is not installed yet), 2 is an error that stopped the question being
    answered at all (the service could not be reached, the address was refused).
    """
    return emit_envelope(command.value, ok, data, code=code)


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, separate from main so the documented usage lines can be parsed in a test."""
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser(Command.CHECK_DOCKER.value,
                   help="is Docker and compose installed, and does the Docker engine answer")
    p_render = sub.add_parser(Command.RENDER.value, help="write the compose file")
    p_render.add_argument("--host", required=True,
                          help="address the speakers will call back to: an IP address or a "
                               "host name, without http:// or a port")
    p_render.add_argument("--version", default="latest")
    p_render.add_argument("--data-dir", default="/opt/soundtouch/data",
                          help="host directory holding the service's data")
    # Plain strings, not members, so argparse's own usage and error text stays the bare values.
    p_render.add_argument("--network", choices=[n.value for n in Network],
                          default=Network.HOST.value,
                          help="host networking discovers speakers by itself but is Linux only; "
                               "use ports on Docker Desktop and add speakers by IP")
    p_render.add_argument("--mgmt-password", default=DEFAULT_MGMT_PASSWORD,
                          help="Management API password; the default is published upstream")
    p_render.add_argument("--out", default="",
                          help="write the compose file here; without it the text comes back in "
                               "the JSON envelope")
    p_health = sub.add_parser(Command.HEALTH.value, help="is the service answering")
    p_health.add_argument("--service", required=True,
                          help="AfterTouch base URL, http(s)://host[:port] and nothing else (else "
                               "exit 2); give the address the speakers use, since a loopback one "
                               "leaves the registry unjudged")
    p_health.add_argument("--wait", type=_seconds, default=HEALTH_WAIT_S,
                          help="seconds to keep asking while the connection is refused, as it is "
                               "while the service is still starting after `docker compose up` or "
                               "a restart; any other failure is answered at once (0: ask once)")
    p_hint = sub.add_parser(Command.INSTALL_HINT.value, help="how to install Docker on one platform")
    p_hint.add_argument("system")
    return parser


_FOREIGN_REGISTRY_NEXT = (
    "The service sends every speaker to another address for its radio. Its "
    "persisted settings.json server_url beats the SERVER_URL it was started "
    "with, which is what a copied install carries over. Set server_url and "
    "https_server_url there (or on the Settings page) to this service's own "
    "address and restart it. Then reboot every speaker "
    "(soundtouch_onboard.py reboot --confirm): a speaker reads the registry "
    "when it starts, so until it restarts it keeps the old address, and this "
    "check, which reads the SERVICE, already says ok.")


def _check_docker() -> int:
    report = docker_report()
    data = report.to_json()
    if report.docker and report.compose and report.daemon_error is not None:
        data["next"] = daemon_hint(report.daemon_error)
    elif not report.ready:
        data["next"] = ("Docker is not usable here. Ask the owner which system this is, then: "
                        + install_hint(""))
    return _emit(Command.CHECK_DOCKER, report.ready, data)


def _render(args: argparse.Namespace) -> int:
    network = Network(args.network)
    try:
        text = render_compose(args.host, args.version, args.data_dir,
                              network=network, mgmt_password=args.mgmt_password)
    except ValueError as exc:
        return _emit(Command.RENDER, False, {"error": str(exc)}, code=2)
    warnings: list[str] = []
    if args.mgmt_password == DEFAULT_MGMT_PASSWORD:
        warnings.append("MGMT_PASSWORD is the default that upstream publishes in its own "
                        "documentation. Anyone who can reach this machine can drive the "
                        "Management API until it is changed with --mgmt-password.")
    if network is Network.HOST:
        warnings.append("network_mode: host is Linux only. On Docker Desktop for Windows or "
                        "macOS use --network ports and add each speaker by IP address.")
    data: dict[str, object] = {"host": args.host, "network": network.value,
                               "compose": text, "warnings": warnings}
    if not args.out:
        return _emit(Command.RENDER, True, data)
    try:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    except OSError as exc:
        return _emit(Command.RENDER, False, {"error": str(exc)}, code=2)
    data["path"] = args.out
    return _emit(Command.RENDER, True, data)


# A container that was just started or restarted refuses connections until the service listens,
# which takes a few seconds; 30 s covers a cold start with margin and is a flag, not a constant.
HEALTH_WAIT_S = 30.0
_REFUSED_RETRY_S = 0.5


def _seconds(text: str) -> float:
    """--wait: a finite number of seconds, 0 or more."""
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not 0.0 <= value <= 3600.0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds from 0 to 3600")
    return value


def _refused(exc: SpeakerError) -> bool:
    """Was the connection refused, the one failure a service that is still starting gives?"""
    cause = exc.__cause__
    if isinstance(cause, urllib.error.URLError):
        cause = cause.reason
    return isinstance(cause, ConnectionRefusedError)


def _get_while_refused(url: str, wait: float) -> str:
    """GET url, asking again while the connection is refused, for up to `wait` seconds.

    Any other failure (a timeout, an error status, a reply that is not HTTP) is raised at once: the
    service answered, or the address leads nowhere, and asking again would only delay the verdict.
    """
    deadline = time.monotonic() + wait
    while True:
        try:
            return http_get(url)
        except SpeakerError as exc:
            if not _refused(exc):
                raise
            if time.monotonic() >= deadline:
                if wait <= 0:
                    raise
                raise SpeakerError(f"{exc} (still refused after {wait:g} s)") from exc
        time.sleep(_REFUSED_RETRY_S)


def _health(args: argparse.Namespace) -> int:
    try:
        service = parse_service(args.service)
    except ValueError as exc:
        return _emit(Command.HEALTH, False, {"error": f"--service: {exc}"}, code=2)
    try:
        body = _get_while_refused(f"{service.rstrip('/')}/api/setup/devices", args.wait)
    except SpeakerError as exc:
        return _emit(Command.HEALTH, False, {"error": str(exc)}, code=2)
    try:
        listing = parse_devices(json.loads(body))
    except json.JSONDecodeError:
        listing = None
    if listing is None:
        return _emit(Command.HEALTH, False, {"error": "the service answered but not with JSON"},
                     code=2)
    data = listing.to_json()
    try:
        registry = registry_verdict(service, http_get(
            f"{service.rstrip('/')}/bmx/registry/v1/services"))
    except SpeakerError as exc:
        return _emit(Command.HEALTH, False, {**data, "error": f"registry: {exc}"}, code=2)
    data["registry"] = registry.to_json()
    if registry.verdict is RegistryVerdict.UNREADABLE:
        return _emit(Command.HEALTH, False, {**data, "error": "the registry did not name TUNEIN and "
                                                              "LOCAL_INTERNET_RADIO"}, code=2)
    if registry.verdict is RegistryVerdict.FOREIGN:
        data["next"] = _FOREIGN_REGISTRY_NEXT
        return _emit(Command.HEALTH, False, data)
    return _emit(Command.HEALTH, True, data)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command = Command(args.cmd)
    match command:
        case Command.CHECK_DOCKER:
            return _check_docker()
        case Command.INSTALL_HINT:
            return _emit(command, True, {"system": args.system, "hint": install_hint(args.system)})
        case Command.RENDER:
            return _render(args)
        case Command.HEALTH:
            return _health(args)


if __name__ == "__main__":
    sys.exit(main())
