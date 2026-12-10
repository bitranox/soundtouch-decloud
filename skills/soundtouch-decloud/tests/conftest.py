"""Put the skill's scripts on sys.path so tests can import them by module name, and provide a
stand-in `docker` for the code paths that run the real command."""
import json
import os
import pathlib
import stat
import sys
from collections.abc import Callable

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

# The stand-in's own logic: answers `--version`, `compose version` and `info` as configured in
# answers.json beside it, and logs every argv to calls.jsonl. Python, so it runs the same on
# every OS; a tiny shell or batch wrapper puts it on PATH under the name `docker`.
_STANDIN = '''
import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
answers = json.loads((here / "answers.json").read_text(encoding="utf-8"))
with (here / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
key = "info" if sys.argv[1:2] == ["info"] else " ".join(sys.argv[1:])
out, err, rc = answers.get(key, ["", "unknown command", 1])
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(rc)
'''

DockerStandIn = Callable[..., pathlib.Path]


@pytest.fixture
def docker_standin(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> DockerStandIn:
    """Put a stand-in `docker` first on PATH; returns a function that sets its answers and
    returns the calls log. Each answer is (stdout, stderr, exit code)."""
    bin_dir = tmp_path / "standin-bin"
    bin_dir.mkdir()
    script = bin_dir / "docker_standin.py"
    script.write_text(_STANDIN, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "docker.cmd").write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = bin_dir / "docker"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    def answer(*, compose: tuple[str, str, int] = ("Docker Compose version v2.0.0-test\n", "", 0),
               info: tuple[str, str, int] = ("27.0.0-test\n", "", 0)) -> pathlib.Path:
        answers = {"--version": ["Docker version 27.0.0-test\n", "", 0],
                   "compose version": list(compose), "info": list(info)}
        (bin_dir / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
        return bin_dir / "calls.jsonl"

    answer()
    return answer
