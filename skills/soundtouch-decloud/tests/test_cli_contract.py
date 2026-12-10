"""The promises SKILL.md makes about the scripts, tested by running them.

Every other test file here exercises a pure function. That leaves the CLI surface untested, and it
is the surface the walkthrough and the reference files actually instruct a reader to use: a usage
line that argparse rejects, or a subcommand that prints something other than the documented JSON
envelope, is invisible to a green suite made only of unit tests.
"""
from __future__ import annotations

import json
import re
import shlex
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

import pytest

import soundtouch_core as C
import soundtouch_dhcp as D
import soundtouch_find as F
import soundtouch_onboard as O
import soundtouch_presets as P
import soundtouch_service as S
from soundtouch_core import TelnetReply, json_object

SCRIPTS = {"soundtouch_find.py": F, "soundtouch_service.py": S,
           "soundtouch_presets.py": P, "soundtouch_onboard.py": O, "soundtouch_dhcp.py": D}
REFERENCES = Path(__file__).resolve().parent.parent / "references"


# Stops at a backtick (end of a code span), a pipe (a table cell boundary), a shell comment and a
# redirect, all of which end the command rather than belonging to it. The redirect stop is written
# as whitespace, an optional fd number or `&`, then `>` so that it fires on ` > f`, ` >> f` and
# ` 2>&1` while leaving a `<placeholder>` argument alone - those also contain angle brackets, and a
# rule that merely looked for one would eat every documented argument.
INVOCATION = re.compile(r"(?:\S*/)?(soundtouch_\w+\.py)((?:(?!\s*[`|]|\s+#|\s+\d?&?>).)*)")


def _usage_lines(text: str) -> list[tuple[str, list[str]]]:
    """Every script invocation in the text, as (script name, argv), continuations joined.

    Anchored on the script FILENAME rather than on a line starting with `uv run scripts/`, because
    the same instruction appears with a different path prefix and inside a table cell, and matching
    only the tidiest spelling silently skips the others.
    """
    joined = re.sub(r"\\\n\s+", " ", text)
    found: list[tuple[str, list[str]]] = []
    for line in joined.splitlines():
        for name, rest in INVOCATION.findall(line):
            found.append((name, shlex.split(rest.replace("\\", ""))))
    return found


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_every_documented_usage_line_in_the_docstring_parses(name: str) -> None:
    """A usage line the parser rejects is an instruction the reader cannot follow."""
    module = SCRIPTS[name]
    found = _usage_lines(module.__doc__ or "")
    assert found, f"{name} documents no usage line"
    for script, argv in found:
        assert script == name, f"{name} docstring shows {script}"
        module.build_parser().parse_args(argv)


def test_every_documented_usage_line_in_the_reference_files_parses() -> None:
    """The reference files instruct the owner directly, so their command lines must run too."""
    checked = 0
    for path in sorted([*REFERENCES.glob("*.md"), REFERENCES.parent / "SKILL.md"]):
        for name, argv in _usage_lines(path.read_text(encoding="utf-8")):
            if not argv:
                continue  # a bare mention of the file, e.g. the table listing what each one does
            assert name in SCRIPTS, f"{path.name} names an unknown script {name}"
            checked += 1
            SCRIPTS[name].build_parser().parse_args(argv)
    assert checked >= 5, f"only {checked} invocations found; the matcher is probably too narrow"


def _envelope(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    """The JSON envelope SKILL.md promises from every subcommand, on stdout and nowhere else."""
    out = capsys.readouterr().out
    body = json.loads(out)
    assert set(body) >= {"ok", "command", "data"}, body
    return body


def _data(body: dict[str, object]) -> dict[str, object]:
    """The envelope's `data` object, narrowed so a test can index it under strict typing."""
    data = json_object(body["data"])
    assert data is not None, body
    return data


def _registry_verdict(body: dict[str, object]) -> object:
    registry = json_object(_data(body)["registry"])
    assert registry is not None, body
    return registry["verdict"]


def _no_port(*_a: object, **_k: object) -> bool:
    return False


def _port_answers(answers: list[bool]) -> Callable[..., bool]:
    """A stand-in for port_open that gives the next canned answer on each call."""
    replies = iter(answers)

    def port_open(*_a: object, **_k: object) -> bool:
        return next(replies)

    return port_open


def _wait_up_at_once(*_a: object, **_k: object) -> float:
    return 1.0


def _no_sleep(_s: float) -> None:
    return None


def _no_account(_ip: str, **_k: object) -> str:
    return ""


def _account_4376872(_ip: str, **_k: object) -> str:
    return "4376872"


def _which_nothing(_name: str) -> None:
    return None


def test_render_prints_a_json_envelope_not_bare_yaml(capsys: pytest.CaptureFixture[str]) -> None:
    """SKILL.md says every script prints a JSON envelope, render included: the YAML is a field."""
    rc = S.main(["render", "--host", "192.0.2.10"])
    body = _envelope(capsys)
    assert rc == 0 and body["ok"] is True
    assert "network_mode: host" in str(_data(body)["compose"])


def test_render_writes_the_file_and_still_reports_json(tmp_path: Path,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "docker-compose.yml"
    rc = S.main(["render", "--host", "192.0.2.10", "--out", str(out)])
    body = _envelope(capsys)
    assert rc == 0 and body["ok"] is True
    assert "network_mode: host" in out.read_text(encoding="utf-8")


def test_a_refused_address_exits_2_and_still_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    """2 is reserved for a question left unanswered, so it must not collide with a plain no."""
    rc = S.main(["render", "--host", "127.0.0.1"])
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False


def test_docker_missing_is_a_no_not_an_error(monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    """A machine without Docker is the case the walkthrough exists to fix, so it exits 1."""
    monkeypatch.setattr(S.shutil, "which", _which_nothing)
    rc = S.main(["check-docker"])
    body = _envelope(capsys)
    assert rc == 1 and body["ok"] is False


def test_every_system_the_guide_names_gets_a_real_install_hint() -> None:
    """The reference table and INSTALL_HINTS are two lists that silently drift apart."""
    table = REFERENCES / "service-setup.md"
    rows = re.findall(r"^\| ([^|]+?) +\| .*Docker Desktop|^\| ([^|]+?) +\|",
                      table.read_text(encoding="utf-8"), re.M)
    systems: list[str] = []
    for row in re.findall(r"^\|\s*([^|]+?)\s*\|", table.read_text(encoding="utf-8"), re.M):
        if row.lower() in {"system", "symptom", "topic", "phase", "mistake", "way", "step", "field"}:
            continue
        if set(row) <= set("- :"):
            continue
        systems += [part.strip() for part in re.split(r",| or ", row) if part.strip()]
    named = [s for s in systems if s.lower() in
             {"windows", "macos", "ubuntu", "debian", "raspberry pi os", "fedora", "rhel",
              "synology", "qnap"}]
    assert named, f"no known system names found in the table (rows: {rows[:3]})"
    for system in named:
        hint = S.install_hint(system)
        assert "Ask which system" not in hint, f"{system!r} has no install hint"


def test_play_refuses_to_start_audio_without_confirm(capsys: pytest.CaptureFixture[str]) -> None:
    """Pressing a preset key starts audio at whatever volume the speaker is on."""
    rc = O.main(["--ip", "192.0.2.31", "play", "--preset", "1", "--expect", "Example Radio"])
    body = _envelope(capsys)
    assert rc == 1 and body["ok"] is False and "--confirm" in str(body["data"])


def test_play_cannot_be_run_without_an_expected_station() -> None:
    """Without --expect an already-playing speaker passes instantly and proves nothing."""
    with pytest.raises(SystemExit) as exit_info:
        O.build_parser().parse_args(["--ip", "192.0.2.31", "play", "--confirm"])
    assert exit_info.value.code == 2


@pytest.mark.parametrize("cmd", ["migrate", "reboot", "enable-ssh"])
def test_the_changing_subcommands_all_require_confirm(cmd: str) -> None:
    args = O.build_parser().parse_args(["--ip", "192.0.2.31", "--service", "http://192.0.2.10:8000",
                                        cmd])
    assert args.confirm is False


def test_restore_requires_confirm_but_check_does_not() -> None:
    common = ["--ip", "192.0.2.31", "--template", "t.json"]
    assert P.build_parser().parse_args(["restore", *common]).confirm is False
    assert not hasattr(P.build_parser().parse_args(["check", *common]), "confirm")


def test_the_service_address_belongs_to_restore_absolute_only() -> None:
    """The relative form names no host, so only restore --absolute takes the service address;
    check never writes and refuses the flag rather than ignoring it."""
    common = ["--ip", "192.0.2.31", "--template", "t.json"]
    assert P.build_parser().parse_args(["restore", *common]).service == ""
    with pytest.raises(SystemExit):
        P.build_parser().parse_args(["check", *common, "--service", "http://192.0.2.10:8000"])


def test_relativize_requires_confirm() -> None:
    assert P.build_parser().parse_args(["relativize", "--ip", "192.0.2.31"]).confirm is False


def test_enable_ssh_on_an_unpaired_speaker_refuses_with_an_envelope(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The one precondition the command cannot work without, and the only path that exits 2.

    access-and-rooting.md promises a refusal rather than a silent no-op here, because the injection
    rides a value an unpaired speaker never reads. Both network edges are substituted: a speaker
    with SSH already open returns early, and a reachable one is what makes this path unreachable.
    """
    monkeypatch.setattr(O, "port_open", _no_port)
    monkeypatch.setattr(O, "account_uuid", _no_account)
    rc = O.main(["--ip", "192.0.2.31", "--service", "http://192.0.2.10:8000",
                 "enable-ssh", "--confirm"])
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False
    assert "account" in str(body["data"]).lower()


def _accepted(_ip: str, commands: list[str]) -> list[TelnetReply]:
    """Every telnet command answered and reached its prompt, which is the interesting case."""
    return [TelnetReply(cmd=c, reply="Setting Bose Server URLs\n->", complete=True) for c in commands]


def _stub_speaker(monkeypatch: pytest.MonkeyPatch, answers: list[bool]) -> None:
    monkeypatch.setattr(O, "account_uuid", _account_4376872)
    monkeypatch.setattr(O, "telnet_run", _accepted)
    monkeypatch.setattr(O, "wait_up", _wait_up_at_once)
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    monkeypatch.setattr(O, "port_open", _port_answers(answers))


ENABLE = ["--ip", "192.0.2.31", "--service", "http://192.0.2.10:8000", "enable-ssh", "--confirm"]


def test_enable_ssh_waits_for_sshd_instead_of_taking_one_reading(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Readiness is per-port and sshd comes up after the API port, so one check reads slow as no."""
    _stub_speaker(monkeypatch, [False, False, False, True])  # first answer is the already-open guard
    rc = O.main(ENABLE)
    body = _envelope(capsys)
    assert rc == 0 and body["ok"] is True and _data(body)["ssh_open"] is True


def test_a_stored_write_pending_a_reboot_is_a_question_not_a_failure(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Measured on an ST20 27.0.6: the write is stored and only fires once a boot makes it runtime.

    Reporting that as a plain no sent the reader to --full-config, which reboots for a different
    reason and hides which of the two changes did the work.
    """
    _stub_speaker(monkeypatch, [False, False])
    monkeypatch.setattr(O, "SSH_WAIT_STORED", 0.0)
    rc = O.main(ENABLE)
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False
    assert "reboot" in str(_data(body)["next"]).lower()


def test_the_full_form_reboots_itself_so_a_closed_port_is_a_definite_no(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The fuller form already rebooted, so there is no later boot left to wait for."""
    _stub_speaker(monkeypatch, [False, False])
    monkeypatch.setattr(O, "SSH_WAIT_FULL", 0.0)
    rc = O.main([*ENABLE, "--full-config"])
    body = _envelope(capsys)
    assert rc == 1 and body["ok"] is False
    assert "serial" in str(_data(body)["next"]).lower()


def test_a_redirect_ends_the_command_but_a_placeholder_argument_does_not() -> None:
    """A documented line may log to a file; the shell part is not argv and must not be parsed."""
    line = ("uv run scripts/soundtouch_presets.py check --ip <speaker-ip> --template <file> "
            ">> /var/log/soundtouch-check.log 2>&1")
    (name, argv), = _usage_lines(line)
    assert name == "soundtouch_presets.py"
    assert argv == ["check", "--ip", "<speaker-ip>", "--template", "<file>"]
    P.build_parser().parse_args(argv)


def test_enable_ssh_refuses_an_empty_account_unless_the_bypass_is_given(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The refusal must name the bypass, or the one firmware that needs it reads as unsupported."""
    monkeypatch.setattr(O, "port_open", _no_port)
    monkeypatch.setattr(O, "account_uuid", _no_account)
    rc = O.main(["--ip", "192.0.2.31", "--service", "http://192.0.2.10:8000",
                 "enable-ssh", "--confirm"])
    body = _envelope(capsys)
    assert rc == 2
    assert "--assume-paired" in str(body["data"])


def test_assume_paired_proceeds_on_a_speaker_that_reports_no_account(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A Wireless Link Adapter on 20.0.6 reports the field empty while paired and polling.

    Without the bypass the command exits 2 and writes nothing, so the device is unreachable by
    the documented route for a reason that is not true of it.
    """
    monkeypatch.setattr(O, "account_uuid", _no_account)
    monkeypatch.setattr(O, "telnet_run", _accepted)
    monkeypatch.setattr(O, "wait_up", _wait_up_at_once)
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    monkeypatch.setattr(O, "port_open", _port_answers([False, True]))
    rc = O.main([*ENABLE, "--assume-paired"])
    body = _envelope(capsys)
    assert rc == 0
    assert _data(body)["ssh_open"] is True


def test_a_bypassed_precondition_is_recorded_in_the_envelope(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A run that skipped a safety check must say so, or a reader cannot tell it from a clean one."""
    monkeypatch.setattr(O, "account_uuid", _no_account)
    monkeypatch.setattr(O, "telnet_run", _accepted)
    monkeypatch.setattr(O, "wait_up", _wait_up_at_once)
    monkeypatch.setattr(O.time, "sleep", _no_sleep)
    monkeypatch.setattr(O, "port_open", _port_answers([False, True]))
    O.main([*ENABLE, "--assume-paired"])
    assert "precondition_bypassed" in _data(_envelope(capsys))


def test_a_paired_speaker_records_no_bypass(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The control: the marker must not appear on an ordinary run, or it means nothing."""
    _stub_speaker(monkeypatch, [False, True])
    O.main([*ENABLE, "--assume-paired"])
    assert "precondition_bypassed" not in _data(_envelope(capsys))


def _service(monkeypatch: pytest.MonkeyPatch, registry_host: str | None) -> None:
    """The service at its HTTP edge: two devices, and a registry naming `registry_host`."""
    def get(url: str, timeout: float = 8.0) -> str:
        if url.endswith("/api/setup/devices"):
            return json.dumps([{"name": "Room1"}, {"name": "Room2"}])
        if registry_host is None:
            raise S.SpeakerError(f"{url}: refused")
        return json.dumps({"bmx_services": [
            {"id": {"name": "TUNEIN"}, "baseUrl": f"{registry_host}/bmx/tunein"},
            {"id": {"name": "LOCAL_INTERNET_RADIO"},
             "baseUrl": f"{registry_host}/core02/svc-bmx-adapter-orion/prod/orion"}]})
    monkeypatch.setattr(S, "http_get", get)


def test_health_is_ok_when_the_registry_names_the_service(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _service(monkeypatch, "http://192.0.2.10:8000")
    rc = S.main(["health", "--service", "http://192.0.2.10:8000"])
    body = _envelope(capsys)
    assert rc == 0 and _registry_verdict(body) == "ok"


def test_health_is_a_no_when_the_registry_names_another_host(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The copied-container fault: the service answers, and sends every speaker somewhere else."""
    _service(monkeypatch, "http://192.0.2.20:8000")
    rc = S.main(["health", "--service", "http://192.0.2.10:8000"])
    body = _envelope(capsys)
    assert rc == 1 and body["ok"] is False
    assert "settings.json" in str(_data(body)["next"])
    assert "reboot every speaker" in str(_data(body)["next"])


def test_health_cannot_answer_without_the_registry(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _service(monkeypatch, None)
    rc = S.main(["health", "--service", "http://192.0.2.10:8000"])
    assert rc == 2 and _envelope(capsys)["ok"] is False


def test_health_on_a_loopback_address_does_not_call_the_registry_foreign(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The obvious way to run it on the service's own machine must not raise a false alarm."""
    _service(monkeypatch, "http://192.0.2.10:8000")
    rc = S.main(["health", "--service", "http://127.0.0.1:8000"])
    body = _envelope(capsys)
    assert rc == 0 and _registry_verdict(body) == "unjudged"


def test_health_cannot_answer_when_the_registry_names_no_radio_source(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A registry that lists neither TUNEIN nor LOCAL_INTERNET_RADIO says nothing about where the
    speakers are sent: a question left open, not a yes (R5-8)."""
    def get(url: str, timeout: float = 8.0) -> str:
        if url.endswith("/api/setup/devices"):
            return json.dumps([{"name": "Room1"}])
        return json.dumps({"bmx_services": []})
    monkeypatch.setattr(S, "http_get", get)
    rc = S.main(["health", "--service", "http://192.0.2.10:8000"])
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False and "did not name" in str(_data(body)["error"])


BAD_SERVICE = 'http://192.0.2.10:8000"\r\nsys reboot'


def _refuse_any_get(url: str, timeout: float = 8.0) -> str:
    raise AssertionError(f"nothing may be fetched for a refused --service, got {url}")


@pytest.mark.parametrize("argv", [
    ["--service", BAD_SERVICE],
    ["--service", "http://192.0.2.10:8000/x y"],
])
def test_find_refuses_a_malformed_service_with_an_envelope(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    monkeypatch.setattr(F, "http_get", _refuse_any_get)
    rc = F.main(argv)
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False and "--service" in str(_data(body)["error"])


def test_health_refuses_a_malformed_service_with_an_envelope(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(S, "http_get", _refuse_any_get)
    rc = S.main(["health", "--service", BAD_SERVICE])
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False and "--service" in str(_data(body)["error"])


def test_restore_absolute_refuses_a_malformed_service_with_an_envelope(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """The absolute form writes the service into each preset's location attribute."""
    template = tmp_path / "t.json"
    template.write_text(json.dumps({"presets": [{"buttonNumber": 1, "name": "A",
                                                 "location": "https://a.example/s"}]}),
                        encoding="utf-8")
    monkeypatch.setattr(P, "http_get", _refuse_any_get)
    rc = P.main(["restore", "--ip", "192.0.2.31", "--template", str(template),
                 "--service", 'http://192.0.2.10:8000" x="', "--absolute", "--confirm"])
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False and "--service" in str(_data(body)["error"])


# --- every script declares the Python uv run must give it -----------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
# The reference regex from PEP 723 (inline script metadata).
PEP723 = re.compile(r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$")


def _script_metadata(path: Path) -> dict[str, object]:
    blocks = [m for m in PEP723.finditer(path.read_text(encoding="utf-8")) if m.group("type") == "script"]
    assert len(blocks) == 1, f"{path.name}: {len(blocks)} script metadata blocks"
    content = "".join(line[2:] if line.startswith("# ") else line[1:]
                      for line in blocks[0].group("content").splitlines(keepends=True))
    return tomllib.loads(content)


@pytest.mark.parametrize("path", sorted(SCRIPT_DIR.glob("*.py")), ids=lambda p: p.name)
def test_every_script_declares_python_3_11_and_no_dependencies(path: Path) -> None:
    """Without the block, `uv run` takes whatever Python it finds first, and a 3.10 fails at the
    first 3.11-only import with a traceback instead of uv fetching a new enough one."""
    meta = _script_metadata(path)
    assert meta.get("requires-python") == ">=3.11"
    assert meta.get("dependencies") == []


# --- --ip is an IPv4 address, checked where it enters (R1-9) ----------------------------------

BAD_IPS = ["192.0.2.31:8090/presets?x=", "192.0.2.31/x", "speaker.example", "192.0.2.031",
           "2001:db8::31", "192.0.2.31\r\nsys reboot", ""]


def _refuse_every_link_call(*_args: object, **_kwargs: object) -> NoReturn:
    raise AssertionError("nothing may reach a speaker for a refused --ip")


def _no_calls() -> C.SpeakerLink:
    return C.SpeakerLink(get=_refuse_every_link_call, get_any_status=_refuse_every_link_call,
                         post=_refuse_every_link_call, telnet=_refuse_every_link_call,
                         port_open=_refuse_every_link_call, date_header=_refuse_every_link_call)


def _find_ip(ip: str) -> int:
    return F.run(["--ip", ip], link=_no_calls())


def _onboard_ip(ip: str) -> int:
    return O.run(["--ip", ip, "state"], link=_no_calls())


def _presets_ip(ip: str) -> int:
    return P.run(["backup", "--ip", ip, "--outdir", "/opt/soundtouch/not-written"],
                 link=_no_calls())


@pytest.mark.parametrize("ip", BAD_IPS)
@pytest.mark.parametrize("run", [_find_ip, _onboard_ip, _presets_ip],
                         ids=["find", "onboard", "presets"])
def test_an_ip_that_is_not_an_ipv4_address_is_refused_with_an_envelope(
        capsys: pytest.CaptureFixture[str], ip: str, run: Callable[[str], int]) -> None:
    """--ip goes into URL authorities, telnet hosts and a backup's file name."""
    rc = run(ip)
    body = _envelope(capsys)
    assert rc == 2 and body["ok"] is False and "--ip" in str(_data(body)["error"])
