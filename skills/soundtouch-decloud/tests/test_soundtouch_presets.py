"""Tests for template validation and the preset body that gets written."""
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest
import soundtouch_core as C
import soundtouch_presets as P
from soundtouch_core import PresetEntry

GOOD_PRESET = {"buttonNumber": 1, "name": "Example Radio",
               "location": "https://radio.example.com/stream",
               "contentItemType": "stationurl", "source": "LOCAL_INTERNET_RADIO"}
GOOD = {"deviceId": "00005E005300", "name": "Example Speaker", "presets": [GOOD_PRESET]}
# The first preset of GOOD, as the loader turns it into a typed entry.
ENTRY = PresetEntry(button_number=1, name="Example Radio",
                    location="https://radio.example.com/stream")


def _write(tmp_path: Path, data: object) -> str:
    path = tmp_path / "t.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_a_good_template_loads(tmp_path: Path) -> None:
    assert P.load_template(_write(tmp_path, GOOD)) == [ENTRY]


def test_a_template_with_no_presets_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no presets"):
        P.load_template(_write(tmp_path, {"presets": []}))


def test_a_missing_field_is_refused(tmp_path: Path) -> None:
    bad = json.loads(json.dumps(GOOD))
    del bad["presets"][0]["location"]
    with pytest.raises(ValueError, match="location"):
        P.load_template(_write(tmp_path, bad))


def test_a_duplicate_button_is_refused(tmp_path: Path) -> None:
    """Two entries on one button silently means one of them is never written."""
    bad = json.loads(json.dumps(GOOD))
    bad["presets"].append(dict(bad["presets"][0]))
    with pytest.raises(ValueError, match="twice"):
        P.load_template(_write(tmp_path, bad))


@pytest.mark.parametrize("button", [0, 7, "1", None])
def test_a_button_outside_one_to_six_is_refused(tmp_path: Path, button: int | str | None) -> None:
    bad = json.loads(json.dumps(GOOD))
    bad["presets"][0]["buttonNumber"] = button
    with pytest.raises(ValueError, match="buttonNumber"):
        P.load_template(_write(tmp_path, bad))


@pytest.mark.parametrize("wrapped", [
    "http://192.0.2.10:8000/custom/v1/playback/abc?name=x",
    "http://192.0.2.10:8000/core02/svc-bmx-adapter-orion/prod/orion/station?data=abc",
    "/station?data=abc",
])
def test_an_already_wrapped_location_is_refused(tmp_path: Path, wrapped: str) -> None:
    """The script adds the adapter wrapping, so a pre-wrapped location would be double-wrapped."""
    bad = json.loads(json.dumps(GOOD))
    bad["presets"][0]["location"] = wrapped
    with pytest.raises(ValueError, match="PLAIN stream URL"):
        P.load_template(_write(tmp_path, bad))


KEPT = {"buttonNumber": 2, "name": "An Album", "location": "/playback/container/c3BvdGlmeTphbGJ1bTox",
        "contentItemType": "tracklisturl", "source": "SPOTIFY", "keep": True}


def test_a_kept_entry_loads_without_a_stream_url(tmp_path: Path) -> None:
    """A Spotify or library preset is not radio; demanding an http stream for it is the bug."""
    data = dict(GOOD, presets=[GOOD_PRESET, KEPT])
    assert len(P.load_template(_write(tmp_path, data))) == 2


def test_validate_reports_a_kept_entry_as_kept_not_unplayable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Nothing is fetched for it: an album location is not a URL, and fetching it would read dead."""
    assert P.main(["validate", "--template", _write(tmp_path, dict(GOOD, presets=[KEPT]))]) == 0
    result = json.loads(capsys.readouterr().out)["data"]["results"][0]
    assert (result["verdict"], result["name"]) == ("kept", "An Album")


def test_preset_xml_wraps_the_location_as_the_player_does() -> None:
    """A raw stream URL here is accepted by the speaker and never plays. The wrapping is the
    relative Orion form AfterTouch's own player and CLI write since v0.138.0, so there is one
    format on the account and the preset follows the service to a new address."""
    xml = P.preset_xml(ENTRY)
    assert 'location="/station?data=' in xml
    assert "192.0.2.10" not in xml
    assert 'location="https://radio.example.com/stream"' not in xml


def test_preset_xml_writes_the_absolute_form_only_when_given_a_service() -> None:
    """The fallback for firmware that cannot resolve a relative location."""
    xml = P.preset_xml(ENTRY, service="http://192.0.2.10:8000")
    assert 'location="http://192.0.2.10:8000/core02/svc-bmx-adapter-orion/prod/orion/station?data=' in xml


def test_preset_xml_escapes_the_station_name() -> None:
    entry = dataclasses.replace(ENTRY, name="Rock & Roll <FM>")
    xml = P.preset_xml(entry)
    assert "<itemName>Rock &amp; Roll &lt;FM&gt;</itemName>" in xml


def test_preset_xml_carries_the_source_and_type() -> None:
    xml = P.preset_xml(ENTRY)
    assert 'source="LOCAL_INTERNET_RADIO"' in xml and 'type="stationurl"' in xml


def _sources_reply(status: str) -> Callable[..., str]:
    def reply(*_args: object, **_kwargs: object) -> str:
        return f'<sourceItem source="LOCAL_INTERNET_RADIO" status="{status}" />'
    return reply


def test_radio_source_mounted_is_false_when_the_speaker_cannot_be_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unreachable must read as not-ready, so a restore never writes into the wipe window."""
    def boom(_url: str, timeout: float = 8.0) -> NoReturn:
        raise P.SpeakerError("unreachable")
    monkeypatch.setattr(P, "http_get", boom)
    assert P.radio_source_mounted("192.0.2.31") is False


def test_radio_source_mounted_is_true_only_when_the_radio_source_is_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(P, "http_get", _sources_reply("READY"))
    assert P.radio_source_mounted("192.0.2.31") is True
    monkeypatch.setattr(P, "http_get", _sources_reply("UNAVAILABLE"))
    assert P.radio_source_mounted("192.0.2.31") is False


ABSOLUTE = C.orion_location("https://a.example.com/s?x=1&y=2", "A", service="http://192.0.2.10:8000")


def _presets_xml(location: str) -> str:
    return (f'<presets><preset id="3"><ContentItem source="LOCAL_INTERNET_RADIO" type="stationurl" '
            f'location="{location.replace("&", "&amp;")}" sourceAccount="" isPresetable="true">'
            f"<itemName>A</itemName></ContentItem></preset></presets>")


class FakeSpeaker:
    """A speaker at the HTTP edge: /presets reflects what storePreset last wrote."""

    def __init__(self, location: str, radio: str = "READY") -> None:
        self.location = location
        self.radio = radio
        self.stored: list[str] = []

    def get(self, url: str, timeout: float = 8.0) -> str:
        if url.endswith("/sources"):
            return f'<sourceItem source="LOCAL_INTERNET_RADIO" status="{self.radio}" />'
        return _presets_xml(self.location)

    def post(self, ip: str, body: str) -> None:
        self.stored.append(body)
        self.location = body.split('location="', 1)[1].split('"', 1)[0].replace("&amp;", "&")


def _fake(monkeypatch: pytest.MonkeyPatch, speaker: FakeSpeaker) -> None:
    monkeypatch.setattr(P, "http_get", speaker.get)
    monkeypatch.setattr(P, "_post_preset", speaker.post)


def test_relativize_without_confirm_only_reports(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker(ABSOLUTE)
    _fake(monkeypatch, speaker)
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path)])
    data = json.loads(capsys.readouterr().out)["data"]
    assert rc == 1 and speaker.stored == []
    assert data["would_rewrite"] == [3]


def test_relativize_backs_up_then_rewrites_to_the_relative_form(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker(ABSOLUTE)
    _fake(monkeypatch, speaker)
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path), "--confirm"])
    data = json.loads(capsys.readouterr().out)["data"]
    assert rc == 0, data
    assert speaker.location == C.orion_location("https://a.example.com/s?x=1&y=2", "A")
    assert data["rewrote"] == [3]
    assert any(p.name.endswith("-presets.xml") for p in tmp_path.iterdir())


def test_relativize_is_a_no_op_when_everything_is_relative(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker(C.orion_location("https://a.example.com/s", "A"))
    _fake(monkeypatch, speaker)
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path), "--confirm"])
    assert rc == 0 and speaker.stored == []
    assert json.loads(capsys.readouterr().out)["data"]["rewrote"] == []


def test_relativize_refuses_to_write_before_the_radio_source_is_mounted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A write in the boot window is silently undone, as for restore."""
    speaker = FakeSpeaker(ABSOLUTE, radio="UNAVAILABLE")
    _fake(monkeypatch, speaker)
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path), "--confirm"])
    assert rc == 1 and speaker.stored == []
    assert "mounted" in json.loads(capsys.readouterr().out)["data"]["error"]


LEGACY_STREAM = "https://radio.example.com/stream"
LEGACY = (f"http://192.0.2.10:8000{C.PLAYBACK_PATH}"
          f"{__import__('base64').urlsafe_b64encode(LEGACY_STREAM.encode()).decode()}?name=A")


def test_relativize_rewrites_a_legacy_playback_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker(LEGACY)
    _fake(monkeypatch, speaker)
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path), "--confirm"])
    data = json.loads(capsys.readouterr().out)["data"]
    assert rc == 0, data
    assert data["rewrote"] == [3]
    assert speaker.location == C.orion_location(LEGACY_STREAM, "A")


def _check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
           location: str):
    _fake(monkeypatch, FakeSpeaker(location))
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["check", "--ip", "192.0.2.31", "--template", _write(tmp_path, template)])
    return rc, json.loads(capsys.readouterr().out)["data"]


@pytest.mark.parametrize("location", [
    LEGACY, C.orion_location(LEGACY_STREAM, "A", service="http://192.0.2.10:8000")])
def test_check_warns_on_a_host_bound_slot_and_still_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], location: str) -> None:
    """The station is right, so the check passes; the host in the location is what is wrong."""
    rc, data = _check(monkeypatch, tmp_path, capsys, location)
    assert rc == 0, data
    assert data["host_bound"] == [3]
    assert "relativize" in data["warning"]


def test_restore_says_already_correct_but_names_a_host_bound_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """restore compares streams, so it writes nothing here; it must still say what it saw."""
    _fake(monkeypatch, FakeSpeaker(LEGACY))
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--confirm"])
    data = json.loads(capsys.readouterr().out)["data"]
    assert rc == 0 and data["wrote"] == 0
    assert data["host_bound"] == [3] and "relativize" in data["warning"]


def test_check_has_no_warning_for_a_relative_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _check(monkeypatch, tmp_path, capsys, C.orion_location(LEGACY_STREAM, "A"))
    assert rc == 0, data
    assert data["host_bound"] == [] and "warning" not in data


def test_restore_writes_the_relative_form(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker("https://old.example.com/gone")
    _fake(monkeypatch, speaker)
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--outdir", str(tmp_path), "--confirm"])
    assert rc == 0, capsys.readouterr().out
    assert speaker.location.startswith("/station?data=")


def test_restore_absolute_needs_a_service(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, GOOD),
                 "--absolute", "--confirm"])
    assert rc == 2 and "--service" in json.loads(capsys.readouterr().out)["data"]["error"]


def test_restore_absolute_writes_the_service_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker("https://old.example.com/gone")
    _fake(monkeypatch, speaker)
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--service", "http://192.0.2.10:8000", "--absolute", "--outdir", str(tmp_path),
                 "--confirm"])
    assert rc == 0, capsys.readouterr().out
    assert speaker.location.startswith("http://192.0.2.10:8000/core02/")


def _restore(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
             speaker: FakeSpeaker, *extra: str):
    _fake(monkeypatch, speaker)
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--outdir", str(tmp_path), *extra])
    return rc, json.loads(capsys.readouterr().out)["data"]


def test_a_restore_dry_run_names_the_host_bound_slots_it_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _restore(monkeypatch, tmp_path, capsys,
                        FakeSpeaker(C.orion_location("https://old.example.com/gone", "A",
                                                     service="http://192.0.2.10:8000")))
    assert rc == 1 and data["would_write"] == 1
    assert data["host_bound"] == [3]


def test_a_restore_reports_host_bound_from_what_the_speaker_holds_afterwards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _restore(monkeypatch, tmp_path, capsys, FakeSpeaker("https://old.example.com/gone"),
                        "--confirm")
    assert rc == 0, data
    assert data["host_bound"] == [] and "warning" not in data
    rc, data = _restore(monkeypatch, tmp_path, capsys, FakeSpeaker("https://old.example.com/gone"),
                        "--service", "http://192.0.2.10:8000", "--absolute", "--confirm")
    assert rc == 0, data
    assert data["host_bound"] == [3]


class VanishingSpeaker(FakeSpeaker):
    """Answers until it has been written to, then drops off the network."""

    def get(self, url: str, timeout: float = 8.0) -> str:
        if self.stored and url.endswith("/presets"):
            raise C.SpeakerError(f"{url}: timed out")
        return super().get(url, timeout)


def test_a_restore_whose_speaker_vanishes_after_writing_answers_with_an_envelope(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _restore(monkeypatch, tmp_path, capsys,
                        VanishingSpeaker("https://old.example.com/gone"), "--confirm")
    assert rc == 2 and data["wrote"] and "timed out" in data["error"]


def test_a_relativize_whose_speaker_vanishes_after_writing_answers_with_an_envelope(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _fake(monkeypatch, VanishingSpeaker(ABSOLUTE))
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path), "--confirm"])
    data = json.loads(capsys.readouterr().out)["data"]
    assert rc == 2 and data["rewrote"] == [3] and "timed out" in data["error"]


# --- a backup or harvest of nothing is not a success -----------------------------------------


EMPTY_PRESETS = '<presets deviceID="AABBCC0000A1"></presets>'


def test_backup_reports_how_many_presets_it_saved(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _fake(monkeypatch, FakeSpeaker(ABSOLUTE))
    rc = P.main(["backup", "--ip", "192.0.2.31", "--outdir", str(tmp_path)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["data"]["presets"] == 1


def test_a_backup_of_zero_presets_is_a_no(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A speaker mid-boot or just wiped answers /presets with an empty list; saved as a success,
    that file is what a later restore is planned from."""
    speaker = FakeSpeaker(ABSOLUTE)
    def get(url: str, timeout: float = 8.0) -> str:
        return EMPTY_PRESETS if url.endswith("/presets") else speaker.get(url, timeout)
    monkeypatch.setattr(P, "http_get", get)
    rc = P.main(["backup", "--ip", "192.0.2.31", "--outdir", str(tmp_path)])
    out = json.loads(capsys.readouterr().out)
    assert (rc, out["ok"], out["data"]["presets"]) == (1, False, 0)
    assert "no presets" in out["data"]["next"]


def test_a_harvest_of_zero_presets_is_a_no(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    backup = tmp_path / "empty-presets.xml"
    backup.write_text(EMPTY_PRESETS, encoding="utf-8")
    rc = P.main(["harvest", "--backup", str(backup), "--out", str(tmp_path / "t.json")])
    out = json.loads(capsys.readouterr().out)
    assert (rc, out["ok"], out["data"]["presets"]) == (1, False, 0)
    assert "no presets" in out["data"]["next"]


# --- relativize reads back what it wrote, button by button ------------------------------------


class LosingSpeaker(FakeSpeaker):
    """Accepts the write and then reports the button empty, as a wipe mid-write leaves it."""

    def post(self, ip: str, body: str) -> None:
        self.stored.append(body)
        self.location = ""

    def get(self, url: str, timeout: float = 8.0) -> str:
        if url.endswith("/presets") and not self.location:
            return EMPTY_PRESETS
        return super().get(url, timeout)


class SwappingSpeaker(FakeSpeaker):
    """Stores the relative form, but of another station."""

    def post(self, ip: str, body: str) -> None:
        self.stored.append(body)
        self.location = C.orion_location("https://b.example.com/other", "B")


class StubbornSpeaker(FakeSpeaker):
    """Accepts every write and keeps the old presets, as a speaker in its boot window does."""

    def post(self, ip: str, body: str) -> None:
        self.stored.append(body)


def _no_sleep(_seconds: float) -> None:
    return None


def _relativize(monkeypatch: pytest.MonkeyPatch, speaker: FakeSpeaker, tmp_path: Path,
                capsys: pytest.CaptureFixture[str]) -> tuple[int, Any]:
    _fake(monkeypatch, speaker)
    monkeypatch.setattr(P.time, "sleep", _no_sleep)
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path), "--confirm"])
    return rc, json.loads(capsys.readouterr().out)


def test_relativize_is_a_no_when_a_rewritten_button_comes_back_empty(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """An empty button is not 'still absolute', so counting only those called a lost preset done."""
    rc, out = _relativize(monkeypatch, LosingSpeaker(ABSOLUTE), tmp_path, capsys)
    assert rc == 1 and out["ok"] is False
    assert out["data"]["lost"] == [3]


def test_relativize_is_a_no_when_a_rewritten_button_holds_another_stream(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = _relativize(monkeypatch, SwappingSpeaker(ABSOLUTE), tmp_path, capsys)
    assert rc == 1 and out["ok"] is False
    assert out["data"]["changed"] == [{"button": 3, "before": "https://a.example.com/s?x=1&y=2",
                                       "after": "https://b.example.com/other"}]


def test_relativize_is_a_no_when_the_speaker_kept_the_absolute_form(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = _relativize(monkeypatch, StubbornSpeaker(ABSOLUTE), tmp_path, capsys)
    assert rc == 1 and out["ok"] is False
    assert out["data"]["still_absolute"] == [3]


def test_relativize_writes_nothing_when_the_backup_read_fails(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker(ABSOLUTE)
    calls = {"presets": 0}

    def get(url: str, timeout: float = 8.0) -> str:
        if url.endswith("/presets"):
            calls["presets"] += 1
            if calls["presets"] > 1:  # the plan read answers, the backup read does not
                raise P.SpeakerError("timed out")
        return speaker.get(url, timeout)
    monkeypatch.setattr(P, "http_get", get)
    monkeypatch.setattr(P, "_post_preset", speaker.post)
    rc = P.main(["relativize", "--ip", "192.0.2.31", "--outdir", str(tmp_path), "--confirm"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["ok"] is False and speaker.stored == []
    assert "nothing was written" in out["data"]["error"]


# --- restore: read-back mismatch and the not-mounted refusal (R5-3) ---------------------------


def test_a_restore_the_speaker_did_not_keep_is_a_no(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Every write accepted, the old preset still there afterwards: a speaker in its boot window."""
    speaker = StubbornSpeaker("https://old.example.com/gone")
    _fake(monkeypatch, speaker)
    monkeypatch.setattr(P.time, "sleep", _no_sleep)
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--outdir", str(tmp_path), "--confirm"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False and speaker.stored
    assert out["data"]["still_missing"] == [GOOD_PRESET["location"]]


def test_a_restore_before_the_radio_source_is_mounted_writes_nothing(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker("https://old.example.com/gone", radio="UNAVAILABLE")
    _fake(monkeypatch, speaker)
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--confirm"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False and speaker.stored == []
    assert out["data"]["error"] == P.NOT_MOUNTED


# --- a loopback service address is never written into a preset (R8-5) --------------------------


@pytest.mark.parametrize("service", ["http://127.0.0.1:8000", "http://localhost:8000",
                                     "http://[::1]:8000", "http://0.0.0.0:8000"])
def test_restore_absolute_refuses_a_service_that_points_the_speaker_at_itself(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
        service: str) -> None:
    speaker = FakeSpeaker("https://old.example.com/gone")
    rc, data = _restore(monkeypatch, tmp_path, capsys, speaker,
                        "--service", service, "--absolute", "--confirm")
    assert rc == 2 and "itself" in data["error"]
    assert speaker.stored == []


def test_restore_without_absolute_still_takes_a_loopback_service(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The relative form writes no host, so the address given is not written anywhere."""
    rc, data = _restore(monkeypatch, tmp_path, capsys, FakeSpeaker("https://old.example.com/gone"),
                        "--service", "http://127.0.0.1:8000", "--confirm")
    assert rc == 0, data


# --- an empty backup is right for a speaker with no presets yet (R9-3) -------------------------


def test_an_empty_backup_says_it_was_written_and_names_both_cases(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A factory-reset speaker has no presets; telling its owner to restore from an older backup
    that never existed leaves phase 6 failing for ever."""
    speaker = FakeSpeaker(ABSOLUTE)
    def get(url: str, timeout: float = 8.0) -> str:
        return EMPTY_PRESETS if url.endswith("/presets") else speaker.get(url, timeout)
    monkeypatch.setattr(P, "http_get", get)
    rc = P.main(["backup", "--ip", "192.0.2.31", "--outdir", str(tmp_path)])
    out = json.loads(capsys.readouterr().out)
    assert (rc, out["ok"]) == (1, False)
    assert Path(out["data"]["saved"]["presets"]).read_text(encoding="utf-8") == EMPTY_PRESETS
    nxt = out["data"]["next"]
    assert "written" in nxt
    assert "90 seconds" in nxt and "backup again" in nxt
    assert "needs-presets" in nxt and "template" in nxt and "older backup" not in nxt


def test_an_empty_harvest_names_both_cases(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    backup = tmp_path / "empty-presets.xml"
    backup.write_text(EMPTY_PRESETS, encoding="utf-8")
    rc = P.main(["harvest", "--backup", str(backup), "--out", str(tmp_path / "t.json")])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    nxt = out["data"]["next"]
    assert "take a new backup" in nxt and "needs-presets" in nxt and "older backup" not in nxt


# --- restore backs the presets up before its first write, as relativize does (R3-7) -----------


def test_restore_backs_the_presets_up_before_it_writes(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A restore that stops after some buttons has overwritten them; the backup is what holds
    what they were."""
    speaker = FakeSpeaker("https://old.example.com/gone")
    _fake(monkeypatch, speaker)
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    outdir = tmp_path / "backup"
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--outdir", str(outdir), "--confirm"])
    data = json.loads(capsys.readouterr().out)["data"]
    assert rc == 0, data
    saved = Path(str(data.get("backup", "")))
    assert saved.parent == outdir and saved.name.endswith("-presets.xml")
    assert "https://old.example.com/gone" in saved.read_text(encoding="utf-8")


def test_restore_writes_nothing_when_the_backup_read_fails(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    speaker = FakeSpeaker("https://old.example.com/gone")
    calls = {"presets": 0}

    def get(url: str, timeout: float = 8.0) -> str:
        if url.endswith("/presets"):
            calls["presets"] += 1
            if calls["presets"] > 1:  # the plan read answers, the backup read does not
                raise P.SpeakerError("timed out")
        return speaker.get(url, timeout)
    monkeypatch.setattr(P, "http_get", get)
    monkeypatch.setattr(P, "_post_preset", speaker.post)
    template = dict(GOOD, presets=[dict(GOOD_PRESET, buttonNumber=3)])
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", _write(tmp_path, template),
                 "--outdir", str(tmp_path / "backup"), "--confirm"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["ok"] is False and speaker.stored == []
    assert "nothing was written" in out["data"]["error"]


# --- a template row's source, type and button are values, not text to write (R1-4, R1-5) -------


@pytest.mark.parametrize(("field", "value"), [
    ("source", 'LOCAL_INTERNET_RADIO" isPresetable="false'),  # a second attribute in the body
    ("source", "SPOTIFY"),
    ("contentItemType", "stationurl\" x=\"1"),
    ("contentItemType", "tracklisturl"),
    ("buttonNumber", True),
    ("buttonNumber", 1.0),
])
def test_a_radio_row_takes_its_source_type_and_button_from_their_own_sets(
        tmp_path: Path, field: str, value: object) -> None:
    bad = json.loads(json.dumps(GOOD))
    bad["presets"][0][field] = value
    with pytest.raises(ValueError, match=field):
        P.load_template(_write(tmp_path, bad))


def test_a_kept_row_still_carries_any_source_as_stored(tmp_path: Path) -> None:
    """Not radio, never written: its source is the owner's album or library, not ours to judge."""
    kept = dict(GOOD_PRESET, source="SPOTIFY", contentItemType="tracklisturl", keep=True)
    entry = P.load_template(_write(tmp_path, dict(GOOD, presets=[kept])))[0]
    assert (entry.source, entry.content_item_type) == ("SPOTIFY", "tracklisturl")


def test_preset_xml_quotes_every_attribute_value() -> None:
    """The attributes are escaped at the sink too, whatever reached the entry."""
    entry = dataclasses.replace(ENTRY, source='A" x="1', content_item_type="t<'")
    xml = P.preset_xml(entry)
    assert 'source="A&quot; x=&quot;1"' in xml and "type=\"t&lt;&#x27;\"" in xml
