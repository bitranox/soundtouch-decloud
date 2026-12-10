"""Tests for how a speaker's state is turned into one verdict and one sentence for the owner."""
import dataclasses
import json
import threading
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import soundtouch_core as C
import soundtouch_find as F
import soundtouch_onboard as O
from soundtouch_core import (
    API_PORT,
    SSH_PORT,
    TELNET_PORT,
    ClockState,
    ClockVerdict,
    RadioSource,
    RadioSources,
    RegistryCheck,
    RegistryVerdict,
    ServiceUrls,
    TelnetReply,
    UrlField,
    service_urls,
)

READY_SOURCES = {"TUNEIN": "READY", "LOCAL_INTERNET_RADIO": "READY", "RADIO_BROWSER": "READY"}
OPEN_PORTS = {SSH_PORT: False, TELNET_PORT: True, API_PORT: True}
CLOUD = {"bmxRegistryUrl": "https://x.bose.io/y"}
SERVICE = "http://192.0.2.10:8000"
MIGRATED = {field.value: value for field, value in service_urls(SERVICE).values.items()}


def _sources(statuses: Mapping[str, str] | None = None) -> RadioSources:
    return RadioSources({RadioSource(k): v for k, v in (statuses or READY_SOURCES).items()})


def _urls(values: Mapping[str, str]) -> ServiceUrls:
    return ServiceUrls({UrlField(k): v for k, v in values.items()})


def _state(*, ports: Mapping[int, bool] | None = None,
           cloud_leftovers: Mapping[str, str] | None = None, account: str = "1234567",
           sources: Mapping[str, str] | None = None, preset_count: int = 6,
           registry: RegistryCheck | None = None, clock: ClockState | None = None,
           registry_verdict_word: str | None = None, clock_verdict_word: str | None = None,
           clock_reading: str | None = None) -> F.SpeakerState:
    """A fully healthy answering speaker, with the named parts swapped."""
    if registry_verdict_word is not None:
        registry = RegistryCheck(verdict=RegistryVerdict(registry_verdict_word))
    if clock_verdict_word is not None:
        clock = ClockState(ClockVerdict(clock_verdict_word), clock_reading)
    return F.SpeakerState(
        ip="192.0.2.31", ports=OPEN_PORTS if ports is None else ports,
        info=F.DeviceInfo(name="Room1", device_id="AABBCC0000A1", account=account),
        urls=_urls(MIGRATED | dict(cloud_leftovers or {})), cloud_leftovers=_urls(cloud_leftovers or {}),
        registry=registry, sources=_sources(sources), preset_count=preset_count, clock=clock)


def test_a_speaker_that_does_not_answer_is_not_answering() -> None:
    assert F.classify(_state(ports={API_PORT: False, TELNET_PORT: False, SSH_PORT: False})) == F.SpeakerVerdict.NOT_ANSWERING


def test_cloud_urls_mean_it_needs_migration() -> None:
    assert F.classify(_state(cloud_leftovers=CLOUD)) == F.SpeakerVerdict.NEEDS_MIGRATION


def test_no_account_is_reported_before_blaming_the_sources() -> None:
    """Without an account the speaker never contacts the service at all, so it outranks sources."""
    assert F.classify(_state(account="", sources={"TUNEIN": "ABSENT"})) == F.SpeakerVerdict.NEEDS_ACCOUNT


FIRMWARE_20_SOURCES = {"TUNEIN": "READY", "LOCAL_INTERNET_RADIO": "READY"}


def test_an_empty_account_with_radio_ready_is_not_needs_account() -> None:
    """The firmware-20 Wireless Link Adapter leaves margeAccountUUID empty while bound; its radio
    sources reading READY is the binding, because without an account they never mount."""
    state = _state(account="", sources=FIRMWARE_20_SOURCES)
    assert F.classify(state) == F.SpeakerVerdict.READY


def test_an_inferred_account_still_runs_the_later_checks() -> None:
    state = _state(account="", sources=FIRMWARE_20_SOURCES, preset_count=0)
    assert F.classify(state) == F.SpeakerVerdict.NEEDS_PRESETS


def test_an_empty_account_without_local_radio_is_still_needs_account() -> None:
    state = _state(account="", sources={"TUNEIN": "READY", "LOCAL_INTERNET_RADIO": "ABSENT"})
    assert F.classify(state) == F.SpeakerVerdict.NEEDS_ACCOUNT


def test_the_json_says_when_the_account_was_inferred() -> None:
    body = _state(account="", sources=FIRMWARE_20_SOURCES).to_json()
    assert body["account"] == ""
    assert body["account_inferred"] == "radio READY although /info names no account"


def test_a_bound_speaker_carries_no_inferred_account() -> None:
    assert "account_inferred" not in _state().to_json()


ADAPTER_INFO = ('<?xml version="1.0" encoding="UTF-8" ?><info deviceID="00005E0053AE">'
                "<name>Wohnzimmer</name><type>SoundTouch Wireless Link Adapter</type>"
                "<margeAccountUUID>{account}</margeAccountUUID><components /></info>")


@pytest.mark.parametrize("account", ["", "\n", "  \n "])
def test_an_empty_or_blank_account_tag_reads_as_no_account(account: str) -> None:
    info = F.parse_info(ADAPTER_INFO.format(account=account))
    assert info.account == ""
    assert info.device_id == "00005E0053AE"


def test_unmounted_sources_are_their_own_verdict() -> None:
    assert F.classify(_state(sources={"TUNEIN": "READY", "LOCAL_INTERNET_RADIO": "ABSENT",
                                      "RADIO_BROWSER": "READY"})) == F.SpeakerVerdict.SOURCES_NOT_READY


def test_no_presets_is_its_own_verdict() -> None:
    assert F.classify(_state(preset_count=0)) == F.SpeakerVerdict.NEEDS_PRESETS


def test_a_working_speaker_is_ready() -> None:
    assert F.classify(_state()) == F.SpeakerVerdict.READY


def test_every_verdict_has_owner_facing_advice() -> None:
    for verdict in F.SpeakerVerdict:
        text = F.describe_state(verdict)
        assert text != verdict and len(text) > 20


def test_the_not_answering_advice_tells_the_owner_to_wake_it() -> None:
    """The commonest cause is a speaker idling, and pressing a button is the cheapest fix."""
    assert "press a button" in F.describe_state(F.SpeakerVerdict.NOT_ANSWERING).lower()


def test_the_sources_advice_gives_a_real_wait() -> None:
    assert "90" in F.describe_state(F.SpeakerVerdict.SOURCES_NOT_READY)


def test_a_clock_left_in_2015_is_named_rather_than_called_ready() -> None:
    """Everything else green and no sound from any https station: the clock is the fault."""
    assert F.classify(_state(clock_verdict_word="wrong", clock_reading="2015-07-06 20:36:50")) \
        == F.SpeakerVerdict.CLOCK_WRONG


def test_a_clock_that_could_not_be_read_changes_no_verdict() -> None:
    """A speaker that answered nothing about its clock must not be reported as broken."""
    assert F.classify(_state(clock_verdict_word="unknown")) == F.SpeakerVerdict.READY


def test_a_structural_fault_outranks_a_wrong_clock() -> None:
    """Rewriting the service URLs comes first; the clock cannot be judged from a migrated box."""
    assert F.classify(_state(cloud_leftovers=CLOUD,
                             clock_verdict_word="wrong", clock_reading="2015-07-06 20:36:50")) \
        == F.SpeakerVerdict.NEEDS_MIGRATION


def test_the_clock_advice_names_the_symptom_and_the_repair() -> None:
    text = F.describe_state(F.SpeakerVerdict.CLOCK_WRONG).lower()
    assert "https" in text or "internet radio" in text
    assert text != "clock-wrong" and len(text) > 20


def test_a_registry_sending_the_speaker_elsewhere_is_named() -> None:
    """Every URL reads migrated, sources read READY, and radio is broken: only this says why."""
    assert F.classify(_state(registry_verdict_word="foreign")) == F.SpeakerVerdict.REGISTRY_FOREIGN


def test_the_registry_fault_ranks_below_migration_and_above_everything_else() -> None:
    assert F.classify(_state(registry_verdict_word="foreign",
                             cloud_leftovers=CLOUD)) == F.SpeakerVerdict.NEEDS_MIGRATION
    assert F.classify(_state(registry_verdict_word="foreign", account="")) == F.SpeakerVerdict.REGISTRY_FOREIGN


def test_a_dns_mode_registry_leaves_the_verdict_alone() -> None:
    """DNS mode names the Bose cloud on purpose. (An unreadable registry is not ready: see
    test_an_unreadable_registry_is_not_ready.)"""
    assert F.classify(_state(registry_verdict_word="dns-mode")) == F.SpeakerVerdict.READY
    assert F.classify(_state(registry_verdict_word="unreadable")) == F.SpeakerVerdict.UNREADABLE


def test_the_registry_advice_names_the_file_that_causes_it() -> None:
    assert "settings.json" in F.describe_state(F.SpeakerVerdict.REGISTRY_FOREIGN)


def test_the_registry_advice_says_the_speakers_must_restart() -> None:
    """A fixed registry is invisible to a speaker until it reboots; every check reads ok before."""
    assert "restart every speaker" in F.describe_state(F.SpeakerVerdict.REGISTRY_FOREIGN)


# A speaker migrated to SERVICE: all four fields, each on its own block as getpdo prints them.
GETPDO_OURS = ("CurrentSystemConfiguration {\n"
               + "".join(f'  {field} {{\n    text: "{value}"\n  }}\n' for field, value in MIGRATED.items())
               + "}")


def _registry_body(host: str) -> str:
    return json.dumps({"bmx_services": [
        {"id": {"name": "TUNEIN"}, "baseUrl": f"{host}/bmx/tunein"},
        {"id": {"name": "LOCAL_INTERNET_RADIO"},
         "baseUrl": f"{host}/core02/svc-bmx-adapter-orion/prod/orion"}]})


def _fake_speaker(monkeypatch: pytest.MonkeyPatch, registry_host: str) -> list[str]:
    fetched: list[str] = []

    def get(url: str, timeout: float = 8.0) -> str:
        fetched.append(url)
        if url.endswith("/bmx/registry/v1/services"):
            return _registry_body(registry_host)
        if url.endswith("/info"):
            return "<info deviceID=\"AABBCC0000A1\"><name>Room1</name><margeAccountUUID>1</margeAccountUUID></info>"
        if url.endswith("/sources"):
            return "".join(f'<sourceItem source="{s}" status="READY" />' for s in READY_SOURCES)
        return "<presets>" + '<preset id="1"><ContentItem location="/station?data=x" /></preset>' * 6 + "</presets>"

    def port_open(*_a: object, **_k: object) -> bool:
        return True

    def telnet_run(_ip: str, cmds: list[str]) -> list[TelnetReply]:
        return [TelnetReply(cmd=cmds[0], reply=GETPDO_OURS, complete=True)]

    def http_date_header(_ip: str) -> str | None:
        return None

    monkeypatch.setattr(F, "port_open", port_open)
    monkeypatch.setattr(F, "http_get", get)
    monkeypatch.setattr(F, "telnet_run", telnet_run)
    monkeypatch.setattr(F, "http_date_header", http_date_header)
    return fetched


def test_speaker_state_reads_the_registry_the_speaker_itself_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = _fake_speaker(monkeypatch, "http://192.0.2.99:8000")
    state = F.speaker_state("192.0.2.31")
    assert "http://192.0.2.10:8000/bmx/registry/v1/services" in fetched
    assert state.verdict == F.SpeakerVerdict.REGISTRY_FOREIGN
    assert state.registry is not None and state.registry.advertised is not None
    assert state.registry.advertised["TUNEIN"].startswith("http://192.0.2.99:8000")


def test_speaker_state_with_its_own_registry_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_speaker(monkeypatch, "http://192.0.2.10:8000")
    assert F.speaker_state("192.0.2.31").verdict == F.SpeakerVerdict.READY


def test_a_speaker_without_radio_browser_is_ready() -> None:
    """The Wireless Link Adapter never lists RADIO_BROWSER; an unlisted source is not a loading one."""
    assert F.classify(_state(sources={"TUNEIN": "READY", "LOCAL_INTERNET_RADIO": "READY",
                                      "RADIO_BROWSER": "ABSENT"})) == F.SpeakerVerdict.READY


def test_an_unreadable_info_is_not_blamed_on_the_account() -> None:
    """The account was never read, so 'no account attached' would be a claim nothing supports."""
    state = F.SpeakerState(ip="192.0.2.31", ports=OPEN_PORTS, info_error="timed out",
                           sources=_sources(), preset_count=6)
    assert F.classify(state) == F.SpeakerVerdict.UNREADABLE
    assert json.loads(json.dumps(state.to_json()))["info_error"] == "timed out"


def _healthy_but(*, sources_error: str | None = None,
                 presets_error: str | None = None) -> F.SpeakerState:
    """A healthy answering speaker whose /sources or /presets read failed."""
    info = F.DeviceInfo(name="Room1", device_id="AABBCC0000A1", account="1234567")
    return F.SpeakerState(ip="192.0.2.31", ports=OPEN_PORTS, info=info,
                          sources=None if sources_error else _sources(), sources_error=sources_error,
                          preset_count=None if presets_error else 6, presets_error=presets_error)


def test_unreadable_presets_are_not_reported_as_no_presets() -> None:
    assert F.classify(_healthy_but(presets_error="timed out")) == F.SpeakerVerdict.UNREADABLE


def test_unreadable_sources_cannot_read_as_ready() -> None:
    assert F.classify(_healthy_but(sources_error="timed out")) == F.SpeakerVerdict.UNREADABLE


def test_a_migration_fault_still_outranks_an_unreadable_info() -> None:
    state = F.SpeakerState(ip="192.0.2.31", ports=OPEN_PORTS, info_error="timed out",
                           urls=_urls(CLOUD), cloud_leftovers=_urls(CLOUD))
    assert F.classify(state) == F.SpeakerVerdict.NEEDS_MIGRATION


# --- discovery through the service ----------------------------------------------------------


class _DeviceList(BaseHTTPRequestHandler):
    """The service's /api/setup/devices endpoint, answering whatever body the test sets."""

    body = b"[]"
    url = ""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[type[_DeviceList]]:
    """A real HTTP server standing in for the service; the test sets the handler's body."""
    class Handler(_DeviceList):  # a fresh class per test, so one test's body never leaks
        pass

    handler = Handler
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    handler.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield handler
    server.shutdown()
    server.server_close()


def test_a_device_list_that_is_not_an_array_answers_with_an_envelope(
        service: type[_DeviceList], capsys: pytest.CaptureFixture[str]) -> None:
    service.body = b"42"
    rc = F.main(["--service", service.url])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["ok"] is False
    assert "not a JSON array" in out["data"]["error"]


def test_discovery_keeps_the_device_objects_and_skips_anything_else(
        service: type[_DeviceList], capsys: pytest.CaptureFixture[str]) -> None:
    """Entries with no address are listed but never probed, so no speaker is contacted here."""
    service.body = json.dumps([{"name": "Kitchen", "device_id": "A0F6", "ip_address": ""},
                               "not-an-object", 7]).encode()
    F.main(["--service", service.url])
    out = json.loads(capsys.readouterr().out)
    assert out["data"]["discovered"] == [
        {"name": "Kitchen", "device_id": "A0F6", "ip": ""}]


@pytest.mark.parametrize("body", [[], [{"name": "Kitchen", "device_id": "A0F6", "ip_address": ""}]],
                         ids=["empty-list", "no-address"])
def test_no_speaker_found_yet_is_not_told_a_speaker_did_not_answer(
        body: list[object], service: type[_DeviceList], capsys: pytest.CaptureFixture[str]) -> None:
    """A fresh service has found nothing yet, which is normal during onboarding: there is no
    speaker to press a button on, so the next step is discovery or --ip, not a silent speaker."""
    service.body = json.dumps(body).encode()
    rc = F.main(["--service", service.url])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False and out["data"]["speakers"] == []
    nxt = out["data"]["next"]
    assert "No speaker" in nxt and "--ip" in nxt
    assert "did not answer" not in nxt


def test_parse_info_unescapes_the_speaker_name() -> None:
    raw = '<info deviceID="AABBCC0000A1"><name>Kitchen &amp; Dining</name></info>'
    assert F.parse_info(raw).name == "Kitchen & Dining"


# --- a speaker is not ready on a read that never happened -----------------------------------


def test_a_failed_telnet_read_is_not_ready() -> None:
    """Port 17000 refused or reset: the service URLs were never read, so 'ready' claims nothing."""
    state = dataclasses.replace(_state(), urls=None, cloud_leftovers=None, telnet_error="refused")
    assert F.classify(state) == F.SpeakerVerdict.UNREADABLE


def test_an_unreadable_registry_is_not_ready() -> None:
    """The registry the speaker uses names where its radio comes from; not reading it is not ok."""
    state = _state(registry=RegistryCheck(verdict=RegistryVerdict.UNREADABLE, error="timed out"))
    assert F.classify(state) == F.SpeakerVerdict.UNREADABLE


def test_a_closed_diagnostic_port_is_named_in_the_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_speaker(monkeypatch, "http://192.0.2.10:8000")

    def port_open(_ip: str, port: int, timeout: float = 3.0) -> bool:
        return port != TELNET_PORT
    monkeypatch.setattr(F, "port_open", port_open)
    state = F.speaker_state("192.0.2.31")
    out = state.to_json()
    assert out["verdict"] == "unreadable"
    assert "17000" in str(out["telnet_error"])
    assert "service URLs" in str(out["not_read"])


def test_a_speaker_pointing_at_another_service_than_the_one_given_is_not_ready(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Migrated to an old local service: no cloud URL left and its sources still READY until the
    next reboot, so only a comparison with the service given can tell."""
    _fake_speaker(monkeypatch, "http://192.0.2.10:8000")
    state = F.speaker_state("192.0.2.31", service="http://192.0.2.20:8000")
    out = state.to_json()
    assert out["verdict"] == "other-service"
    assert "bmxRegistryUrl" in str(out["other_service"])


def test_the_service_given_to_find_reaches_every_speaker(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _fake_speaker(monkeypatch, "http://192.0.2.10:8000")

    def get(url: str, timeout: float = 8.0) -> str:
        if url.endswith("/api/setup/devices"):
            return "[]"
        return real_get(url, timeout)
    real_get = F.http_get
    monkeypatch.setattr(F, "http_get", get)
    F.main(["--service", "http://192.0.2.20:8000", "--ip", "192.0.2.31"])
    speaker = json.loads(capsys.readouterr().out)["data"]["speakers"][0]
    assert speaker["verdict"] == "other-service"


# --- main: a silent speaker, dedupe, and probing what discovery found (R5-5) -----------------


def _silent_ports(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every port closed, so no speaker is contacted; returns the addresses that were probed."""
    probed: list[str] = []

    def port_open(ip: str, _port: int, timeout: float = 3.0) -> bool:
        probed.append(ip)
        return False
    monkeypatch.setattr(F, "port_open", port_open)
    return probed


def test_a_speaker_that_does_not_answer_makes_find_a_no(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _silent_ports(monkeypatch)
    rc = F.main(["--ip", "192.0.2.31"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False
    assert out["data"]["speakers"][0]["verdict"] == "not-answering"
    assert "press a button" in out["data"]["next"]


def test_discovered_speakers_are_probed_once_each(
        service: type[_DeviceList], monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    """Listed twice by the service and given again with --ip: one speaker, one probe round."""
    service.body = json.dumps([
        {"name": "Kitchen", "device_id": "A1", "ip_address": "192.0.2.31"},
        {"name": "Kitchen", "device_id": "A1", "ip_address": "192.0.2.31"},
        {"name": "Office", "device_id": "B2", "ip_address": "192.0.2.32"}]).encode()
    probed = _silent_ports(monkeypatch)
    F.main(["--service", service.url, "--ip", "192.0.2.31"])
    out = json.loads(capsys.readouterr().out)
    assert [s["ip"] for s in out["data"]["speakers"]] == ["192.0.2.31", "192.0.2.32"]
    assert sorted(set(probed)) == ["192.0.2.31", "192.0.2.32"]
    assert len(probed) == 2  # the API port only: a speaker it refuses is not probed further


# --- a speaker whose API port is closed costs one probe, not three (R7-2) -----------------------


def test_a_dead_speaker_is_probed_on_its_api_port_only(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Each probe of a dead LAN host waits out its timeout; 22 and 17000 decide nothing once 8090
    is closed, so they are not asked, and `ports` says so with null rather than a false nobody
    measured."""
    asked: list[int] = []

    def port_open(_ip: str, port: int, timeout: float = 3.0) -> bool:
        asked.append(port)
        return False
    monkeypatch.setattr(F, "port_open", port_open)
    F.main(["--ip", "192.0.2.31"])
    speaker = json.loads(capsys.readouterr().out)["data"]["speakers"][0]
    assert asked == [API_PORT]
    assert speaker["ports"] == {"22": None, "17000": None, "8090": False}
    assert speaker["verdict"] == "not-answering"


def test_a_live_speaker_still_reports_all_three_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_speaker(monkeypatch, "http://192.0.2.10:8000")
    out = F.speaker_state("192.0.2.31").to_json()
    assert out["ports"] == {"22": True, "17000": True, "8090": True}


# --- one rule for "the URLs are done", shared with onboard (R8-3) ------------------------------

def _with_urls(values: Mapping[str, str], service: str | None = None) -> F.SpeakerState:
    urls = _urls(values)
    return dataclasses.replace(_state(), urls=urls, cloud_leftovers=urls.cloud_leftovers(),
                               expected=None if service is None else service_urls(service))


INJECTED = MIGRATED | {"margeServerUrl": MIGRATED["margeServerUrl"] + ";touch /tmp/remote_services"}
MISSING_STATS = {k: v for k, v in MIGRATED.items() if k != "statsServerUrl"}


@pytest.mark.parametrize("values", [INJECTED, MISSING_STATS], ids=["injected", "missing"])
def test_a_half_finished_migration_is_not_ready_and_names_the_fix(values: dict[str, str]) -> None:
    """Shell text left by enable-ssh, or a URL field the speaker does not carry: onboard calls
    either not migrated, so find must not call it ready."""
    state = _with_urls(values)
    assert F.classify(state) == F.SpeakerVerdict.NEEDS_MIGRATION
    assert "soundtouch_onboard.py migrate" in state.advice


@pytest.mark.parametrize(("values", "service"), [
    (MIGRATED, None), (MIGRATED, SERVICE), (MIGRATED, "http://192.0.2.20:8000"),
    (INJECTED, None), (INJECTED, SERVICE), (MISSING_STATS, None), (MISSING_STATS, SERVICE),
    (MIGRATED | CLOUD, None), ({}, None),
])
def test_find_and_onboard_agree_on_whether_the_urls_are_done(
        values: dict[str, str], service: str | None) -> None:
    state = _with_urls(values, service)
    url_verdicts = {F.SpeakerVerdict.NEEDS_MIGRATION, F.SpeakerVerdict.OTHER_SERVICE}
    assert (F.classify(state) in url_verdicts) == (not O.migration_verdict(_urls(values), service).ok)


# --- unreadable says WHY, and advises a restart only where booting explains it (R9-2) ----------


def _closed_17000() -> F.SpeakerState:
    """A hardened or --close-17000 speaker: everything over HTTP answers, the URLs cannot be read."""
    return dataclasses.replace(
        _state(ports={SSH_PORT: True, TELNET_PORT: False, API_PORT: True}),
        urls=None, cloud_leftovers=None, registry=None,
        telnet_error=f"diagnostic port {TELNET_PORT} closed, so the service URLs were not read")


def test_a_closed_diagnostic_port_is_not_blamed_on_booting() -> None:
    state = _closed_17000()
    assert state.verdict == F.SpeakerVerdict.UNREADABLE
    advice = state.advice
    assert "17000" in advice and "closed" in advice
    assert "restart" not in advice.lower() and "90 seconds" not in advice


def test_an_unfetchable_registry_points_at_the_service_not_the_speaker() -> None:
    state = _state(registry=RegistryCheck(verdict=RegistryVerdict.UNREADABLE,
                                          error="connection refused"))
    assert state.verdict == F.SpeakerVerdict.UNREADABLE
    advice = state.advice
    assert "soundtouch_service.py health" in advice
    assert "restart" not in advice.lower() and "90 seconds" not in advice


def test_a_read_that_failed_while_booting_still_advises_the_wait() -> None:
    state = _healthy_but(sources_error="timed out")
    assert state.verdict == F.SpeakerVerdict.UNREADABLE
    assert "90 seconds" in state.advice and "sources" in state.advice


def test_each_cause_of_an_unreadable_speaker_gets_its_own_advice() -> None:
    state = dataclasses.replace(_closed_17000(), presets_error="timed out", preset_count=None)
    advice = state.advice
    assert "17000" in advice and "90 seconds" in advice and "presets" in advice


# --- a malformed URL on one speaker or in its registry does not end the survey (R8-8, R1-6) ----

HEALTHY_IP, ODD_IP = "192.0.2.31", "192.0.2.32"
ODD_REGISTRY = "http://192.0.2.11:8000/bmx/registry/v1/services"


def _getpdo(registry_url: str) -> str:
    values = MIGRATED | {UrlField.BMX_REGISTRY.value: registry_url}
    return ("CurrentSystemConfiguration {\n"
            + "".join(f'  {field} {{\n    text: "{value}"\n  }}\n' for field, value in values.items())
            + "}")


def _survey_link(odd_registry_url: str, odd_registry_body: str) -> C.SpeakerLink:
    """Two speakers: HEALTHY_IP fully set up, ODD_IP reading `odd_registry_url` as its registry.

    Every URL the fake does not know goes to the REAL http_get, so a URL urllib cannot even parse
    fails there exactly as it does on a LAN; it never gets as far as connecting.
    """
    registries = {MIGRATED[UrlField.BMX_REGISTRY.value]: _registry_body(SERVICE),
                  ODD_REGISTRY: odd_registry_body}
    speaker = {"/info": '<info deviceID="AABBCC0000A1"><name>Room1</name>'
                        "<margeAccountUUID>1</margeAccountUUID></info>",
               "/sources": "".join(f'<sourceItem source="{s}" status="READY" />' for s in READY_SOURCES),
               "/presets": "<presets>" + '<preset id="1"><ContentItem location="/s" /></preset>' * 6
                           + "</presets>"}

    def get(url: str, /) -> str:
        if url in registries:
            return registries[url]
        for path, body in speaker.items():
            if url.endswith(f":{API_PORT}{path}"):
                return body
        return C.http_get(url)

    def telnet(ip: str, cmds: list[str]) -> list[TelnetReply]:
        registry_url = odd_registry_url if ip == ODD_IP else MIGRATED[UrlField.BMX_REGISTRY.value]
        return [TelnetReply(cmd=cmds[0], reply=_getpdo(registry_url), complete=True)]

    def no_post(_ip: str, _path: str, _body: str) -> None:
        raise AssertionError("find never writes")

    def port_open(_ip: str, _port: int, /, timeout: float = 3.0) -> bool:
        return True

    return C.SpeakerLink(get=get, get_any_status=get, post=no_post, telnet=telnet,
                         port_open=port_open, date_header=lambda _ip: None)


@pytest.mark.parametrize(("odd_registry_url", "odd_body", "speaker_verdict", "registry_verdict"), [
    ("http://[zz]/bmx/registry/v1/services", "", "unreadable", "unreadable"),
    (ODD_REGISTRY, _registry_body("http://a:abc"), "registry-foreign", "foreign"),
    (ODD_REGISTRY, _registry_body("http://[zz]"), "registry-foreign", "foreign"),
], ids=["registry-url-bad-ipv6", "advertised-port-not-a-number", "advertised-bad-ipv6"])
def test_a_malformed_url_ends_in_an_envelope_and_the_other_speakers_are_still_reported(
        odd_registry_url: str, odd_body: str, speaker_verdict: str, registry_verdict: str,
        capsys: pytest.CaptureFixture[str]) -> None:
    rc = F.run(["--ip", HEALTHY_IP, "--ip", ODD_IP], link=_survey_link(odd_registry_url, odd_body))
    out = json.loads(capsys.readouterr().out)
    speakers = {s["ip"]: s for s in out["data"]["speakers"]}
    assert rc == 0 and out["ok"] is True
    assert speakers[HEALTHY_IP]["verdict"] == "ready"
    assert speakers[ODD_IP]["verdict"] == speaker_verdict
    assert speakers[ODD_IP]["registry"]["verdict"] == registry_verdict
