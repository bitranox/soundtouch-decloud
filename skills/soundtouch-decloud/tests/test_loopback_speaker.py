"""The real telnet client and port probe against a loopback speaker, in the default offline run.

Every other test puts a double in place of `telnet_run` and `port_open`, so the socket code itself
(the prompt handshake, CRLF framing, reading each reply to its prompt, a refused port) would only
ever run against a real speaker. This one binds a spare loopback address on the diagnostic and API
ports and answers the way a speaker's diagnostic port does, then drives the scripts through their
`run(..., link=...)` seam with the real socket calls left in place and only HTTP replaced.
"""
from __future__ import annotations

import contextlib
import json
import re
import socket
import struct
import sys
import threading
from collections.abc import Iterator

import pytest
import soundtouch_core as C
import soundtouch_find as F
import soundtouch_onboard as O
from soundtouch_core import API_PORT, TELNET_PORT, ServiceUrls, UrlField

IP = "127.0.0.12"
SERVICE = "http://192.0.2.10:8000"
CLOUD = {UrlField.MARGE: "https://streaming.bose.com",
         UrlField.STATS: "https://events.api.bosecm.com",
         UrlField.SW_UPDATE: "https://worldwide.bose.com/updates/soundtouch",
         UrlField.BMX_REGISTRY: "https://content.api.bose.io/bmx/registry/v1/services"}
_SET = re.compile(r'sys configuration (\w+) "([^"]*)"')


class LoopbackSpeaker:
    """A speaker's diagnostic port on a real socket: a `->` prompt, one reply per CRLF command.

    `sys configuration <field> "<value>"` stores the value, `getpdo CurrentSystemConfiguration`
    prints the stored ones the way the firmware does, anything else is acknowledged. The API port
    only accepts, so `port_open` finds it open; SSH is never bound, so it reads closed.
    """

    def __init__(self, urls: dict[UrlField, str]) -> None:
        self.urls = dict(urls)
        self.received: list[str] = []
        # A command the box answers by dropping the connection with a reset (RST) rather than a
        # reply, as a box going down for a reboot may.
        self.reset_on: str | None = None
        self._listeners: list[socket.socket] = []
        self._threads: list[threading.Thread] = []

    def getpdo(self) -> str:
        body = "".join(f'  {field} {{\n    text: "{value}"\n  }}\n'
                       for field, value in self.urls.items())
        return f"CurrentSystemConfiguration {{\n{body}}}\r\n->"

    def answer(self, command: str) -> str:
        self.received.append(command)
        if command == "getpdo CurrentSystemConfiguration":
            return self.getpdo()
        found = _SET.fullmatch(command)
        if found is not None:
            self.urls[UrlField(found.group(1))] = found.group(2)
        return "OK\r\n->"

    def _talk(self, conn: socket.socket) -> None:
        with conn, conn.makefile("rb") as lines:
            conn.sendall(b"->")
            for raw in lines:
                command = raw.rstrip(b"\r\n").decode()
                if command == self.reset_on:
                    self.received.append(command)
                    # Linger on with a zero timeout: close() then sends RST instead of FIN.
                    linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    return
                conn.sendall(self.answer(command).encode())

    def _serve(self, listener: socket.socket, talk: bool) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = listener.accept()
                if talk:
                    threading.Thread(target=self._talk, args=(conn,), daemon=True).start()
                else:
                    conn.close()

    def start(self) -> None:
        for port, talk in ((TELNET_PORT, True), (API_PORT, False)):
            listener = socket.socket()
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind((IP, port))
            except OSError as exc:
                listener.close()
                self.stop()
                pytest.skip(f"cannot bind {IP}:{port}: {exc}")
            listener.listen(4)
            self._listeners.append(listener)
            thread = threading.Thread(target=self._serve, args=(listener, talk), daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        # shutdown() wakes the accept(), so the thread ends and the port is free for the next case.
        for listener in self._listeners:
            with contextlib.suppress(OSError):
                listener.shutdown(socket.SHUT_RDWR)
            listener.close()
        for thread in self._threads:
            thread.join(timeout=3.0)


@pytest.fixture
def speaker() -> Iterator[LoopbackSpeaker]:
    box = LoopbackSpeaker(CLOUD)
    box.start()
    yield box
    box.stop()


def _no_date(_ip: str) -> str | None:
    return None


def _http(url: str, timeout: float = 8.0) -> str:
    """The HTTP side of the speaker, which these tests are not about."""
    if url.endswith("/info"):
        return '<info deviceID="AABBCC0000A1"><name>Room1</name></info>'
    if url.endswith("/sources"):
        return '<sourceItem source="LOCAL_INTERNET_RADIO" status="READY" />'
    if url.endswith("/presets"):
        return "<presets></presets>"
    raise C.SpeakerError(f"{url}: not served by this test")


def _link() -> C.SpeakerLink:
    """Real telnet and port probe; HTTP and the clock read replaced."""
    return C.SpeakerLink(get=_http, get_any_status=_http, post=C.speaker_post,
                         telnet=C.telnet_run, port_open=C.port_open, date_header=_no_date)


def test_telnet_run_reads_each_reply_to_its_prompt(speaker: LoopbackSpeaker) -> None:
    replies = C.telnet_run(IP, ["getpdo CurrentSystemConfiguration", "sys reboot"], settle=0.0)
    assert [r.cmd for r in replies] == ["getpdo CurrentSystemConfiguration", "sys reboot"]
    assert all(r.complete for r in replies)
    assert C.parse_urls(replies[0].reply).get(UrlField.MARGE) == CLOUD[UrlField.MARGE]
    assert speaker.received == ["getpdo CurrentSystemConfiguration", "sys reboot"]


def _closed_port() -> int:
    """A port nothing listens on: bound to learn a free number, then released.

    Not SSH_PORT: a host's own sshd listening on every address answers on the loopback one too.
    """
    with socket.socket() as probe:
        probe.bind((IP, 0))
        return int(probe.getsockname()[1])


def test_port_open_tells_a_listening_port_from_a_closed_one(speaker: LoopbackSpeaker) -> None:
    assert (C.port_open(IP, TELNET_PORT), C.port_open(IP, API_PORT),
            C.port_open(IP, _closed_port(), timeout=1.0)) == (True, True, False)


def test_migrate_writes_the_urls_through_the_real_telnet_client(
        speaker: LoopbackSpeaker, capsys: pytest.CaptureFixture[str]) -> None:
    rc = O.run(["--ip", IP, "--service", SERVICE, "migrate", "--confirm"], link=_link())
    out = json.loads(capsys.readouterr().out)
    assert (rc, out["ok"]) == (0, True), out
    assert ServiceUrls(speaker.urls) == C.service_urls(SERVICE)
    assert speaker.received == [*C.build_url_commands(SERVICE), "getpdo CurrentSystemConfiguration"]


def test_find_reads_ports_and_urls_through_the_real_socket_calls(speaker: LoopbackSpeaker) -> None:
    state = F.speaker_state(IP, SERVICE, _link())
    # SSH is not asserted: the host's own sshd may answer on the loopback address.
    assert (state.ports[TELNET_PORT], state.ports[API_PORT]) == (True, True)
    assert state.telnet_error is None
    assert state.urls == ServiceUrls(CLOUD)
    assert state.info is not None and state.info.name == "Room1"  # HTTP came from the link
    assert F.classify(state) == F.SpeakerVerdict.NEEDS_MIGRATION


# --- a box that resets the connection as it goes down for a reboot (R3-4) ---------------------


def test_a_reset_after_the_command_is_an_unfinished_reply_not_an_error(
        speaker: LoopbackSpeaker) -> None:
    speaker.reset_on = "sys reboot"
    replies = C.telnet_run(IP, ["sys reboot"], settle=0.0)
    assert [(r.cmd, r.complete) for r in replies] == [("sys reboot", False)]


def test_a_reboot_the_box_answers_with_a_reset_still_waits_for_it(
        speaker: LoopbackSpeaker, capsys: pytest.CaptureFixture[str]) -> None:
    """The command was sent; whether the box went down is what wait_down proves next, so a
    connection that ends in a reset rather than a reply is no reason to stop there."""
    speaker.reset_on = "sys reboot"
    asked: list[int] = []

    def port_open(_ip: str, port: int, /, timeout: float = 3.0) -> bool:
        asked.append(port)
        return len(asked) > 1  # down at the first look, up at the next

    link = C.SpeakerLink(get=_http, get_any_status=_http, post=C.speaker_post,
                         telnet=C.telnet_run, port_open=port_open, date_header=_no_date)
    rc = O.run(["--ip", IP, "reboot", "--confirm"], link=link)
    out = json.loads(capsys.readouterr().out)
    assert speaker.received == ["sys reboot"]
    assert (out["data"].get("down_after_s"), out["data"].get("up_after_s")) == (0.0, 0.0), out
    assert rc == 0, out
