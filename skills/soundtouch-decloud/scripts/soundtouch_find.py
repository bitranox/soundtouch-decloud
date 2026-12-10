#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Find the speakers and say what state each one is in.

    uv run scripts/soundtouch_find.py --service http://192.0.2.10:8000
    uv run scripts/soundtouch_find.py --ip 192.0.2.31

Prints a JSON envelope with one verdict per speaker, the first that applies of: not-answering,
needs-migration, other-service (only with --service), registry-foreign, unreadable, needs-account,
sources-not-ready, needs-presets, clock-wrong, ready. A speaker is never ready on a read that did
not happen: `not_read` names each part that could not be read. `ports` says, per port (22,
17000, 8090), whether it accepted a connection; 8090 is probed first, and for a speaker that
refuses it the other two are null (not probed). Exit 0 when every speaker answered, whatever its
verdict; 1 when one did not or none was found; 2 when the service could not be read.
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

try:
    from soundtouch_core import (API_PORT, SSH_PORT, TELNET_PORT, ClockState, ClockVerdict,
                                 MigrationVerdict, RadioSource, RadioSources, RegistryCheck,
                                 RegistryVerdict, ServiceUrls, SpeakerLink, emit_envelope,
                                 SpeakerError, UrlField, clock_state, http_date_header, http_get, http_get_any_status,
                                 parse_presets, parse_service, parse_speaker_ip, parse_sources, parse_urls,
                                 port_open, json_list, json_object, registry_verdict,
                                 service_urls, telnet_run)
except ModuleNotFoundError:  # pragma: no cover - direct execution from another directory
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    from soundtouch_core import (API_PORT, SSH_PORT, TELNET_PORT, ClockState, ClockVerdict,
                                 MigrationVerdict, RadioSource, RadioSources, RegistryCheck,
                                 RegistryVerdict, ServiceUrls, SpeakerLink, emit_envelope,
                                 SpeakerError, UrlField, clock_state, http_date_header, http_get, http_get_any_status,
                                 parse_presets, parse_service, parse_speaker_ip, parse_sources, parse_urls,
                                 port_open, json_list, json_object, registry_verdict,
                                 service_urls, telnet_run)

__all__ = ["DeviceInfo", "DiscoveredDevice", "SpeakerState", "SpeakerVerdict", "account_inferred",
           "build_parser", "classify", "describe_state", "unreadable_advice", "parse_info", "speaker_state", "main", "run"]

ACCOUNT_INFERRED_NOTE = "radio READY although /info names no account"

# Only discovery can leave the list empty (--ip always names a speaker), and a fresh service that
# has found nothing yet is normal during onboarding: there is no speaker to press a button on.
NOTHING_FOUND_NEXT = (
    "No speaker found yet: the service lists none with an address. It finds speakers by itself "
    "every few minutes when they are switched on and on the same network as the service, not a "
    "guest network; ask the owner to press a button on each one, then run this again. On Docker "
    "Desktop (--network ports) it cannot find them by itself: add each one by IP "
    "(references/service-setup.md). A speaker whose address is known can be checked directly "
    "with --ip <its address>.")

# The key order of the printed "ports" object. The API port is probed first: when it is closed
# the other two decide nothing and are not probed (null in "ports"), since every probe of a dead
# LAN host waits out its timeout.
PROBED_PORTS = (SSH_PORT, TELNET_PORT, API_PORT)


class SpeakerVerdict(StrEnum):
    """One word for what to do about a speaker next."""

    NOT_ANSWERING = "not-answering"
    NEEDS_MIGRATION = "needs-migration"
    OTHER_SERVICE = "other-service"
    REGISTRY_FOREIGN = "registry-foreign"
    UNREADABLE = "unreadable"
    NEEDS_ACCOUNT = "needs-account"
    SOURCES_NOT_READY = "sources-not-ready"
    NEEDS_PRESETS = "needs-presets"
    CLOCK_WRONG = "clock-wrong"
    READY = "ready"


@dataclass(frozen=True)
class DeviceInfo:
    """The identity fields of a speaker's /info. name and device_id are None when the tag is
    missing; account is "" when no account is attached."""

    name: str | None
    device_id: str | None
    account: str


@dataclass(frozen=True)
class DiscoveredDevice:
    """One speaker as the AfterTouch service lists it."""

    name: str | None
    device_id: str | None
    ip_address: str | None

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "device_id": self.device_id, "ip": self.ip_address}


@dataclass(frozen=True)
class SpeakerState:
    """Everything read from one speaker. Each optional part is None when it was not read, and the
    matching *_error says why when it failed; the verdict and advice are derived, never stored."""

    ip: str
    ports: Mapping[int, bool | None]  # None: not probed, because the API port was closed
    info: DeviceInfo | None = None
    info_error: str | None = None
    urls: ServiceUrls | None = None
    cloud_leftovers: ServiceUrls | None = None
    telnet_error: str | None = None
    registry: RegistryCheck | None = None
    sources: RadioSources | None = None
    sources_error: str | None = None
    preset_count: int | None = None
    presets_error: str | None = None
    clock: ClockState | None = None
    expected: ServiceUrls | None = None

    def migration(self) -> MigrationVerdict | None:
        """onboard's own verdict on the URLs read, so the two scripts cannot disagree; None when
        they were not read."""
        return None if self.urls is None else MigrationVerdict(self.urls, self.expected)

    def other_service(self) -> dict[str, dict[str, str]]:
        """The URLs that name another address than the service given, as want and have: onboard's
        not_as_written under find's name."""
        migration = self.migration()
        return {} if migration is None else migration.not_as_written()

    def not_read(self) -> list[str]:
        """Each part of the speaker that was asked for and could not be read."""
        registry_unread = (self.registry is not None
                           and self.registry.verdict == RegistryVerdict.UNREADABLE)
        parts = ((self.info_error is not None, "info"),
                 (self.telnet_error is not None, "service URLs"),
                 (registry_unread, "registry"),
                 (self.sources_error is not None, "sources"),
                 (self.presets_error is not None, "presets"))
        return [name for unread, name in parts if unread]

    @property
    def verdict(self) -> SpeakerVerdict:
        return classify(self)

    @property
    def advice(self) -> str:
        verdict = self.verdict
        if verdict == SpeakerVerdict.UNREADABLE:
            return unreadable_advice(self)
        return describe_state(verdict)

    def port_17000_closed(self) -> bool:
        """The URLs were not read because the diagnostic port is shut, not because a read failed."""
        return self.telnet_error is not None and not self.ports.get(TELNET_PORT, False)

    def to_json(self) -> dict[str, object]:
        out: dict[str, object] = {"ip": self.ip,
                                  "ports": {str(port): up for port, up in self.ports.items()}}
        if not self.ports.get(API_PORT):
            return out | self._verdict_json()
        out |= self._info_json() | self._telnet_json()
        if self.other_service():
            out["other_service"] = self.other_service()
        if self.registry is not None:
            out["registry"] = self.registry.to_json()
        out |= self._sources_json() | self._presets_json()
        if self.clock is not None:
            out["clock"] = self.clock.to_json()
        if self.not_read():
            out["not_read"] = self.not_read()
        return out | self._verdict_json()

    def _verdict_json(self) -> dict[str, object]:
        return {"verdict": self.verdict.value, "advice": self.advice}

    def _info_json(self) -> dict[str, object]:
        if self.info_error is not None:
            return {"info_error": self.info_error}
        if self.info is None:
            return {}
        out: dict[str, object] = {"name": self.info.name, "device_id": self.info.device_id,
                                  "account": self.info.account}
        if account_inferred(self):
            out["account_inferred"] = ACCOUNT_INFERRED_NOTE
        return out

    def _telnet_json(self) -> dict[str, object]:
        if self.urls is not None and self.cloud_leftovers is not None:
            out: dict[str, object] = {"urls": self.urls.to_json(),
                                      "cloud_leftovers": self.cloud_leftovers.to_json()}
            if self.urls.injected():
                out["still_injected"] = self.urls.injected().to_json()
            if self.urls.missing():
                out["missing"] = [field.value for field in self.urls.missing()]
            return out
        if self.telnet_error is not None:
            return {"telnet_error": self.telnet_error}
        return {}

    def _sources_json(self) -> dict[str, object]:
        if self.sources is not None:
            return {"sources": self.sources.to_json()}
        if self.sources_error is not None:
            return {"sources_error": self.sources_error}
        return {}

    def _presets_json(self) -> dict[str, object]:
        if self.preset_count is not None:
            return {"preset_count": self.preset_count}
        if self.presets_error is not None:
            return {"presets_error": self.presets_error}
        return {}


def account_inferred(state: SpeakerState) -> bool:
    """Is the speaker bound although its /info names no account?

    The Wireless Link Adapter on firmware 20 leaves margeAccountUUID empty while it is bound, and
    the service files it under "default" (upstream issue 780), so neither of the two usual witnesses
    can say so. Its radio can: a speaker with no account never contacts the account URL, so its
    LOCAL_INTERNET_RADIO never mounts (references/migration.md, "If the sources never mount").
    READY there is therefore taken as the binding, and the JSON says it was inferred.
    """
    return (state.info is not None and not state.info.account
            and state.sources is not None
            and state.sources.is_ready(RadioSource.LOCAL_INTERNET_RADIO))


def classify(state: SpeakerState) -> SpeakerVerdict:
    """One word for what to do about this speaker next."""
    if not state.ports.get(API_PORT):
        return SpeakerVerdict.NOT_ANSWERING
    # The same rule onboard's migrate and state apply: a cloud URL, shell text left by the SSH
    # injection or a missing field is not migrated, whatever the service.
    migration = state.migration()
    if state.cloud_leftovers or (migration is not None and migration.unfinished()):
        return SpeakerVerdict.NEEDS_MIGRATION
    if state.other_service():
        return SpeakerVerdict.OTHER_SERVICE
    # Right after migration, because it is the fault that hides behind a finished one: every URL
    # names the service, every source reads READY, and radio still fails. Only "foreign" counts
    # here; an unreadable registry falls to "unreadable" below, and DNS mode names the Bose cloud
    # on purpose.
    if state.registry is not None and state.registry.verdict == RegistryVerdict.FOREIGN:
        return SpeakerVerdict.REGISTRY_FOREIGN
    # A failed read never saw what it was asked for: no account, no sources and no presets must
    # not be claimed from a question the speaker did not answer, and neither must "ready" when its
    # service URLs or the registry it reads could not be read. not_read says which.
    if state.not_read():
        return SpeakerVerdict.UNREADABLE
    if (state.info is None or not state.info.account) and not account_inferred(state):
        return SpeakerVerdict.NEEDS_ACCOUNT
    if state.sources is not None and not state.sources.radio_ready():
        return SpeakerVerdict.SOURCES_NOT_READY
    if not state.preset_count:
        return SpeakerVerdict.NEEDS_PRESETS
    # Last, because every fault above is both more actionable and able to produce a misleading
    # clock reading on a box that is still coming up. A clock that could not be read at all leaves
    # the verdict alone: not knowing is not a fault.
    if state.clock is not None and state.clock.verdict == ClockVerdict.WRONG:
        return SpeakerVerdict.CLOCK_WRONG
    return SpeakerVerdict.READY


_ADVICE: Mapping[SpeakerVerdict, str] = {
    SpeakerVerdict.NOT_ANSWERING: (
        "This speaker did not answer. Press a button on it to wake it, then try "
        "again. If it still does not answer, check it is on the same network as "
        "the service and not on a guest network."),
    SpeakerVerdict.NEEDS_MIGRATION: (
        "This speaker's service addresses are not rewritten yet: one still points "
        "at the Bose cloud, which no longer exists, still carries the text that "
        "opened SSH, or is missing. Rewrite them (soundtouch_onboard.py migrate), "
        "then restart it."),
    SpeakerVerdict.OTHER_SERVICE: (
        "This speaker is set up for a different service address than the one "
        "given here - an old one, usually - so it stops playing as soon as it "
        "restarts. Point it at this service again (soundtouch_onboard.py "
        "migrate), then restart it."),
    SpeakerVerdict.REGISTRY_FOREIGN: (
        "This speaker is set up correctly, but the service it asks for its "
        "radio sources sends it to a different address, so stations and "
        "presets fail. The service's own settings name another machine - "
        "usually because it was copied from another install. Fix server_url "
        "in the service's settings.json (or its Settings page), restart it, "
        "then restart every speaker: a speaker reads these addresses when it "
        "starts and keeps the old ones until it restarts."),
    # Only the verdict's general meaning: a speaker's own advice names each cause and its fix
    # (unreadable_advice), because the right action differs per cause.
    SpeakerVerdict.UNREADABLE: (
        "This speaker answers on the network but did not answer every question "
        "about itself (its account, service addresses, radio registry, radio "
        "sources or presets), so nothing can be said about those yet."),
    SpeakerVerdict.NEEDS_ACCOUNT: (
        "This speaker has no account attached, so it will not load any radio at "
        "all until one is bound to it."),
    SpeakerVerdict.SOURCES_NOT_READY: (
        "This speaker has not finished loading its radio sources. If it was "
        "just restarted, give it about 90 seconds and look again."),
    SpeakerVerdict.NEEDS_PRESETS: "This speaker is working but has no presets on it yet.",
    SpeakerVerdict.CLOCK_WRONG: (
        "This speaker's clock is years out, which happens after a power cut because "
        "it has no battery to keep time. Everything else about it is fine, but no "
        "https station will play until the clock is put right - a plain http one "
        "still will, which is how to confirm it. If its SSH is open, one ntpd "
        "command fixes it; if not, it can only be done at the speaker."),
    SpeakerVerdict.READY: "This speaker is set up and working.",
}


def describe_state(verdict: SpeakerVerdict) -> str:
    """What to tell a non-technical owner, in their words rather than ours."""
    return _ADVICE[verdict]


_UNREADABLE_LEAD = ("This speaker answers on the network, but part of it could not be read, so "
                    "nothing is claimed about that part yet.")
_PORT_CLOSED = (f"Its diagnostic port {TELNET_PORT} is closed - some firmware ships it closed, "
                f"and AfterTouch's --close-17000 shuts it on purpose - so its service addresses "
                f"could not be checked. That is how this speaker is set up, not a sign that it "
                f"is still starting, and it stays this way. If its radio and presets play, it is "
                f"set up; soundtouch_onboard.py play proves that for one preset.")
_REGISTRY_UNFETCHED = ("The radio registry this speaker reads could not be fetched from here "
                       "(registry.error says why): usually the service is not running or not "
                       "reachable from this machine. Check the service with "
                       "soundtouch_service.py health --service <service>; the speaker itself is "
                       "not the cause.")


def unreadable_advice(state: SpeakerState) -> str:
    """The advice for an unreadable speaker, one sentence per cause.

    Waiting and restarting help only where a speaker that is still starting explains the failed
    read. A closed port 17000 is permanent on hardened firmware and after --close-17000, and a
    registry that cannot be fetched is the service's fault, not the speaker's: telling the owner
    to restart the speaker for either sends them round in a loop.
    """
    unread = state.not_read()
    booting = [part for part in unread
               if part != "registry" and not (part == "service URLs" and state.port_17000_closed())]
    sentences = [_UNREADABLE_LEAD]
    if state.port_17000_closed():
        sentences.append(_PORT_CLOSED)
    if "registry" in unread:
        sentences.append(_REGISTRY_UNFETCHED)
    if booting:
        sentences.append(f"It did not answer about its {', '.join(booting)} (the matching "
                         f"*_error says why). If it was just restarted, give it about 90 seconds "
                         f"and look again; if it stays this way, restart it.")
    return " ".join(sentences)


def parse_info(raw: str) -> DeviceInfo:
    """Read name, deviceID and account out of a speaker's /info body; the name unescaped, as XML
    sends "Kitchen &amp; Dining"."""
    name = (html.unescape(raw.split("<name>", 1)[1].split("</name>", 1)[0])
            if "<name>" in raw else None)
    device_id = raw.split('deviceID="', 1)[1].split('"', 1)[0] if 'deviceID="' in raw else None
    # Stripped: an empty tag can arrive with a line break inside it, and a bare newline must not
    # read as an account.
    account = (raw.split("<margeAccountUUID>", 1)[1].split("</", 1)[0].strip()
               if "<margeAccountUUID>" in raw else "")
    return DeviceInfo(name=name, device_id=device_id, account=account)


def _link() -> SpeakerLink:
    """The real calls, looked up by module name when a command runs."""
    return SpeakerLink(get=http_get, get_any_status=http_get_any_status, post=_no_post, telnet=telnet_run,
                       port_open=port_open, date_header=http_date_header)


def _no_post(ip: str, path: str, body: str) -> None:
    """find only reads; a POST from it is a defect, not a speaker answer."""
    raise AssertionError(f"find never writes, yet asked to POST {path} to {ip}")


def _read_info(ip: str, link: SpeakerLink) -> tuple[DeviceInfo | None, str | None]:
    try:
        return parse_info(link.get(f"http://{ip}:{API_PORT}/info")), None
    except SpeakerError as exc:
        return None, str(exc)


def _read_urls(ip: str, link: SpeakerLink) -> tuple[ServiceUrls | None, str | None]:
    try:
        return parse_urls(link.telnet(ip, ["getpdo CurrentSystemConfiguration"])[0].reply), None
    except SpeakerError as exc:
        return None, str(exc)


def _read_registry(urls: ServiceUrls | None, leftovers: ServiceUrls | None,
                   link: SpeakerLink) -> RegistryCheck | None:
    registry_url = urls.get(UrlField.BMX_REGISTRY) if urls is not None else ""
    if not registry_url or leftovers:
        return None
    # The registry THIS speaker reads, not the one the operator thinks it reads: the two differ
    # exactly when something is wrong.
    try:
        return registry_verdict(registry_url, link.get(registry_url))
    except SpeakerError as exc:
        return RegistryCheck(verdict=RegistryVerdict.UNREADABLE, error=str(exc))


def _read_sources(ip: str, link: SpeakerLink) -> tuple[RadioSources | None, str | None]:
    try:
        return parse_sources(link.get(f"http://{ip}:{API_PORT}/sources")), None
    except SpeakerError as exc:
        return None, str(exc)


def _read_preset_count(ip: str, link: SpeakerLink) -> tuple[int | None, str | None]:
    try:
        return len(parse_presets(link.get(f"http://{ip}:{API_PORT}/presets")).locations), None
    except SpeakerError as exc:
        return None, str(exc)


def speaker_state(ip: str, service: str | None = None,
                  link: SpeakerLink | None = None) -> SpeakerState:
    """Everything worth knowing about one speaker, without changing anything.

    Given the service address, the speaker's URLs are also judged against the ones it asks for.
    """
    link = _link() if link is None else link
    if not link.port_open(ip, API_PORT):
        return SpeakerState(ip=ip, ports={port: (False if port == API_PORT else None)
                                          for port in PROBED_PORTS})
    ports: dict[int, bool | None] = {port: (True if port == API_PORT else link.port_open(ip, port))
                                     for port in PROBED_PORTS}
    info, info_error = _read_info(ip, link)
    urls, telnet_error = (_read_urls(ip, link) if ports[TELNET_PORT] else
                          (None, f"diagnostic port {TELNET_PORT} closed, so the service URLs "
                                 f"were not read"))
    leftovers = urls.cloud_leftovers() if urls is not None else None
    sources, sources_error = _read_sources(ip, link)
    preset_count, presets_error = _read_preset_count(ip, link)
    return SpeakerState(
        ip=ip, ports=ports, info=info, info_error=info_error, urls=urls, cloud_leftovers=leftovers,
        telnet_error=telnet_error, registry=_read_registry(urls, leftovers, link),
        sources=sources, sources_error=sources_error, preset_count=preset_count,
        presets_error=presets_error,
        expected=None if service is None else service_urls(service),
        # Read from the speaker's own Date header, so this works on a box whose SSH is closed - the
        # one place where a wrong clock is otherwise invisible and where nothing can repair it
        # remotely.
        clock=clock_state(link.date_header(ip)))


def _discover(service: str, link: SpeakerLink) -> list[DiscoveredDevice]:
    body = link.get(f"{service.rstrip('/')}/api/setup/devices")
    try:
        found = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SpeakerError("the service answered but not with JSON") from exc
    entries = json_list(found)
    if entries is None:
        raise SpeakerError("the service's device list is not a JSON array")
    objects = (o for o in map(json_object, entries) if o is not None)
    return [DiscoveredDevice(name=_text(d.get("name")), device_id=_text(d.get("device_id")),
                             ip_address=_text(d.get("ip_address")))
            for d in objects]


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, separate from main so the documented usage lines can be parsed in a test."""
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--service", help="AfterTouch base URL, http(s)://host[:port] and nothing "
                        "else (else exit 2): its device list names the speakers to check, and "
                        "each speaker's URLs are judged against it")
    parser.add_argument("--ip", action="append", default=[],
                        help="check the speaker at this IPv4 address directly (repeatable; "
                             "anything else exits 2); without --service its URLs are compared "
                             "with no service")
    return parser


def main(argv: list[str] | None = None) -> int:
    return run(argv)


def run(argv: list[str] | None = None, *, link: SpeakerLink | None = None) -> int:
    """main with every call to a speaker or the service behind one SpeakerLink."""
    link = _link() if link is None else link
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.service and not args.ip:
        parser.error("give --service to discover, or --ip to check one speaker")

    data: dict[str, object] = {}
    try:
        targets = [parse_speaker_ip(ip) for ip in args.ip]
    except ValueError as exc:
        return emit_envelope("find", False, {"error": str(exc)}, code=2)
    service: str | None = None
    if args.service:
        try:
            service = parse_service(args.service)
        except ValueError as exc:
            return emit_envelope("find", False, {"error": f"--service: {exc}"}, code=2)
        try:
            devices = _discover(service, link)
        except SpeakerError as exc:
            return emit_envelope("find", False, {"error": str(exc)}, code=2)
        data["discovered"] = [d.to_json() for d in devices]
        targets += [d.ip_address for d in devices if d.ip_address]

    seen: list[str] = []
    states: list[SpeakerState] = []
    for ip in targets:
        if ip in seen:
            continue
        seen.append(ip)
        states.append(speaker_state(ip, service, link))
    data["speakers"] = [state.to_json() for state in states]
    ok = bool(states) and all(s.verdict != SpeakerVerdict.NOT_ANSWERING for s in states)
    if not states:
        data["next"] = NOTHING_FOUND_NEXT
    elif not ok:
        data["next"] = ("At least one speaker did not answer. Ask the owner to press a button on "
                        "it, then run this again.")
    return emit_envelope("find", ok, data)


if __name__ == "__main__":
    sys.exit(main())
