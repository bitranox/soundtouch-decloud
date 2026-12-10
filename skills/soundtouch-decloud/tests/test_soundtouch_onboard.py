"""Tests for the migration verdict and the reboot proof."""
import json
import threading
from collections.abc import Callable, Iterator
from typing import Any
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import soundtouch_onboard as O
from soundtouch_core import (API_PORT, ServiceUrls, TelnetReply, UrlField, http_date_header,
                             json_object, port_open, telnet_run)

LOCAL = {UrlField.MARGE: "http://192.0.2.10:8000",
         UrlField.STATS: "http://192.0.2.10:8000",
         UrlField.SW_UPDATE: "http://192.0.2.10:8000/updates/soundtouch",
         UrlField.BMX_REGISTRY: "http://192.0.2.10:8000/bmx/registry/v1/services"}


def _urls(**changes: str | None) -> ServiceUrls:
    """The fully local speaker with fields replaced; a value of None drops the field."""
    merged = dict(LOCAL)
    for name, value in changes.items():
        field = UrlField(name)
        if value is None:
            del merged[field]
        else:
            merged[field] = value
    return ServiceUrls(merged)


def _port_always(answer: bool) -> Callable[..., bool]:
    """A port_open stand-in answering the same for every host and port."""
    def port_open(*_args: object, **_kwargs: object) -> bool:
        return answer
    return port_open


def _no_sleep(_seconds: float) -> None:
    """A time.sleep stand-in that returns at once."""


def test_a_fully_local_speaker_passes() -> None:
    assert O.migration_verdict(_urls()).ok is True


def test_one_cloud_url_fails_even_though_the_others_are_local() -> None:
    """This is the case that looks migrated and plays nothing."""
    urls = _urls(bmxRegistryUrl="https://content.api.bose.io/bmx/registry/v1/services")
    verdict = O.migration_verdict(urls)
    assert verdict.ok is False
    leftovers = json_object(verdict.to_json()["cloud_leftovers"])
    assert leftovers is not None
    assert "bmxRegistryUrl" in leftovers


def test_leftover_injection_fails_even_when_no_cloud_url_remains() -> None:
    urls = _urls(margeServerUrl="http://192.0.2.10:8000;touch /tmp/remote_services")
    verdict = O.migration_verdict(urls)
    assert verdict.ok is False
    injected = json_object(verdict.to_json()["still_injected"])
    assert injected is not None
    assert "margeServerUrl" in injected


def test_a_missing_field_fails() -> None:
    verdict = O.migration_verdict(_urls(statsServerUrl=None))
    assert verdict.ok is False
    assert verdict.to_json()["missing"] == ["statsServerUrl"]


def test_an_empty_read_is_not_a_pass() -> None:
    """Reading nothing back must never look like a clean speaker."""
    assert O.migration_verdict(ServiceUrls({})).ok is False


def test_wait_down_returns_none_when_the_speaker_never_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wait that only checks for 'back up' reports success when the reboot never happened."""
    monkeypatch.setattr(O, "port_open", _port_always(True))
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    assert O.wait_down("192.0.2.31", limit=0.3) is None


def test_wait_down_measures_the_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(O, "port_open", _port_always(False))
    assert O.wait_down("192.0.2.31", limit=5) is not None


def test_wait_up_returns_none_when_it_never_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(O, "port_open", _port_always(False))
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    assert O.wait_up("192.0.2.31", limit=0.3) is None


def test_wait_up_measures_the_return_on_the_api_port(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []

    def port_open(_ip: str, port: int, timeout: float = 3.0) -> bool:
        asked.append(port)
        return True
    monkeypatch.setattr(O, "port_open", port_open)
    assert O.wait_up("192.0.2.31", limit=5) == 0.0
    assert asked == [O.API_PORT]


class FakeBox:
    """A speaker at its HTTP edge: a volume a reboot resets, and a now_playing a key changes."""

    def __init__(self, volume: int = 41, source: str = "STANDBY") -> None:
        self.volume = volume
        self.source = source
        self.keys: list[str] = []
        self.station = ""

    def get(self, url: str, timeout: float = 8.0) -> str:
        if url.endswith("/volume"):
            return f"<volume><targetvolume>{self.volume}</targetvolume><actualvolume>{self.volume}</actualvolume></volume>"
        if url.endswith("/sources"):
            return "".join(f'<sourceItem source="{s}" status="READY" />'
                           for s in ("TUNEIN", "LOCAL_INTERNET_RADIO", "RADIO_BROWSER"))
        return (f'<nowPlaying source="{self.source}"><itemName>{self.station}</itemName>'
                f"<playStatus>PLAY_STATE</playStatus></nowPlaying>")

    def post(self, ip: str, path: str, body: str) -> None:
        if path == "volume":
            self.volume = int(body.split(">", 1)[1].split("<", 1)[0])

    def key(self, ip: str, name: str, **_k: object) -> None:
        self.keys.append(name)
        if name == "POWER":
            self.source, self.station = "LOCAL_INTERNET_RADIO", "Last Station"
        elif name.startswith("PRESET_") and self.source != "STANDBY":
            self.station = "Example Radio"
        elif name.startswith("PRESET_"):
            # What the firmware does: a preset pressed in standby only wakes it onto its last station.
            self.source, self.station = "LOCAL_INTERNET_RADIO", "Last Station"


def _reset_volume(box: FakeBox) -> list[TelnetReply]:
    """What a reboot command does to the box: the volume falls back to the factory 10."""
    box.volume = 10
    return []


def _box(monkeypatch: pytest.MonkeyPatch, box: FakeBox, *, back: bool = True) -> None:
    monkeypatch.setattr(O, "http_get", box.get)
    monkeypatch.setattr(O, "http_get_any_status", box.get)  # the /now_playing reader
    monkeypatch.setattr(O, "_post", box.post)
    monkeypatch.setattr(O, "_key", box.key)

    def telnet_run(_ip: str, _cmds: list[str]) -> list[TelnetReply]:
        return _reset_volume(box)

    def wait_down(*_args: object, **_kwargs: object) -> float | None:
        return 4.0

    def wait_up(*_args: object, **_kwargs: object) -> float | None:
        return 60.0 if back else None

    monkeypatch.setattr(O, "telnet_run", telnet_run)
    monkeypatch.setattr(O, "wait_down", wait_down)
    monkeypatch.setattr(O, "wait_up", wait_up)
    monkeypatch.setattr(O.time, "sleep", _no_sleep)


def test_a_reboot_puts_the_volume_back(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Measured on two ST20s on 27.0.6: they came back from a reboot at volume 10, not their 41."""
    box = FakeBox(volume=41)
    _box(monkeypatch, box)
    assert O.main(["--ip", "192.0.2.31", "reboot", "--confirm"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert box.volume == 41
    assert (data["volume_before"], data["volume_after"]) == (41, 41)


def test_a_speaker_that_never_comes_back_is_pointed_at_its_new_address(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Measured: a speaker on plain DHCP came back on the next address, and the wait timed out."""
    _box(monkeypatch, FakeBox(), back=False)
    assert O.main(["--ip", "192.0.2.31", "reboot", "--confirm"]) == 1
    data = json.loads(capsys.readouterr().out)["data"]
    assert "soundtouch_find.py" in data["next"] and "DHCP" in data["next"]


def test_play_wakes_a_sleeping_speaker_before_pressing_the_preset(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Pressed in standby the preset only wakes the box onto its last station, which is not a proof."""
    box = FakeBox(source="STANDBY")
    _box(monkeypatch, box)
    rc = O.main(["--ip", "192.0.2.31", "play", "--preset", "2", "--expect", "Example Radio",
                 "--confirm", "--wait", "5"])
    assert box.keys == ["POWER", "PRESET_2"]
    assert rc == 0, capsys.readouterr().out


def test_play_on_an_awake_speaker_presses_only_the_preset(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox(source="LOCAL_INTERNET_RADIO")
    _box(monkeypatch, box)
    O.main(["--ip", "192.0.2.31", "play", "--preset", "2", "--expect", "Example Radio",
            "--confirm", "--wait", "5"])
    assert box.keys == ["PRESET_2"]


def test_an_unreadable_volume_before_the_reboot_does_not_fail_it(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox(volume=41)
    _box(monkeypatch, box)
    real_get = box.get
    calls = {"n": 0}

    def get(url: str, timeout: float = 8.0) -> str:
        if url.endswith("/volume") and calls["n"] == 0:
            calls["n"] += 1
            raise O.SpeakerError("busy")
        return real_get(url, timeout)
    monkeypatch.setattr(O, "http_get", get)
    assert O.main(["--ip", "192.0.2.31", "reboot", "--confirm"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["volume_before"] is None


def test_the_verdict_envelope_keeps_its_key_order() -> None:
    """The CLI contract: urls, cloud_leftovers, still_injected, missing, ok - in that order."""
    assert list(O.migration_verdict(_urls()).to_json()) == [
        "urls", "cloud_leftovers", "still_injected", "missing", "ok"]


def test_now_playing_defaults_when_the_speaker_leaves_fields_out() -> None:
    reading = O.parse_now_playing("<nowPlaying></nowPlaying>")
    assert (reading.source, reading.play_status, reading.item_name) == ("", "-", "-")
    assert not reading.is_standby and not reading.is_playing


SETUP_ERROR = ('<?xml version="1.0" encoding="UTF-8" ?><error value="1043" '
               'name="EVENT_IN_WRONG_STATE">NowPlaying not supported in current state: Inactive</error>')
SETUP_SOURCE = ('<nowPlaying deviceID="AABBCC0000A1" source="SETUP">'
                '<ContentItem source="SETUP" isPresetable="true" /></nowPlaying>')


@pytest.mark.parametrize("raw", [SETUP_ERROR, SETUP_SOURCE])
def test_both_shapes_of_a_speaker_stuck_in_setup_are_recognised(raw: str) -> None:
    assert O.parse_now_playing(raw).is_stuck_in_setup


def test_standby_is_not_stuck_in_setup() -> None:
    reading = O.parse_now_playing('<nowPlaying deviceID="AABBCC0000A1" source="STANDBY" />')
    assert reading.is_standby and not reading.is_stuck_in_setup


class _StuckSpeaker(BaseHTTPRequestHandler):
    """A speaker whose state machine is stuck in setup, answering /now_playing as the firmware
    does: status 500 WITH the document naming the fault. With `stuck_after_key` it answers like an
    awake speaker until the first key press."""

    stuck_after_key = False
    keys: list[str] = []

    def do_GET(self) -> None:
        stuck = not type(self).stuck_after_key or bool(type(self).keys)
        body = (SETUP_ERROR if stuck else
                '<nowPlaying source="LOCAL_INTERNET_RADIO"><itemName>Old</itemName>'
                "<playStatus>PLAY_STATE</playStatus></nowPlaying>").encode()
        self.send_response(500 if stuck else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        type(self).keys.append(self.rfile.read(length).decode())
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


def _serve_stuck(*, stuck_after_key: bool) -> Iterator[tuple[str, type[_StuckSpeaker]]]:
    ip = "127.0.0.11"
    handler = type("Handler", (_StuckSpeaker,), {"stuck_after_key": stuck_after_key, "keys": []})
    try:
        server = ThreadingHTTPServer((ip, API_PORT), handler)
    except OSError as exc:
        pytest.skip(f"cannot bind {ip}:{API_PORT}: {exc}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield ip, handler
    server.shutdown()
    server.server_close()


@pytest.fixture
def stuck_speaker() -> Iterator[tuple[str, type[_StuckSpeaker]]]:
    yield from _serve_stuck(stuck_after_key=False)


@pytest.fixture
def speaker_stuck_by_the_press() -> Iterator[tuple[str, type[_StuckSpeaker]]]:
    yield from _serve_stuck(stuck_after_key=True)


def _assert_reported_stuck(rc: int, out: dict[str, object]) -> dict[str, object]:
    data = json_object(out["data"])
    assert data is not None
    # 1, not 2: the speaker answered, and its answer is a definite "no".
    assert rc == 1 and out["ok"] is False
    assert data["stuck_in_setup"] is True
    note = str(data["note"])
    assert "POWER" in note and "troubleshooting.md" in note
    return data


def test_play_on_a_speaker_stuck_in_setup_says_so_and_presses_nothing(
        stuck_speaker: tuple[str, type[_StuckSpeaker]], capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    ip, handler = stuck_speaker
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    rc = O.main(["--ip", ip, "play", "--expect", "x", "--confirm", "--wait", "5"])
    _assert_reported_stuck(rc, json.loads(capsys.readouterr().out))
    assert handler.keys == []


def test_play_reports_a_speaker_that_falls_into_setup_after_the_press(
        speaker_stuck_by_the_press: tuple[str, type[_StuckSpeaker]],
        capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    ip, handler = speaker_stuck_by_the_press
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    rc = O.main(["--ip", ip, "play", "--preset", "2", "--expect", "x", "--confirm", "--wait", "5"])
    _assert_reported_stuck(rc, json.loads(capsys.readouterr().out))
    assert any("PRESET_2" in key for key in handler.keys)


class _RefusingSpeaker(BaseHTTPRequestHandler):
    """Answers reads like an awake speaker and refuses every POST, as a box mid-reboot can."""

    def do_GET(self) -> None:
        body = b'<nowPlaying deviceID="AABBCC0000A1" source="AUX"><playStatus>PLAY_STATE</playStatus></nowPlaying>'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def refusing_speaker() -> Iterator[str]:
    """A real HTTP server on the speaker API port of a spare loopback address."""
    ip = "127.0.0.9"
    try:
        server = ThreadingHTTPServer((ip, API_PORT), _RefusingSpeaker)
    except OSError as exc:
        pytest.skip(f"cannot bind {ip}:{API_PORT}: {exc}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield ip
    server.shutdown()
    server.server_close()


def test_a_refused_key_press_answers_with_an_envelope_not_a_traceback(
        refusing_speaker: str, capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    rc = O.main(["--ip", refusing_speaker, "play", "--expect", "x", "--confirm"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["ok"] is False and out["command"] == "play"
    # The refusal reaches the owner as the speaker's own answer, not as a generic failure.
    assert "/key" in out["data"]["error"] and "500" in out["data"]["error"]


# --- migrate and state through main ----------------------------------------------------------


def getpdo(urls: dict[UrlField, str]) -> str:
    """A getpdo CurrentSystemConfiguration reply as the speaker prints it: value on the next line."""
    body = "".join(f'  {field} {{\n    text: "{value}"\n  }}\n' for field, value in urls.items())
    return f"->getpdo CurrentSystemConfiguration\nCurrentSystemConfiguration {{\n{body}}}\n->"


class TelnetSpeaker:
    """The diagnostic port at its edge: records every command, answers getpdo with `urls`."""

    def __init__(self, urls: dict[UrlField, str], *, complete: bool = True) -> None:
        self.urls = urls
        self.complete = complete
        self.sent: list[str] = []

    def run(self, _ip: str, commands: list[str]) -> list[TelnetReply]:
        self.sent += commands
        return [TelnetReply(cmd=c, reply=getpdo(self.urls) if c.startswith("getpdo") else "->",
                            complete=self.complete) for c in commands]


def _migrate(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
             speaker: TelnetSpeaker, *argv: str) -> tuple[int, Any]:
    monkeypatch.setattr(O, "telnet_run", speaker.run)
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    rc = O.main(["--ip", "192.0.2.31", *argv])
    return rc, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("service", [
    'http://192.0.2.10:8000"\r\nsys reboot\r\n"$(reboot)',
    "http://192.0.2.10:8000/$(reboot)",
    "http://192.0.2.10:8000 ",
])
def test_migrate_refuses_a_service_address_that_is_not_scheme_host_port(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], service: str) -> None:
    """A quote or line break in --service is a second telnet command; nothing may be sent."""
    speaker = TelnetSpeaker(LOCAL)
    rc, out = _migrate(monkeypatch, capsys, speaker, "--service", service, "migrate", "--confirm")
    assert rc == 2 and out["ok"] is False
    assert "--service" in out["data"]["error"]
    assert speaker.sent == []


def test_migrate_writes_the_canonical_service_address(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = TelnetSpeaker(LOCAL)
    rc, out = _migrate(monkeypatch, capsys, speaker, "--service", "HTTP://192.0.2.10:8000/",
                       "migrate", "--confirm")
    assert rc == 0, out
    assert speaker.sent[0] == 'sys configuration margeServerUrl "http://192.0.2.10:8000"'


def test_migrate_is_a_no_when_the_read_back_names_another_service(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A write that did not land on a speaker that already pointed at an OLD local service reads
    back with no cloud URL, no shell text and no missing field: only the address gives it away."""
    old = {field: value.replace("192.0.2.10", "192.0.2.99") for field, value in LOCAL.items()}
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(old),
                       "--service", "http://192.0.2.10:8000", "migrate", "--confirm")
    assert rc == 1 and out["ok"] is False
    wrong = out["data"]["not_as_written"]
    assert wrong["margeServerUrl"] == {"want": "http://192.0.2.10:8000",
                                       "have": "http://192.0.2.99:8000"}


def test_state_with_a_service_judges_the_urls_against_it(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox()
    monkeypatch.setattr(O, "http_get", box.get)
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(LOCAL),
                       "--service", "http://192.0.2.20:8000", "state")
    assert rc == 1 and set(out["data"]["not_as_written"]) == set(UrlField)


def test_the_verdict_against_a_service_adds_not_as_written_before_ok() -> None:
    verdict = O.migration_verdict(_urls(), "http://192.0.2.10:8000")
    assert list(verdict.to_json()) == [
        "urls", "cloud_leftovers", "still_injected", "missing", "not_as_written", "ok"]
    assert verdict.ok is True


def test_now_playing_unescapes_the_station_name() -> None:
    """The speaker answers in XML, so a name with '&' arrives as '&amp;' and never equals --expect."""
    raw = ('<nowPlaying source="LOCAL_INTERNET_RADIO"><itemName>Rock &amp; Roll &lt;FM&gt;</itemName>'
           "<playStatus>PLAY_STATE</playStatus></nowPlaying>")
    assert O.parse_now_playing(raw).item_name == "Rock & Roll <FM>"


def test_play_matches_a_station_name_holding_an_ampersand(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox(source="LOCAL_INTERNET_RADIO")
    _box(monkeypatch, box)
    real_key = box.key

    def key(ip: str, name: str, **_k: object) -> None:
        real_key(ip, name)
        box.station = "Rock &amp; Roll"
    monkeypatch.setattr(O, "_key", key)
    rc = O.main(["--ip", "192.0.2.31", "play", "--preset", "2", "--expect", "Rock & Roll",
                 "--confirm", "--wait", "5"])
    assert rc == 0, capsys.readouterr().out


# --- play proves the PRESS, not whatever was already playing ----------------------------------


def _ignore_keys(monkeypatch: pytest.MonkeyPatch, box: FakeBox) -> None:
    """A press that reaches nothing: the key is recorded, the speaker plays on unchanged."""
    def key(_ip: str, name: str, **_k: object) -> None:
        box.keys.append(name)
    monkeypatch.setattr(O, "_key", key)


def test_a_station_already_playing_before_the_press_is_no_proof(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox(source="LOCAL_INTERNET_RADIO")
    box.station = "Example Radio"
    _box(monkeypatch, box)
    _ignore_keys(monkeypatch, box)
    rc = O.main(["--ip", "192.0.2.31", "play", "--preset", "2", "--expect", "Example Radio",
                 "--confirm", "--wait", "0.3"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False
    assert out["data"]["before"] == "Example Radio/PLAY_STATE"


def test_the_preset_already_playing_counts_when_the_button_holds_exactly_it(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Pressing the button of the station that plays changes nothing on screen; the stored preset
    naming exactly that station is what proves the button holds it."""
    box = FakeBox(source="LOCAL_INTERNET_RADIO")
    box.station = "Example Radio"
    _box(monkeypatch, box)
    _ignore_keys(monkeypatch, box)
    real_get = box.get

    def get(url: str, timeout: float = 8.0) -> str:
        if url.endswith("/presets"):
            return ('<presets><preset id="2"><ContentItem source="LOCAL_INTERNET_RADIO" '
                    'type="stationurl" location="/station?data=x"><itemName>Example Radio'
                    "</itemName></ContentItem></preset></presets>")
        return real_get(url, timeout)
    monkeypatch.setattr(O, "http_get", get)
    rc = O.main(["--ip", "192.0.2.31", "play", "--preset", "2", "--expect", "Example Radio",
                 "--confirm", "--wait", "5"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["data"]["proof"] == "preset-name"


def test_a_press_that_changes_the_station_is_proof(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox(source="LOCAL_INTERNET_RADIO")
    box.station = "Other Radio"
    _box(monkeypatch, box)
    rc = O.main(["--ip", "192.0.2.31", "play", "--preset", "2", "--expect", "Example Radio",
                 "--confirm", "--wait", "5"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["data"]["proof"] == "changed"


# --- nothing that changes a speaker runs without --confirm (R5-1) ----------------------------


class RecordingBox(FakeBox):
    """FakeBox that also counts every POST and answers /info with a bound account."""

    def __init__(self) -> None:
        super().__init__(source="LOCAL_INTERNET_RADIO")
        self.posts: list[str] = []

    def get(self, url: str, timeout: float = 8.0) -> str:
        if url.endswith("/info"):
            return "<info><margeAccountUUID>1234567</margeAccountUUID></info>"
        return super().get(url, timeout)

    def post(self, ip: str, path: str, body: str) -> None:
        self.posts.append(path)
        super().post(ip, path, body)


def _port_closed(_ip: str, _port: int, timeout: float = 3.0) -> bool:
    return False


@pytest.mark.parametrize("argv", [
    ["--service", "http://192.0.2.10:8000", "migrate"],
    ["reboot"],
    ["--service", "http://192.0.2.10:8000", "enable-ssh"],
])
def test_a_change_without_confirm_sends_nothing(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    box = RecordingBox()
    speaker = TelnetSpeaker(LOCAL)
    _box(monkeypatch, box)
    monkeypatch.setattr(O, "telnet_run", speaker.run)
    monkeypatch.setattr(O, "port_open", _port_closed)
    rc = O.main(["--ip", "192.0.2.31", *argv])
    out = json.loads(capsys.readouterr().out)
    assert (rc, out["ok"]) == (1, False)
    assert "--confirm" in json.dumps(out["data"])
    assert (speaker.sent, box.posts, box.keys) == ([], [], [])


# --- migrate and state, the read-back judged through main (R5-2) -----------------------------


def test_migrate_with_a_truncated_reply_is_a_no(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A reply that never reached the prompt may have been cut before the speaker took it."""
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(LOCAL, complete=False),
                       "--service", "http://192.0.2.10:8000", "migrate", "--confirm")
    assert rc == 1 and out["ok"] is False
    assert out["data"]["truncated_replies"]


def test_migrate_with_a_cloud_url_left_in_the_read_back_is_a_no(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    left = dict(LOCAL) | {UrlField.STATS: "https://events.api.bosecm.com"}
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(left),
                       "--service", "http://192.0.2.10:8000", "migrate", "--confirm")
    assert rc == 1 and out["ok"] is False
    assert out["data"]["cloud_leftovers"] == {"statsServerUrl": "https://events.api.bosecm.com"}


def test_migrate_whose_read_back_is_exactly_what_was_written_is_a_yes(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(LOCAL),
                       "--service", "http://192.0.2.10:8000", "migrate", "--confirm")
    assert rc == 0 and out["ok"] is True and out["data"]["not_as_written"] == {}


def test_state_with_a_cloud_url_left_is_a_no(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox()
    monkeypatch.setattr(O, "http_get", box.get)
    left = dict(LOCAL) | {UrlField.BMX_REGISTRY: "https://content.api.bose.io/bmx/registry/v1/services"}
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(left), "state")
    assert rc == 1 and out["ok"] is False
    assert "bmxRegistryUrl" in out["data"]["cloud_leftovers"]


def test_state_of_a_fully_local_speaker_is_a_yes(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox()
    monkeypatch.setattr(O, "http_get", box.get)
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(LOCAL), "state")
    assert rc == 0 and out["ok"] is True, out


# --- reboot that never went down, through the command (R5-4) ---------------------------------


def test_a_reboot_the_speaker_never_acted_on_is_a_no(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = FakeBox(volume=41)
    _box(monkeypatch, box)

    def never_down(*_args: object, **_kwargs: object) -> float | None:
        return None
    monkeypatch.setattr(O, "wait_down", never_down)
    rc = O.main(["--ip", "192.0.2.31", "reboot", "--confirm"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False
    assert "never went down" in out["data"]["error"]


# --- a status change of the same station is not the press playing it (R8-4) -------------------


class WokenBuffering(FakeBox):
    """POWER wakes the box onto the station it played last, still buffering; the preset press then
    reaches nothing, and the woken station simply finishes buffering."""

    def __init__(self) -> None:
        super().__init__(source="STANDBY")
        self.status = "PLAY_STATE"

    def get(self, url: str, timeout: float = 8.0) -> str:
        if url.endswith("/presets"):
            return ('<presets><preset id="1"><ContentItem source="LOCAL_INTERNET_RADIO" '
                    'type="stationurl" location="/station?data=x"><itemName>Other FM'
                    "</itemName></ContentItem></preset></presets>")
        if url.endswith("/now_playing"):
            return (f'<nowPlaying source="{self.source}"><itemName>{self.station}</itemName>'
                    f"<playStatus>{self.status}</playStatus></nowPlaying>")
        return super().get(url, timeout)

    def key(self, ip: str, name: str, **_k: object) -> None:
        self.keys.append(name)
        if name == "POWER":
            self.source, self.station, self.status = "LOCAL_INTERNET_RADIO", "Example Radio", "BUFFERING_STATE"
        else:
            self.status = "PLAY_STATE"


def test_the_woken_station_finishing_its_buffering_is_no_proof(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    box = WokenBuffering()
    _box(monkeypatch, box)
    rc = O.main(["--ip", "192.0.2.31", "play", "--preset", "1", "--expect", "Example Radio",
                 "--confirm", "--wait", "0.3"])
    out = json.loads(capsys.readouterr().out)
    assert out["data"]["before"] == "Example Radio/BUFFERING_STATE"
    assert out["data"]["proof"] is None
    assert rc == 1 and out["ok"] is False


# --- a loopback service address is never written into a speaker (R8-5) -------------------------

LOOPBACK_SERVICES = ["http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000",
                     "http://0.0.0.0:8000", "http://127.1.2.3"]


@pytest.mark.parametrize("command", ["migrate", "enable-ssh"])
@pytest.mark.parametrize("service", LOOPBACK_SERVICES)
def test_a_write_refuses_a_service_address_that_points_the_speaker_at_itself(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        command: str, service: str) -> None:
    """Loopback on the speaker is the speaker: every URL would make it call itself."""
    speaker = TelnetSpeaker(LOCAL)
    rc, out = _migrate(monkeypatch, capsys, speaker, "--service", service, command, "--confirm")
    assert rc == 2 and out["ok"] is False
    assert "itself" in out["data"]["error"]
    assert speaker.sent == []


def test_state_still_reads_against_a_loopback_service_address(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Reading writes nothing, so a loopback --service is no reason to refuse it."""
    def sources(_url: str, timeout: float = 8.0) -> str:
        return '<sourceItem source="LOCAL_INTERNET_RADIO" status="READY" />'
    monkeypatch.setattr(O, "http_get", sources)
    rc, out = _migrate(monkeypatch, capsys, TelnetSpeaker(LOCAL), "--service",
                       "http://127.0.0.1:8000", "state")
    assert "error" not in out["data"], out
    assert rc == 1 and "not_as_written" in out["data"]


# --- the wake poll reads through a failed read; a key is always released (R3-5) ----------------

_STANDBY_XML = '<nowPlaying source="STANDBY"></nowPlaying>'
_AWAKE_XML = ('<nowPlaying source="LOCAL_INTERNET_RADIO"><itemName>X</itemName>'
              "<playStatus>PLAY_STATE</playStatus></nowPlaying>")


_PRESET_2_IS_X = ('<presets><preset id="2"><ContentItem source="LOCAL_INTERNET_RADIO" '
                  'type="stationurl" location="/station?data=x"><itemName>X</itemName>'
                  '</ContentItem></preset></presets>')


def _play_link(readings: list[str | None], posts: list[str],
               refuse: Callable[[str], bool] = lambda _body: False) -> O.SpeakerLink:
    """A speaker whose /now_playing answers `readings` in turn (None: the read fails; the last one
    repeats), whose button 2 stores "X", and whose /key records each post, refusing the ones
    `refuse` names."""
    def now_playing(_url: str, timeout: float = 8.0) -> str:
        reading = readings.pop(0) if len(readings) > 1 else readings[0]
        if reading is None:
            raise O.SpeakerError("timed out")
        return reading

    def presets(_url: str, timeout: float = 8.0) -> str:
        return _PRESET_2_IS_X

    def post(_ip: str, _path: str, body: str) -> None:
        posts.append(body)
        if refuse(body):
            raise O.SpeakerError("connection reset")

    return O.SpeakerLink(get=presets, get_any_status=now_playing, post=post, telnet=telnet_run,
                         port_open=port_open, date_header=http_date_header)


_PLAY = ["--ip", "192.0.2.31", "play", "--preset", "2", "--expect", "X", "--confirm",
         "--wait", "1"]


def test_one_failed_read_while_waking_does_not_end_the_play(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The wake poll is a bounded wait: a read that fails means "not awake yet", as in
    _watch_play, not an error that ends the run before the preset is pressed."""
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    # stuck check, wake check, poll (fails), poll (awake), then every later read awake
    readings: list[str | None] = [_STANDBY_XML, _STANDBY_XML, None, _AWAKE_XML]
    posts: list[str] = []
    rc = O.run(_PLAY, link=_play_link(readings, posts))
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert [body.split(">")[1].split("<")[0] for body in posts] == [
        "POWER", "POWER", "PRESET_2", "PRESET_2"]


def test_a_key_whose_press_post_fails_is_still_released(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The press may have reached the speaker although its reply did not come back."""
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    posts: list[str] = []
    link = _play_link([_AWAKE_XML], posts, refuse=lambda body: 'state="press"' in body)
    rc = O.run(_PLAY, link=link)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["ok"] is False and "connection reset" in out["data"]["error"]
    assert ['state="release"' in body for body in posts] == [False, True]
