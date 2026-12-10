"""Tests for the prerequisite check.

The point of this script is that it works on a machine where the tools are MISSING, so most of
these run with the lookup injected and nothing on the real PATH. A checker only tested where
everything is installed has never been asked the question it exists to answer.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import soundtouch_preflight as P
from soundtouch_service import INSTALL_HINTS


def _which(*present: str) -> P.WhichFn:
    """A PATH lookup that finds exactly the named tools and nothing else."""
    return lambda name: f"/usr/bin/{name}" if name in present else None


def _version(_argv: list[str]) -> str:
    return "1.2.3"


# --- platform detection ---------------------------------------------------------------------

def test_an_explicit_system_wins_over_detection():
    assert P.detect_system("Ubuntu") == "ubuntu"
    assert P.detect_system("  MacOS  ") == "macos"


@pytest.mark.parametrize(("content", "expected"), [
    ('ID=debian\n', "debian"),
    ('ID=ubuntu\nID_LIKE=debian\n', "debian"),
    ('ID=raspbian\nID_LIKE="debian"\n', "debian"),
    ('ID=fedora\n', "fedora"),
    ('ID=rocky\nID_LIKE="rhel centos fedora"\n', "fedora"),
    ('ID=alpine\n', "alpine"),
])
def test_the_linux_family_is_read_from_os_release(tmp_path: Path, content: str, expected: str) -> None:
    path = tmp_path / "os-release"
    path.write_text(content, encoding="utf-8")
    assert P.linux_family(str(path)) == expected


def test_a_missing_os_release_is_not_a_crash(tmp_path: Path) -> None:
    assert P.linux_family(str(tmp_path / "nope")) == "linux"


# --- the individual checks ------------------------------------------------------------------

def test_uv_present_is_reported_with_its_version():
    result = P.check_uv("debian", which=_which("uv"), version=_version)
    assert result.present is True
    assert result.detail == "1.2.3"


def test_uv_missing_carries_an_install_instruction():
    result = P.check_uv("debian", which=_which(), version=_version)
    assert result.present is False
    assert "astral.sh/uv/install.sh" in (result.install or "")


def test_the_uv_instruction_is_the_windows_one_on_windows():
    result = P.check_uv("windows", which=_which(), version=_version)
    assert "install.ps1" in (result.install or "")
    assert "install.sh" not in (result.install or "")


def test_docker_is_present_whenever_the_engine_is_installed():
    result = P.check_docker("debian", which=_which("docker"), version=_version)
    assert result.present is True


def test_docker_missing_is_reported_without_running_anything():
    result = P.check_docker("debian", which=_which(), version=_version)
    assert (result.present, result.detail) == (False, "not on PATH")


def test_compose_absent_is_its_own_finding_and_docker_stays_present():
    """The case this split exists for.

    Folding the two together got the verdict right and the advice wrong: somebody who had just
    installed Docker was told to install Docker. Docker must read present, compose must read
    absent, and the instruction must be about the PLUGIN.
    """
    def version(argv: list[str]) -> str:
        return "" if "compose" in argv else "1.2.3"

    which = _which("docker")
    docker = P.check_docker("debian", which=which, version=version)
    compose = P.check_compose("debian", which=which, version=version)
    assert docker.present is True
    assert compose.present is False
    assert "docker-compose-plugin" in (compose.install or "")
    assert "get.docker.com" not in (compose.install or "")


def test_compose_is_not_probed_when_docker_is_absent():
    """With no engine there is nothing to ask, and the hint says so for the platform."""
    compose = P.check_compose("windows", which=_which(), version=_version)
    assert (compose.present, compose.detail) == (False, "not available")
    assert "Docker Desktop" in (compose.install or "")


def test_compose_present_reports_its_version():
    result = P.check_compose("debian", which=_which("docker"), version=_version)
    assert (result.present, result.detail) == (True, "1.2.3")


def test_the_docker_instruction_follows_the_platform():
    assert "docker.com" in (P.check_docker("windows", which=_which(), version=_version).install or "")
    assert "get.docker.com" in (P.check_docker("debian", which=_which(), version=_version).install or "")


def test_pytest_is_reported_but_never_required():
    result = P.check_pytest(which=_which(), version=_version)
    assert result.required is False
    assert result.present is False


def test_without_uv_the_running_python_is_the_one_reported():
    import platform
    assert P.check_python(which=_which(), version=_version).detail == platform.python_version()


def test_with_uv_the_interpreter_uv_run_would_use_is_the_one_judged(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Every other script runs under `uv run`, which picks its own interpreter from the scripts'
    requires-python. An old python3 beside a uv that finds 3.11 is fine; a new python3 beside a
    uv that finds none is not, because uv run is what the owner types."""
    asked: list[list[str]] = []

    def finds(argv: list[str]) -> str:
        asked.append(argv)
        return "/opt/uv/python3.13/bin/python3"
    monkeypatch.setattr(P.sys, "version_info", (3, 9, 0, "final", 0))
    result = P.check_python(which=_which("uv"), version=finds)
    assert result.present is True
    assert "/opt/uv/python3.13/bin/python3" in result.detail
    assert asked == [["uv", "python", "find", ">=3.11"]]


def test_with_uv_finding_no_new_enough_python_it_is_missing() -> None:
    result = P.check_python(which=_which("uv"), version=lambda _argv: "")
    assert result.present is False
    assert "finds no Python >=3.11" in result.detail



# --- the python3 the DHCP check runs on -----------------------------------------------------

def _versions(python3: str) -> P.VersionFn:
    """uv finds a 3.13; plain `python3` reports `python3`; everything else answers 1.2.3."""
    def answer(argv: list[str]) -> str:
        if argv[:3] == ["uv", "python", "find"]:
            return "/opt/uv/python3.13/bin/python3"
        if argv[0] == "python3":
            return python3
        return "1.2.3"
    return answer


def _dhcp_row(results: list[P.CheckResult]) -> P.CheckResult:
    rows = [r for r in results if r.tool is P.Tool.PYTHON3]
    assert len(rows) == 1, [r.tool for r in results]
    return rows[0]


def test_on_linux_an_old_python3_for_the_dhcp_check_fails_the_preflight() -> None:
    """uv run gives the other scripts a new Python; the DHCP check runs as `sudo python3`."""
    results = P.run_checks("debian", which=_which("uv", "python3", "docker"),
                           version=_versions("3.10.12"))
    row = _dhcp_row(results)
    assert row.required is True and row.present is False
    assert "3.10.12" in row.detail
    assert "uv python find" in (row.install or "")
    assert [r.tool for r in results if r.required and not r.present] == [P.Tool.PYTHON3]


def test_on_linux_a_new_enough_python3_passes_the_dhcp_row() -> None:
    results = P.run_checks("debian", which=_which("uv", "python3", "docker"),
                           version=_versions("3.12.3"))
    row = _dhcp_row(results)
    assert row.present is True and "3.12.3" in row.detail


def test_on_linux_no_python3_on_path_is_reported_missing() -> None:
    results = P.run_checks("fedora", which=_which("uv", "docker"), version=_versions(""))
    row = _dhcp_row(results)
    assert row.present is False


@pytest.mark.parametrize("system", ["windows", "macos"])
def test_off_linux_there_is_no_dhcp_row(system: str) -> None:
    """The DHCP check runs on Linux only."""
    results = P.run_checks(system, which=_which("uv", "python3", "docker"), version=_versions("3.9.2"))
    assert P.Tool.PYTHON3 not in [r.tool for r in results]


def test_without_uv_the_python_row_already_judges_this_python3() -> None:
    """Without uv the interpreter running this file is the one judged, so a second row would
    report the same thing twice."""
    results = P.run_checks("debian", which=_which("python3"), version=_versions("3.10.12"))
    assert P.Tool.PYTHON3 not in [r.tool for r in results]

# --- the whole run --------------------------------------------------------------------------

def test_nothing_installed_names_every_required_tool():
    results = P.run_checks("debian", which=_which(), version=_version)
    missing = [r.tool for r in results if r.required and not r.present]
    assert missing == [P.Tool.UV, P.Tool.DOCKER, P.Tool.COMPOSE]


def test_pytest_absent_does_not_make_the_run_fail():
    results = P.run_checks("debian", which=_which("uv", "python3", "docker"),
                           version=_versions("3.12.3"))
    assert [r.tool for r in results if r.required and not r.present] == []


def test_every_check_carries_a_reason_the_owner_can_read():
    for result in P.run_checks("debian", which=_which(), version=_version):
        assert result.why


def test_every_missing_required_tool_carries_an_install_instruction():
    """A report that says something is missing and not how to fix it is half a check."""
    for result in P.run_checks("debian", which=_which(), version=_version):
        if not result.present:
            assert result.install, result.tool


# --- the CLI --------------------------------------------------------------------------------

def test_the_cli_exits_zero_and_prints_an_envelope_on_this_machine(capsys: pytest.CaptureFixture[str]) -> None:
    rc = P.main([])
    body = json.loads(capsys.readouterr().out)
    assert set(body) >= {"ok", "command", "data"}
    assert body["command"] == "preflight"
    assert rc in (0, 1)          # depends on what is installed here; the shape is what is asserted
    assert (rc == 0) == body["ok"]


def test_an_unknown_system_still_answers_rather_than_failing(capsys: pytest.CaptureFixture[str]) -> None:
    assert P.main(["--system", "haiku"]) in (0, 1)
    body = json.loads(capsys.readouterr().out)
    assert body["data"]["system"] == "haiku"


def test_the_parser_accepts_the_documented_usage():
    assert P.build_parser().parse_args(["--system", "ubuntu"]).system == "ubuntu"
    assert P.build_parser().parse_args([]).system == ""


def test_every_version_reported_comes_from_the_injected_seam():
    """The control for the seam itself.

    Forwarding only the PATH lookup left the version calls hitting the real machine, so a test
    pretending docker was installed still asked the actual docker for its version: it passed
    wherever docker happened to exist and failed on a runner without it. Asserting the reported
    detail is the injected sentinel catches that directly - a half-forwarded seam reports the real
    machine's version string here, or an empty one, and neither is the sentinel.
    """
    results = P.run_checks("debian", which=_which("uv", "python3", "docker", "pytest"),
                           version=lambda _argv: "INJECTED")
    assert [r.tool for r in results] == [P.Tool.PYTHON, P.Tool.PYTHON3, P.Tool.UV, P.Tool.DOCKER,
                                         P.Tool.COMPOSE, P.Tool.PYTEST]
    for result in results:
        assert "INJECTED" in result.detail, result
        # python3's answer must be a version number to pass, and "INJECTED" is none.
        assert result.present is (result.tool is not P.Tool.PYTHON3), result


# --- the output records ---------------------------------------------------------------------

def test_a_result_serialises_with_install_only_when_it_has_one():
    """The install key is absent, not null, so the envelope's shape does not change."""
    bare = P.CheckResult(tool=P.Tool.PYTHON, required=True, present=True, detail="3.13", why="w")
    assert list(bare.to_json()) == ["tool", "required", "present", "detail", "why"]
    full = P.CheckResult(tool=P.Tool.UV, required=True, present=False, detail="d", why="w",
                         install="i")
    assert list(full.to_json()) == ["tool", "required", "present", "detail", "why", "install"]
    assert full.to_json()["tool"] == "uv"


def test_a_missing_python_gains_an_install_line_and_the_original_is_untouched(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(P.sys, "version_info", (3, 9, 0, "final", 0))
    result = P.run_checks("debian", which=_which(), version=_version)[0]
    assert result.present is False
    assert "apt install python3" in (result.install or "")
    assert P.check_python().install is None


def test_an_owner_answer_gets_its_family_s_compose_and_python_advice():
    """`--system ubuntu` is what an owner types; it must not fall back to the generic hint."""
    compose = P.check_compose("ubuntu", which=_which(), version=_version)
    assert compose.install == P.check_compose("debian", which=_which(), version=_version).install
    assert "apt" in (compose.install or "")


def test_every_owner_answer_the_docker_hints_know_maps_to_a_known_family():
    for answer in INSTALL_HINTS:
        assert P.system_family(answer) in set(P.SystemFamily), answer


OLD_PYTHONS = [name for name in ("python3.9", "python3.10") if shutil.which(name)]


@pytest.mark.skipif(not OLD_PYTHONS, reason="no Python 3.9 or 3.10 on PATH to run the script under")
@pytest.mark.parametrize("interpreter", OLD_PYTHONS)
def test_preflight_reports_a_python_older_than_the_floor_instead_of_crashing(
        interpreter: str, tmp_path: Path) -> None:
    """The owner most likely to need this check is the one whose Python is too old for the rest."""
    script = Path(P.__file__).resolve()
    # Run with nothing else on PATH: with uv there, the check judges the interpreter uv run would
    # pick instead (see test_with_uv_the_interpreter_uv_run_would_use_is_the_one_judged).
    alone = tmp_path / "bin"
    alone.mkdir()
    real = Path(shutil.which(interpreter) or interpreter).resolve()
    run = subprocess.run([str(real), str(script), "--system", "ubuntu"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=60, check=False, env={"PATH": str(alone)})
    out = json.loads(run.stdout)
    python = next(c for c in out["data"]["checks"] if c["tool"] == "python")
    assert run.returncode == 1 and python["present"] is False, run.stderr
    assert "apt" in python["install"]
