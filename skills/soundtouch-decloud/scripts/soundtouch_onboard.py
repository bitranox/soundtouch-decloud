#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Take one speaker onto the local service, or report where it stands.

    uv run scripts/soundtouch_onboard.py --ip 192.0.2.31 state
    uv run scripts/soundtouch_onboard.py --ip 192.0.2.31 --service http://192.0.2.10:8000 migrate --confirm
    uv run scripts/soundtouch_onboard.py --ip 192.0.2.31 --service http://192.0.2.10:8000 enable-ssh --confirm
    uv run scripts/soundtouch_onboard.py --ip 192.0.2.31 reboot --confirm
    uv run scripts/soundtouch_onboard.py --ip 192.0.2.31 play --preset 1 --expect "Example Radio" --confirm

Nothing that changes the speaker runs without --confirm.
"""

from __future__ import annotations

import argparse
import html
import sys
import time
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import assert_never

try:
    from soundtouch_core import (API_PORT, SSH_PORT, MigrationVerdict, RadioSources,
                                 ServiceUrls, SpeakerError,
                                 SpeakerLink, build_enable_ssh_commands, build_url_commands,
                                 emit_envelope,
                                 http_date_header, http_get, http_get_any_status, parse_presets,
                                 parse_service, parse_speaker_ip, parse_sources, parse_urls, port_open,
                                 service_urls, speaker_post, telnet_run)
except ModuleNotFoundError:  # pragma: no cover - direct execution from another directory
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    from soundtouch_core import (API_PORT, SSH_PORT, MigrationVerdict, RadioSources,
                                 ServiceUrls, SpeakerError,
                                 SpeakerLink, build_enable_ssh_commands, build_url_commands,
                                 emit_envelope,
                                 http_date_header, http_get, http_get_any_status, parse_presets,
                                 parse_service, parse_speaker_ip, parse_sources, parse_urls, port_open,
                                 service_urls, speaker_post, telnet_run)

__all__ = ["Command", "MigrationVerdict", "NowPlaying", "build_parser", "migration_verdict",
           "account_uuid", "wait_down", "wait_up", "wait_port", "main", "run"]

# How long to keep asking for port 22 after the injection is written. The default form
# only stores the value, so a unit that fires it at the next boot cannot answer inside any
# window; the short wait is for the units that fire on their next read cycle. The full
# form reboots itself, and sshd comes up well after the API port.
SSH_WAIT_STORED = 30.0
SSH_WAIT_FULL = 150.0


class Command(StrEnum):
    """The subcommands, spelled as the user types them and as the envelope reports them."""

    STATE = "state"
    MIGRATE = "migrate"
    REBOOT = "reboot"
    ENABLE_SSH = "enable-ssh"
    PLAY = "play"


class NowPlayingSource(StrEnum):
    """The now_playing source word this script acts on; every other source is firmware text."""

    STANDBY = "STANDBY"
    SETUP = "SETUP"


# The other shape of "stuck in setup": once a key has been pressed, /now_playing answers this error
# document (with status 500) instead of a SETUP source. Matched on the attribute, not on the text.
SETUP_ERROR = 'name="EVENT_IN_WRONG_STATE"'

STUCK_NOTE = ("The speaker is stuck in setup and refuses every source: /now_playing answers "
              "EVENT_IN_WRONG_STATE or source SETUP. Clear it with a POWER key press over HTTP and "
              "try again; see troubleshooting.md, 'It answers, and refuses every source'.")


class PlayStatus(StrEnum):
    """The playStatus word that means audio is running; every other status is firmware text."""

    PLAY_STATE = "PLAY_STATE"


class KeyState(StrEnum):
    """A /key press is two posts, and the speaker acts on the release."""

    PRESS = "press"
    RELEASE = "release"


class Key(StrEnum):
    """The fixed key names this script presses; preset keys are built by preset_key."""

    POWER = "POWER"


def preset_key(button: int) -> str:
    """The key name for one preset button, as the speaker spells it."""
    return f"PRESET_{button}"


@dataclass(frozen=True)
class NowPlaying:
    """One /now_playing reading.

    The source defaults to "" and the status and item to "-" when the speaker left the field out,
    so a reading with nothing in it can never equal STANDBY, PLAY_STATE or a station name.
    """

    source: str
    play_status: str
    item_name: str
    setup_error: bool = False

    @property
    def is_standby(self) -> bool:
        return self.source == NowPlayingSource.STANDBY

    @property
    def is_stuck_in_setup(self) -> bool:
        return self.setup_error or self.source == NowPlayingSource.SETUP

    @property
    def is_playing(self) -> bool:
        return self.play_status == PlayStatus.PLAY_STATE


@dataclass(frozen=True)
class Options:
    """The parsed command line; subcommand-only options hold their neutral value elsewhere."""

    ip: str
    service: str | None
    command: Command
    confirm: bool
    sources_wait: float
    full_config: bool
    assume_paired: bool
    preset: int
    expect: str
    wait: float
    link: SpeakerLink

    @classmethod
    def from_namespace(cls, ns: argparse.Namespace, link: SpeakerLink) -> Options:
        return cls(ip=str(ns.ip), service=ns.service, command=Command(ns.cmd), link=link,
                   confirm=bool(getattr(ns, "confirm", False)),
                   sources_wait=float(getattr(ns, "sources_wait", 0.0)),
                   full_config=bool(getattr(ns, "full_config", False)),
                   assume_paired=bool(getattr(ns, "assume_paired", False)),
                   preset=int(getattr(ns, "preset", 0)),
                   expect=str(getattr(ns, "expect", "")),
                   wait=float(getattr(ns, "wait", 0.0)))


def parse_account_uuid(info: str) -> str:
    """The bound account out of an /info body, or "" when the field is absent."""
    if "<margeAccountUUID>" not in info:
        return ""
    return info.split("<margeAccountUUID>", 1)[1].split("</", 1)[0].strip()


def parse_volume(raw: str) -> int | None:
    """The actual volume out of a /volume body, or None when it is absent or not a number."""
    value = raw.split("<actualvolume>", 1)[1].split("<", 1)[0] if "<actualvolume>" in raw else ""
    return int(value) if value.isdigit() else None


def parse_now_playing(raw: str) -> NowPlaying:
    """Read one /now_playing body into its three fields, applying the documented defaults.

    The item name is unescaped: the speaker answers in XML, so "Rock & Roll" arrives as
    "Rock &amp; Roll" and would never match the name an owner types for --expect.
    """
    return NowPlaying(
        source=raw.split('source="', 1)[1].split('"', 1)[0] if 'source="' in raw else "",
        play_status=(raw.split("<playStatus>", 1)[1].split("</", 1)[0]
                     if "<playStatus>" in raw else "-"),
        item_name=(html.unescape(raw.split("<itemName>", 1)[1].split("</", 1)[0])
                   if "<itemName>" in raw else "-"),
        setup_error=SETUP_ERROR in raw)


def _link() -> SpeakerLink:
    """The real calls, looked up by module name when a command runs."""
    return SpeakerLink(get=http_get, get_any_status=http_get_any_status, post=_post,
                       telnet=telnet_run, port_open=port_open, date_header=http_date_header)


def account_uuid(ip: str, *, link: SpeakerLink | None = None) -> str:
    """The speaker's bound account, or "" - the precondition for the SSH injection."""
    link = _link() if link is None else link
    return parse_account_uuid(link.get(f"http://{ip}:{API_PORT}/info"))


def migration_verdict(urls: ServiceUrls, service: str | None = None) -> MigrationVerdict:
    """Is this speaker fully migrated - and, given the service address, migrated to IT?"""
    return MigrationVerdict(urls, None if service is None else service_urls(service))


def wait_down(ip: str, limit: float = 60.0, *, link: SpeakerLink | None = None) -> float | None:
    """Prove the speaker actually went down.

    A wait that only checks for "back up" reports success instantly when the reboot never happened,
    which is the case worth catching.
    """
    link = _link() if link is None else link
    start = time.monotonic()
    while time.monotonic() - start < limit:
        if not link.port_open(ip, API_PORT, timeout=2):
            return round(time.monotonic() - start, 1)
        time.sleep(2)
    return None


def wait_up(ip: str, limit: float = 180.0, *, link: SpeakerLink | None = None) -> float | None:
    """How long until the speaker's API port accepts again, or None inside the limit."""
    return wait_port(ip, API_PORT, limit, link=link)


def wait_port(ip: str, port: int, limit: float, *, link: SpeakerLink | None = None) -> float | None:
    """How long until this port accepts, or None inside the limit.

    Polled rather than read once because readiness is per-port: sshd starts after the API port
    answers, so a single immediate reading reports a slow start as a refusal.
    """
    link = _link() if link is None else link
    start = time.monotonic()
    while time.monotonic() - start < limit:
        if link.port_open(ip, port, timeout=2):
            return round(time.monotonic() - start, 1)
        time.sleep(3)
    return None


def _post(ip: str, path: str, body: str) -> None:
    """POST to the speaker; a refusal is a SpeakerError like every failed read, so `main` answers
    it with an envelope instead of a traceback."""
    speaker_post(ip, path, body)


def _key(ip: str, name: str, *, link: SpeakerLink) -> None:
    """Press and release a key. The release is sent even when the press post fails: the press can
    have reached the speaker although its reply did not come back, and a key left down stays down."""
    try:
        _key_state(ip, name, KeyState.PRESS, link)
    finally:
        _key_state(ip, name, KeyState.RELEASE, link)


def _key_state(ip: str, name: str, state: KeyState, link: SpeakerLink) -> None:
    link.post(ip, "key", f'<key state="{state}" sender="Gabbo">{name}</key>')
    time.sleep(0.4)


def _read_now_playing(ip: str, link: SpeakerLink) -> NowPlaying:
    # Status-blind on purpose: a speaker stuck in setup sends its diagnosis with status 500.
    return parse_now_playing(link.get_any_status(f"http://{ip}:{API_PORT}/now_playing"))


def _volume(ip: str, link: SpeakerLink) -> int | None:
    """The speaker's current volume, or None if it could not be read."""
    try:
        return parse_volume(link.get(f"http://{ip}:{API_PORT}/volume"))
    except SpeakerError:
        return None


def _wake(ip: str, link: SpeakerLink, limit: float = 20.0) -> None:
    """Take a speaker out of standby before a preset is pressed.

    A PRESET key pressed in standby only WAKES the speaker, onto whatever it played last, so a
    play proof run from standby measures the old station rather than the button it pressed.
    """
    if not _read_now_playing(ip, link).is_standby:
        return
    _key(ip, Key.POWER, link=link)
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline and not _reads_awake(ip, link):
        time.sleep(1)
    time.sleep(3)


def _reads_awake(ip: str, link: SpeakerLink) -> bool:
    """One poll of the wake wait. A failed read is "not awake yet": the wait is bounded, and a
    speaker coming out of standby can miss a read, as in _watch_play."""
    try:
        return not _read_now_playing(ip, link).is_standby
    except SpeakerError:
        return False


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, separate from main so the documented usage lines can be parsed in a test."""
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ip", required=True,
                        help="the speaker's IPv4 address (else exit 2)")
    parser.add_argument("--service", help="AfterTouch base URL, http(s)://host[:port] and nothing "
                        "else (needed for migrate and enable-ssh; with state, the URLs are "
                        "judged against it). migrate and enable-ssh write it into the speaker, "
                        "so they refuse a loopback (127.0.0.1, localhost), unspecified or "
                        "multicast host: the speaker would call itself")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("state", help="read the four service URLs and the radio sources; changes "
                                 "nothing")
    p_mig = sub.add_parser("migrate", help="rewrite the four service URLs")
    p_mig.add_argument("--confirm", action="store_true")
    p_reb = sub.add_parser("reboot", help="restart and wait for the radio sources")
    p_reb.add_argument("--confirm", action="store_true")
    p_reb.add_argument("--sources-wait", type=float, default=240.0)
    p_ssh = sub.add_parser("enable-ssh", help="open SSH over the diagnostic port")
    p_ssh.add_argument("--confirm", action="store_true")
    p_ssh.add_argument("--full-config", action="store_true",
                       help="the longer form, plus a reboot: only for a speaker where the default "
                            "form persists but port 22 stays refused")
    p_ssh.add_argument("--assume-paired", action="store_true",
                       help="proceed although /info reports no account. ONLY for firmware that "
                            "reports margeAccountUUID empty WHILE PAIRED (measured on the "
                            "Wireless Link Adapter, 20.0.6). Confirm the speaker really reaches "
                            "the service first - see access-and-rooting.md")
    p_play = sub.add_parser("play", help="play a preset and prove it really played")
    p_play.add_argument("--preset", type=int, default=1)
    p_play.add_argument("--expect", required=True,
                        help="station name that must appear (case-insensitive substring of "
                             "itemName). Required: without it an already-playing speaker passes "
                             "trivially. A station already playing before the press, even one "
                             "still buffering, counts only if the button stores exactly that name")
    p_play.add_argument("--wait", type=float, default=60.0)
    p_play.add_argument("--confirm", action="store_true",
                        help="required: this starts audio on the speaker, at its current volume")
    return parser


def _emit(command: Command, ok: bool, data: dict[str, object], code: int = 1) -> int:
    """One JSON envelope on every path. 1 is a definite no, 2 is a question left unanswered."""
    return emit_envelope(command.value, ok, data, code=code)


def _read_verdict(ip: str, service: str | None, link: SpeakerLink) -> MigrationVerdict:
    reply = link.telnet(ip, ["getpdo CurrentSystemConfiguration"])[0]
    return migration_verdict(parse_urls(reply.reply), service)


def _cmd_state(opts: Options) -> int:
    verdict = _read_verdict(opts.ip, opts.service, opts.link)
    sources = parse_sources(opts.link.get(f"http://{opts.ip}:{API_PORT}/sources"))
    return _emit(opts.command, verdict.ok, {**verdict.to_json(), "sources": sources.to_json()})


def _cmd_migrate(opts: Options) -> int:
    if not opts.service:
        return _emit(opts.command, False, {"error": "--service is required for migrate"}, code=2)
    if not opts.confirm:
        return _emit(opts.command, False,
                     {"would_run": build_url_commands(opts.service),
                      "note": "re-run with --confirm. The speaker must be restarted "
                              "afterwards for the radio sources to mount."})
    replies = opts.link.telnet(opts.ip, build_url_commands(opts.service))
    verdict = _read_verdict(opts.ip, opts.service, opts.link)
    truncated = [r.cmd for r in replies if not r.complete]
    return _emit(opts.command, verdict.ok and not truncated, {
        **verdict.to_json(),
        "telnet": [r.to_json() for r in replies],
        "truncated_replies": truncated,
        "next": ("This is the LIVE configuration. Only a reboot shows what was "
                 "persisted, and the radio sources do not mount until then: run "
                 "`reboot --confirm` next, then check `state` again."),
    })


def _cmd_enable_ssh(opts: Options) -> int:
    command = opts.command
    if not opts.service:
        return _emit(command, False, {"error": "--service is required for enable-ssh"}, code=2)
    if opts.link.port_open(opts.ip, SSH_PORT):
        return _emit(command, True, {"note": "port 22 is already open; nothing to do"})
    bound = account_uuid(opts.ip, link=opts.link)
    if not bound and not opts.assume_paired:
        return _emit(command, False, {"error": "this speaker has no account bound, so it never reads "
                                               "margeServerUrl and the injection would do nothing at "
                                               "all - silently. Bind an account first (see "
                                               "migration.md), then run this again. If this is "
                                               "firmware that reports the field empty WHILE paired "
                                               "(the Wireless Link Adapter on 20.0.6 does), confirm "
                                               "the speaker reaches the service and re-run with "
                                               "--assume-paired."}, code=2)
    commands = build_enable_ssh_commands(opts.service, full_config=opts.full_config)
    if not opts.confirm:
        return _emit(command, False, {"would_run": commands,
                                      "account": bound or "(empty; proceeding on --assume-paired)",
                                      "note": "re-run with --confirm. This writes shell text into a "
                                              "live configuration value, which migrate must clean up "
                                              "afterwards."})
    replies = opts.link.telnet(opts.ip, commands)
    limit = SSH_WAIT_FULL if opts.full_config else SSH_WAIT_STORED
    opened = (wait_up(opts.ip, link=opts.link) is not None
              and wait_port(opts.ip, SSH_PORT, limit, link=opts.link) is not None)
    # Visible in the envelope on purpose: a run that skipped the precondition must say
    # so, or a later reader cannot tell a bypassed check from a satisfied one.
    bypass: dict[str, object] = (
        {} if bound else {"precondition_bypassed": "margeAccountUUID empty; --assume-paired given"})
    report: dict[str, object] = {"telnet": [r.to_json() for r in replies],
                                 "truncated_replies": [r.cmd for r in replies if not r.complete],
                                 "ssh_open": opened, **bypass}
    if opened:
        return _emit(command, True, {**report,
                                     "next": "Now run `migrate --confirm` to rewrite the four URLs "
                                             "WITHOUT the injected shell text, then persist the "
                                             "marker, or SSH is gone at the next reboot and the "
                                             "account URL keeps shell commands in it."})
    if opts.full_config:
        return _emit(command, False, {**report,
                                      "next": "Port 22 is still refused after the full form's own "
                                              "reboot. Some units never start sshd over telnet at "
                                              "all and need the serial or U-Boot route, which is "
                                              "outside this skill."})
    return _emit(command, False, {**report,
                                  "next": "The injection is STORED but not live yet, which is not a "
                                          "failure. `envswitch boseurls set` writes the stored "
                                          "configuration, and the shell text runs when the speaker "
                                          "reads that value as its RUNTIME margeServerUrl - measured "
                                          "on an ST20 on 27.0.6, at the next boot, and `state` "
                                          "cannot show it before then. Run `reboot --confirm`, then "
                                          "check port 22 again. Escalate to --full-config only if it "
                                          "is still refused after that reboot."}, code=2)


def _wait_for_sources(ip: str, limit: float, link: SpeakerLink) -> RadioSources:
    """Poll /sources until internet radio is ready (see RadioSources.radio_ready) or the limit
    passes; the last reading."""
    ready = RadioSources({})
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        try:
            ready = parse_sources(link.get(f"http://{ip}:{API_PORT}/sources"))
        except SpeakerError:
            time.sleep(5)
            continue
        if ready.radio_ready():
            break
        time.sleep(5)
    return ready


def _cmd_reboot(opts: Options) -> int:
    command = opts.command
    if not opts.confirm:
        return _emit(command, False, {"note": "re-run with --confirm; the speaker will restart and "
                                              "be unavailable for about 80 seconds"})
    # Measured on two ST20s on 27.0.6: a reboot brought them back at volume 10, not the
    # owner's 41, so the volume is read first and put back once the sources are up.
    volume_before = _volume(opts.ip, opts.link)
    opts.link.telnet(opts.ip, ["sys reboot"])
    down = wait_down(opts.ip, link=opts.link)
    if down is None:
        return _emit(command, False, {"error": "the speaker never went down, so the reboot did not "
                                               "happen"})
    up = wait_up(opts.ip, link=opts.link)
    if up is None:
        return _emit(command, False, {"down_after_s": down, "up_after_s": None,
                                      "volume_before": volume_before,
                                      "next": "The speaker did not come back on this address. One whose "
                                              "address comes from plain DHCP can return on another "
                                              "one: run soundtouch_find.py --service <service> to "
                                              "find it, then give it a DHCP reservation. Its volume "
                                              f"was {volume_before} before the reboot."})
    ready = _wait_for_sources(opts.ip, opts.sources_wait, opts.link)
    volume_after = _volume(opts.ip, opts.link)
    if volume_before is not None and volume_after != volume_before:
        try:
            opts.link.post(opts.ip, "volume", f"<volume>{volume_before}</volume>")
            time.sleep(1)
        except SpeakerError:
            pass
        volume_after = _volume(opts.ip, opts.link)
    return _emit(command,
                 ready.radio_ready()
                 and (volume_before is None or volume_after == volume_before),
                 {"down_after_s": down, "up_after_s": up, "sources": ready.to_json(),
                  "volume_before": volume_before, "volume_after": volume_after})


def _cmd_play(opts: Options) -> int:
    command = opts.command
    if not opts.confirm:
        return _emit(command, False, {"note": f"re-run with --confirm; this presses {preset_key(opts.preset)}"
                                               " and starts audio at the speaker's current volume. "
                                               "Turn the volume down first."})
    # Checked before anything is pressed: a key press cannot play on a speaker stuck in setup, and
    # the run would otherwise end as a plain timeout that names nothing.
    if _read_now_playing(opts.ip, opts.link).is_stuck_in_setup:
        return _emit_stuck(opts, PlayWatch(states=(), item="-", stuck=True))
    _wake(opts.ip, opts.link)
    # Read after the wake and right before the press: a station already playing then is what the
    # speaker did before the button, so finding it again afterwards proves nothing by itself.
    before = _read_now_playing(opts.ip, opts.link)
    proof = PlayProof(before=before, preset_name=_preset_name(opts.ip, opts.preset, opts.link),
                      expect=opts.expect)
    _key(opts.ip, preset_key(opts.preset), link=opts.link)
    watch = _watch_play(opts, proof)
    if watch.stuck:
        return _emit_stuck(opts, watch)
    return _emit(command, watch.proof is not None,
                 {"preset": opts.preset, "expect": opts.expect, "before": proof.step(before),
                  "preset_name": proof.preset_name, "itemName": watch.item,
                  "states": list(watch.states), "proof": watch.proof})


@dataclass(frozen=True)
class PlayWatch:
    """What the speaker reported after the preset press, in order of first appearance.

    `proof` names why the press counts as having played the station ("changed" or
    "preset-name"), None when it does not.
    """

    states: tuple[str, ...]
    item: str
    stuck: bool
    proof: str | None = None


@dataclass(frozen=True)
class PlayProof:
    """What a reading after the press must show to prove the PRESS played the expected station.

    Playing, and naming --expect (case-insensitive substring), and caused by the press: either the
    speaker showed another STATION than `before` at some point after the press, or the station
    playing is exactly the name the pressed button stores (pressing the button of the station that
    already plays changes nothing on screen). The same station still playing from before the press
    is not proof, and neither is its status changing: the station a wake resumed finishes
    buffering on its own, so BUFFERING_STATE turning into PLAY_STATE says nothing about the press.
    """

    before: NowPlaying
    preset_name: str
    expect: str

    @staticmethod
    def step(reading: NowPlaying) -> str:
        return f"{reading.item_name}/{reading.play_status}"

    def differs(self, reading: NowPlaying) -> bool:
        """Another station than before the press; a status change alone does not count."""
        return reading.item_name != self.before.item_name

    def judge(self, reading: NowPlaying, *, changed: bool) -> str | None:
        if not reading.is_playing or self.expect.lower() not in reading.item_name.lower():
            return None
        if changed:
            return "changed"
        if self.preset_name and reading.item_name == self.preset_name:
            return "preset-name"
        return None


def _preset_name(ip: str, preset: int, link: SpeakerLink) -> str:
    """The itemName the button stores, "" when it cannot be read or the slot carries none."""
    try:
        item = parse_presets(link.get(f"http://{ip}:{API_PORT}/presets")).items.get(preset)
    except SpeakerError:
        return ""
    return item.name if item is not None else ""


def _watch_play(opts: Options, proof: PlayProof) -> PlayWatch:
    """Poll /now_playing until the press is proven to play the expected station, the speaker shows
    it is stuck in setup, or the wait runs out."""
    states: list[str] = []
    item = "-"
    changed = False
    deadline = time.monotonic() + opts.wait
    while time.monotonic() < deadline:
        try:
            reading = _read_now_playing(opts.ip, opts.link)
        except SpeakerError:
            time.sleep(2)
            continue
        if reading.is_stuck_in_setup:
            return PlayWatch(tuple(states), item, stuck=True)
        item = reading.item_name
        step = proof.step(reading)
        if not states or states[-1] != step:
            states.append(step)
        changed = changed or proof.differs(reading)
        verdict = proof.judge(reading, changed=changed)
        if verdict is not None:
            return PlayWatch(tuple(states), item, stuck=False, proof=verdict)
        time.sleep(2)
    return PlayWatch(tuple(states), item, stuck=False)


def _emit_stuck(opts: Options, watch: PlayWatch) -> int:
    """A definite no: the speaker answered, and its answer is that it cannot play anything."""
    return _emit(opts.command, False, {"preset": opts.preset, "expect": opts.expect,
                                       "itemName": watch.item, "states": list(watch.states),
                                       "stuck_in_setup": True, "note": STUCK_NOTE})


def main(argv: list[str] | None = None) -> int:
    return run(argv)


def run(argv: list[str] | None = None, *, link: SpeakerLink | None = None) -> int:
    """main with every call to the speaker behind one SpeakerLink."""
    opts = Options.from_namespace(build_parser().parse_args(argv),
                                  _link() if link is None else link)
    try:
        opts = replace(opts, ip=parse_speaker_ip(opts.ip))
    except ValueError as exc:
        return _emit(opts.command, False, {"error": str(exc)}, code=2)
    if opts.service is not None:
        try:
            # migrate and enable-ssh write the address into the speaker; the rest only read.
            writes = opts.command in (Command.MIGRATE, Command.ENABLE_SSH)
            opts = replace(opts, service=parse_service(opts.service, written_to_speakers=writes))
        except ValueError as exc:
            return _emit(opts.command, False, {"error": f"--service: {exc}"}, code=2)
    try:
        match opts.command:
            case Command.STATE:
                return _cmd_state(opts)
            case Command.MIGRATE:
                return _cmd_migrate(opts)
            case Command.ENABLE_SSH:
                return _cmd_enable_ssh(opts)
            case Command.REBOOT:
                return _cmd_reboot(opts)
            case Command.PLAY:
                return _cmd_play(opts)
            case _:
                assert_never(opts.command)
    except SpeakerError as exc:
        # The speaker did not answer, so the question is open rather than answered no.
        return _emit(opts.command, False, {"error": str(exc)}, code=2)


if __name__ == "__main__":
    sys.exit(main())
