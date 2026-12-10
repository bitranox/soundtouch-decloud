#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Back up, harvest, validate, check and restore a speaker's presets.

    uv run scripts/soundtouch_presets.py harvest  --backup before.xml --out speaker.json
    uv run scripts/soundtouch_presets.py validate --template speaker.json
    uv run scripts/soundtouch_presets.py backup  --ip 192.0.2.31 --outdir ./backup
    uv run scripts/soundtouch_presets.py check   --ip 192.0.2.31 --template speaker.json
    uv run scripts/soundtouch_presets.py restore --ip 192.0.2.31 --template speaker.json --outdir ./backup --confirm
    uv run scripts/soundtouch_presets.py restore --ip 192.0.2.31 --template speaker.json --service http://192.0.2.10:8000 --absolute --outdir ./backup --confirm
    uv run scripts/soundtouch_presets.py relativize --ip 192.0.2.31 --outdir ./backup --confirm

Presets are written in the relative Orion form, which follows the service to a new address;
--absolute writes the host in, for firmware that cannot resolve a relative location. `relativize`
stores every host-bound preset on a speaker (absolute Orion, or the legacy /custom/v1/playback form)
again in the relative form; `check` and `restore` name those buttons under "host_bound", as a
warning that does not change the exit code. `restore` and `relativize` save the presets to --outdir
before their first write, and write nothing when that backup fails.
Nothing is written without --confirm.
Every subcommand prints a JSON envelope: exit 0 yes, 1 no, 2 error.
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

try:
    from soundtouch_core import (API_PORT, PLAYBACK_PATH, ContentItemType, PresetEntry,
                                 RadioSource, SpeakerError, SpeakerLink, StreamKind,
                                 classify_stream, emit_envelope, harvest_presets,
                                 http_date_header, http_get, http_get_any_status, open_http, read_capped,
                                 orion_location, parse_presets, port_open, speaker_post,
                                 telnet_run,
                                 parse_sources, playlist_targets, relative_orion_location,
                                 json_list, json_object, parse_service, parse_speaker_ip, relativize_plan,
                                 RelativizeStep, slots_to_write, stream_url_from_location)
except ModuleNotFoundError:  # pragma: no cover - direct execution from another directory
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    from soundtouch_core import (API_PORT, PLAYBACK_PATH, ContentItemType, PresetEntry,
                                 RadioSource, SpeakerError, SpeakerLink, StreamKind,
                                 classify_stream, emit_envelope, harvest_presets,
                                 http_date_header, http_get, http_get_any_status, open_http, read_capped,
                                 orion_location, parse_presets, port_open, speaker_post,
                                 telnet_run,
                                 parse_sources, playlist_targets, relative_orion_location,
                                 json_list, json_object, parse_service, parse_speaker_ip, relativize_plan,
                                 RelativizeStep, slots_to_write, stream_url_from_location)

REQUIRED_FIELDS = ("buttonNumber", "name", "location")
# A kept entry (an album, a library track) is not a stream, so fetching it proves nothing. It is
# reported as what it is instead of being counted as unplayable, which would fail every validate.
KEPT_NOTE = "not radio; left as it is"
# Since AfterTouch v0.137.0 a preset written to one speaker is passed on to the other speakers of
# its account, so a restore is never as local as the one --ip it names.
SHARING_NOTE = ("AfterTouch shares a stored preset with the other speakers of the same account "
                "(v0.137.0 and later), so this write can reach them too.")
NOT_MOUNTED = ("the radio source is not mounted yet, so a write would be silently undone. Wait "
               "about 90 seconds after a restart.")

__all__ = ["Command", "Endpoint", "Template", "TemplateRow", "StreamCheck", "ValidationResult", "Backup",
           "BackupFile", "build_parser", "load_template", "load_partial_template", "radio_source_mounted",
           "preset_xml", "stream_verdict", "main"]


class Command(StrEnum):
    BACKUP = "backup"
    CHECK = "check"
    RESTORE = "restore"
    RELATIVIZE = "relativize"
    HARVEST = "harvest"
    VALIDATE = "validate"


class Endpoint(StrEnum):
    """The speaker endpoints a backup saves, one file each, in this order."""

    PRESETS = "presets"
    INFO = "info"
    RECENTS = "recents"
    SOURCES = "sources"


class Emit(Protocol):
    """main's envelope printer: 1 is a definite no, 2 is a question left unanswered."""

    def __call__(self, ok: bool, data: dict[str, object], code: int = 1) -> int: ...


@dataclass(frozen=True)
class Template:
    """A preset template as `harvest` writes it."""

    device_id: str
    name: str
    presets: tuple[PresetEntry, ...]

    def to_json(self) -> dict[str, object]:
        return {"deviceId": self.device_id, "name": self.name,
                "presets": [entry.to_json() for entry in self.presets]}


@dataclass(frozen=True)
class TemplateRow:
    """One row of a template read for `validate`, which must accept the holes `harvest` leaves.

    The button and the name are echoed back exactly as the file holds them, whatever their type:
    `validate` reports on a template, it does not correct one.
    """

    button_number: object
    name: object
    location: str
    keep: bool


@dataclass(frozen=True)
class StreamCheck:
    """Whether a preset built on one URL will actually play, and what came back instead if not."""

    url: str
    status: int | None
    content_type: str
    verdict: StreamKind
    resolved_to: str | None = None
    resolved_verdict: StreamKind | None = None
    answer: str | None = None  # the first line of an answer that was not HTTP

    @property
    def playable(self) -> bool:
        return self.verdict == StreamKind.AUDIO

    def to_json(self) -> dict[str, object]:
        out: dict[str, object] = {"url": self.url, "status": self.status,
                                  "content_type": self.content_type,
                                  "verdict": self.verdict.value, "playable": self.playable}
        if self.resolved_to is not None:
            out["resolved_to"] = self.resolved_to
        if self.resolved_verdict is not None:
            out["resolved_verdict"] = self.resolved_verdict.value
        if self.answer is not None:
            out["answer"] = self.answer
        if self.resolved_verdict == StreamKind.AUDIO:
            out["next"] = (f"this is a playlist, which plays nothing as a preset; put the stream it "
                           f"lists, {self.resolved_to}, into the template instead")
        if self.verdict == StreamKind.ICY:
            out["next"] = ("the server answers in SHOUTcast v1 (an ICY status line), not HTTP, so "
                           "this check cannot read what it sends; play it on one speaker before "
                           "relying on it, or look for the station's HTTP stream")
        if self.verdict == StreamKind.UNREADABLE:
            out["next"] = "the server answered, but not in HTTP; look for another stream URL"
        return out


@dataclass(frozen=True)
class ValidationResult:
    """One template row and what its stream turned out to be; `check` is None for a kept row."""

    row: TemplateRow
    check: StreamCheck | None

    @property
    def playable(self) -> bool:
        return self.check is None or self.check.playable

    def to_json(self) -> dict[str, object]:
        verdict: dict[str, object] = (
            {"verdict": StreamKind.KEPT.value, "playable": True, "note": KEPT_NOTE}
            if self.check is None else self.check.to_json())
        return {"buttonNumber": self.row.button_number, "name": self.row.name, **verdict}


@dataclass(frozen=True)
class BackupFile:
    """One endpoint saved to disk, or the reason it could not be read."""

    endpoint: Endpoint
    path: str = ""
    error: str = ""

    def to_json(self) -> str:
        return self.path if not self.error else f"FAILED: {self.error}"


@dataclass(frozen=True)
class Backup:
    files: tuple[BackupFile, ...]
    preset_count: int | None = None  # None when /presets could not be read

    @property
    def presets_path(self) -> str:
        """Where the presets went, or "" when that read failed - the one file a write depends on."""
        return next((f.path for f in self.files if f.endpoint == Endpoint.PRESETS and not f.error), "")

    def to_json(self) -> dict[str, str]:
        return {f.endpoint.value: f.to_json() for f in self.files}


def _read_json(path: str) -> object:
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _preset_list(data: object) -> list[object]:
    template = json_object(data)
    presets = json_list(template.get("presets")) if template is not None else None
    if presets is None:
        raise ValueError("template has no presets")
    return presets


def _entry(raw: object, seen: set[int]) -> PresetEntry:
    """One template entry, validated; `seen` collects the buttons so a repeat is refused."""
    row = json_object(raw)
    for field in REQUIRED_FIELDS:
        if row is None or field not in row:
            raise ValueError(f"preset is missing '{field}': {raw}")
    assert row is not None  # narrowed by the loop above, which raised for anything else
    button = row["buttonNumber"]
    # type() rather than isinstance: JSON true is a bool, and bool is an int that is 1.
    if type(button) is not int or not 1 <= button <= 6:
        raise ValueError(f"buttonNumber must be a whole number 1..6, got {button!r}")
    if button in seen:
        raise ValueError(f"buttonNumber {button} appears twice")
    seen.add(button)
    entry = PresetEntry(button_number=button, name=str(row["name"]), location=str(row["location"]),
                        content_item_type=str(row.get("contentItemType", ContentItemType.STATION_URL)),
                        source=str(row.get("source", RadioSource.LOCAL_INTERNET_RADIO)),
                        keep=bool(row.get("keep")))
    if entry.keep:
        return entry  # not radio: carried as stored, never written, so there is no stream to demand
    # A radio row is written into the speaker, so its source and type are values from their own
    # sets, never text: anything else would be written into the preset body as it stands.
    if entry.source not in RadioSource.__members__.values():
        raise ValueError(f"button {button}: source must be one of "
                         f"{', '.join(RadioSource)}, got {entry.source!r}")
    if entry.content_item_type not in ContentItemType.__members__.values():
        raise ValueError(f"button {button}: contentItemType must be one of "
                         f"{', '.join(ContentItemType)}, got {entry.content_item_type!r}")
    if PLAYBACK_PATH in entry.location or relative_orion_location(entry.location):
        raise ValueError("location must be the PLAIN stream URL; the wrapping is added on write")
    if not entry.location.startswith(("http://", "https://")):
        raise ValueError(
            f"button {button} ({row.get('name')!r}) has no stream URL yet. `harvest` leaves a "
            f"hole for every station whose stream it could not recover; find the station's "
            f"current stream, put it here, and confirm it with `validate` before writing")
    return entry


def load_template(path: str) -> list[PresetEntry]:
    """Read and validate a preset template.

    Validated rather than trusted because a template whose location already carries the playback
    adapter would be double-wrapped, and one missing a button number silently writes nothing.
    """
    presets = _preset_list(_read_json(path))
    if not presets:
        raise ValueError("template has no presets")
    seen: set[int] = set()
    return [_entry(raw, seen) for raw in presets]


def load_partial_template(path: str) -> list[TemplateRow]:
    """Read a template WITHOUT demanding every hole be filled.

    `validate` has to be able to read the very file `harvest` just wrote, holes and all - that is
    the file whose holes it exists to report. Only the paths that WRITE to a speaker use the strict
    reader.
    """
    rows: list[TemplateRow] = []
    for raw in _preset_list(_read_json(path)):
        row = json_object(raw)
        if row is None:
            raise ValueError(f"preset is not an object: {raw}")
        rows.append(TemplateRow(button_number=row.get("buttonNumber"), name=row.get("name"),
                                location=str(row.get("location", "")), keep=bool(row.get("keep"))))
    return rows


def _link() -> SpeakerLink:
    """The real calls, looked up by module name when a command runs."""
    return SpeakerLink(get=http_get, get_any_status=http_get_any_status, post=_post_to_speaker,
                       telnet=telnet_run, port_open=port_open, date_header=http_date_header)


def _post_to_speaker(ip: str, path: str, body: str) -> None:
    """The one POST presets makes is storePreset, and `_post_preset` is where it goes."""
    if path != "storePreset":
        raise AssertionError(f"presets only writes storePreset, yet asked to POST {path} to {ip}")
    _post_preset(ip, body)


def radio_source_mounted(ip: str, *, link: SpeakerLink | None = None) -> bool:
    """Has the speaker mounted LOCAL_INTERNET_RADIO, the source every preset write lands in?

    Writing presets before it has is silently undone by the same boot-time wipe they are meant to
    survive, so a restore run must do nothing at all in that window.
    """
    link = _link() if link is None else link
    try:
        sources = parse_sources(link.get(f"http://{ip}:{API_PORT}/sources"))
    except SpeakerError:
        return False
    return sources.is_ready(RadioSource.LOCAL_INTERNET_RADIO)


def preset_xml(entry: PresetEntry, *, service: str = "") -> str:
    """The body for one preset slot, with the location wrapped the way AfterTouch's player does.

    Relative unless `service` is given; see orion_location for when the absolute form is wanted.
    """
    location = orion_location(entry.location, entry.name, service=service)
    # Attribute values with quote=True, so a quote cannot end the attribute; element text without.
    return (f'<ContentItem source="{html.escape(entry.source)}" '
            f'type="{html.escape(entry.content_item_type)}" '
            f'location="{html.escape(location)}" sourceAccount="" isPresetable="true">'
            f"<itemName>{html.escape(entry.name, quote=False)}</itemName></ContentItem>")


def _post_preset(ip: str, body: str) -> None:
    """POST one `<preset id="N">...</preset>` body to the speaker's storePreset.

    Every failure, a reply that is not HTTP included, is a SpeakerError like a failed read.
    """
    speaker_post(ip, "storePreset", body)


def _store(ip: str, entry: PresetEntry, *, service: str = "", link: SpeakerLink) -> None:
    link.post(ip, "storePreset",
              f'<preset id="{entry.button_number}">{preset_xml(entry, service=service)}</preset>')


def _backup(ip: str, outdir: str, link: SpeakerLink) -> Backup:
    """Save what the speaker reports now, one file per endpoint; a failed read is recorded, not raised."""
    out = pathlib.Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    files: list[BackupFile] = []
    preset_count: int | None = None
    for endpoint in Endpoint:
        try:
            body = link.get(f"http://{ip}:{API_PORT}/{endpoint}")
        except SpeakerError as exc:
            files.append(BackupFile(endpoint, error=str(exc)))
            continue
        path = out / f"{ip}-{stamp}-{endpoint}.xml"
        path.write_text(body, encoding="utf-8")
        files.append(BackupFile(endpoint, path=str(path)))
        if endpoint == Endpoint.PRESETS:
            preset_count = len(parse_presets(body).locations)
    return Backup(tuple(files), preset_count)


# An empty list has two causes that need opposite actions, and the backup cannot tell them apart:
# a speaker still starting answers with none for a while, and a factory-reset or never-set-up
# speaker has none at all. For the second, the empty backup IS the right backup, and pointing its
# owner at an older one that never existed leaves the backup phase failing for ever.
NO_PRESETS_NEXT = ("the files listed under saved were written, but the speaker returned no "
                   "presets. If it was just restarted it may still be starting: wait 90 seconds "
                   "and run backup again. If it has no presets yet (soundtouch_find.py says "
                   "needs-presets, or it was factory reset), this empty backup is correct: go on, "
                   "and give it its presets from a template, not from this backup")
HARVEST_NO_PRESETS_NEXT = ("this backup holds no presets, so there is nothing to harvest. If the "
                           "speaker was still starting when it was taken, wait 90 seconds and "
                           "take a new backup. If the speaker has no presets yet "
                           "(soundtouch_find.py says needs-presets, or it was factory reset), "
                           "build the template from the stations the owner wants instead")


Fetch = Callable[[str], tuple[int | None, str, str]]


class NotHttpAnswer(Exception):
    """The stream answered, but not in HTTP; `icy` when it is a SHOUTcast v1 `ICY` status line."""

    def __init__(self, line: str) -> None:
        super().__init__(line)
        self.line = line.strip()
        self.icy = self.line.upper().startswith("ICY ")


def _fetch_head(url: str, timeout: float = 8.0) -> tuple[int | None, str, str]:
    """Ask a candidate stream URL what it is, reading only the first couple of kilobytes, within
    `timeout` in all, following a redirect only to http or https.

    Every failure is a return value rather than an exception: this runs over a list of URLs and one
    dead station must not stop the rest being reported. The one exception is NotHttpAnswer, a
    server that answered in something other than HTTP, which stream_verdict turns into its own
    verdict rather than calling a station that is there "dead".
    """
    if not url.startswith(("http://", "https://")):
        return None, "", ""
    req = urllib.request.Request(url, headers={"User-Agent": "SoundTouch", "Icy-MetaData": "1"})
    try:
        with open_http(req, timeout) as resp:
            head, _ = read_capped(resp, limit=2048, deadline=time.monotonic() + timeout)
            return resp.status, resp.headers.get("Content-Type", ""), head.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, "", ""
    except http.client.RemoteDisconnected:
        # A subclass of BadStatusLine, but the server sent nothing at all: no answer, which is what
        # a dead station gives, not an answer in something other than HTTP.
        return None, "", ""
    except http.client.BadStatusLine as exc:
        raise NotHttpAnswer(str(exc)) from exc  # BadStatusLine carries the line as its message
    except http.client.HTTPException as exc:
        raise NotHttpAnswer(repr(exc)) from exc
    except (OSError, ValueError):
        return None, "", ""


def stream_verdict(url: str, *, fetch: Fetch = _fetch_head, depth: int = 1) -> StreamCheck:
    """Whether a preset built on this URL will actually play, and if not, what came back instead.

    A playlist is never playable: a preset built on the .m3u or .pls itself is accepted and plays
    nothing, and restore writes the template's location exactly as it stands. Its first entry is
    followed exactly ONE level and checked, because a station's published "stream link" is very
    often a playlist listing the real endpoint, and that endpoint is what belongs in the template:
    the row names it as `resolved_to` with its own verdict. Following further would start walking
    the open web on the owner's behalf.

    A hole that `harvest` left is reported as `missing`, never as `dead`. They call for opposite
    actions - `dead` means this station moved or ended and needs a replacement stream, `missing`
    means nobody has looked for one yet - and a fetch of an empty string cannot tell them apart.
    """
    if not url.strip():
        return StreamCheck(url=url, status=None, content_type="", verdict=StreamKind.MISSING)
    try:
        status, ctype, head = fetch(url)
    except NotHttpAnswer as exc:
        return StreamCheck(url=url, status=None, content_type="",
                           verdict=StreamKind.ICY if exc.icy else StreamKind.UNREADABLE,
                           answer=exc.line[:200])
    kind = classify_stream(status, ctype, head)
    if kind == StreamKind.PLAYLIST and depth > 0:
        targets = playlist_targets(head)
        if targets:
            inner = stream_verdict(targets[0], fetch=fetch, depth=depth - 1)
            return StreamCheck(url=url, status=status, content_type=ctype, verdict=kind,
                               resolved_to=targets[0], resolved_verdict=inner.verdict)
    return StreamCheck(url=url, status=status, content_type=ctype, verdict=kind)


_SPEAKER_HELP = {
    Command.BACKUP: "save the speaker's presets, info, recents and sources, one XML file each",
    Command.CHECK: "say which template buttons the speaker does not hold yet; writes nothing",
    Command.RESTORE: "write the template buttons the speaker does not hold yet, after a backup "
                     "(with --confirm)",
    Command.RELATIVIZE: "store every host-bound radio preset again in the relative form, after a "
                        "backup (with --confirm)",
}


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, separate from main so the documented usage lines can be parsed in a test."""
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in (Command.BACKUP, Command.CHECK, Command.RESTORE, Command.RELATIVIZE):
        p = sub.add_parser(name, help=_SPEAKER_HELP[name])
        p.add_argument("--ip", required=True, help="the speaker's IPv4 address (else exit 2)")
        if name in (Command.BACKUP, Command.RELATIVIZE, Command.RESTORE):
            p.add_argument("--outdir", default=".", help="where the backup is saved"
                           if name == Command.BACKUP else "where the backup taken before the "
                                                          "first write is saved")
        if name in (Command.CHECK, Command.RESTORE):
            p.add_argument("--template", required=True)
        if name == Command.RESTORE:
            p.add_argument("--service", default="",
                           help="the service base URL, http(s)://host[:port]; checked on every "
                                "restore (else exit 2) but written only with --absolute, which "
                                "also refuses a loopback (127.0.0.1, localhost), unspecified or "
                                "multicast host")
            p.add_argument("--absolute", action="store_true",
                           help="write the service host into each location (needs --service), "
                                "for firmware that cannot resolve the relative form")
        if name in (Command.RESTORE, Command.RELATIVIZE):
            p.add_argument("--confirm", action="store_true",
                           help="required: without it nothing is written")
    h = sub.add_parser(Command.HARVEST, help="turn a saved presets XML into a template, holes and all")
    h.add_argument("--backup", required=True, help="a presets XML from `backup`, or a synced Presets.xml "
                                                  "from the service data dir")
    h.add_argument("--out", help="write the template here instead of stdout")
    h.add_argument("--name", default="", help="speaker name to record in the template")
    h.add_argument("--device-id", default="", help="device id to record in the template")
    v = sub.add_parser(Command.VALIDATE, help="fetch every stream in a template and say if it plays")
    v.add_argument("--template", required=True)
    return parser


def _harvest(args: argparse.Namespace, emit: Emit) -> int:
    """Turn a saved presets XML into a template. Without --out the template travels INSIDE the
    envelope, so stdout stays one JSON document."""
    try:
        raw = pathlib.Path(args.backup).read_text(encoding="utf-8")
    except OSError as exc:
        return emit(False, {"error": f"{args.backup}: {exc.strerror or exc}"}, code=2)
    entries = harvest_presets(parse_presets(raw))
    holes = [e for e in entries if not e.location]
    template = Template(args.device_id, args.name, tuple(entries)).to_json()
    report: dict[str, object] = {"presets": len(entries), "unresolved": len(holes),
                                 "needs_research": [e.name for e in holes],
                                 "kept": [e.name for e in entries if e.keep]}
    if not entries:
        report["next"] = HARVEST_NO_PRESETS_NEXT
    if not args.out:
        return emit(bool(entries) and not holes, report | {"template": template})
    try:
        pathlib.Path(args.out).write_text(json.dumps(template, indent=2, ensure_ascii=False) + "\n",
                                          encoding="utf-8")
    except OSError as exc:
        return emit(False, {"error": f"{args.out}: {exc.strerror or exc}"}, code=2)
    return emit(bool(entries) and not holes, report | {"out": args.out})


def _validate(args: argparse.Namespace, emit: Emit) -> int:
    try:
        rows = load_partial_template(args.template)
    except (OSError, ValueError) as exc:
        return emit(False, {"error": str(exc)}, code=2)
    checked = [ValidationResult(row, None if row.keep else stream_verdict(row.location,
                                                                          fetch=_fetch_head))
               for row in rows]
    bad = [c for c in checked if not c.playable]
    return emit(not bad, {"checked": len(checked), "unplayable": len(bad),
                          "results": [c.to_json() for c in checked]})


def _check_or_restore(args: argparse.Namespace, cmd: Command, emit: Emit,
                      link: SpeakerLink) -> int:
    if cmd == Command.RESTORE and args.absolute and not args.service:
        return emit(False, {"error": "--absolute writes the service host into each preset, so it "
                                     "needs --service"}, code=2)
    if cmd == Command.RESTORE and args.service:
        try:
            # --absolute writes the service host into each preset; the relative form writes none.
            args.service = parse_service(args.service, written_to_speakers=args.absolute)
        except ValueError as exc:
            return emit(False, {"error": f"--service: {exc}"}, code=2)
    try:
        wanted = load_template(args.template)
    except (OSError, ValueError) as exc:
        return emit(False, {"error": str(exc)}, code=2)
    try:
        current = link.get(f"http://{args.ip}:{API_PORT}/presets")
    except SpeakerError as exc:
        return emit(False, {"error": str(exc)}, code=2)
    todo = slots_to_write(parse_presets(current), wanted)

    if cmd == Command.CHECK:
        return emit(not todo, {"wanted": len(wanted), "missing": len(todo),
                               "missing_streams": [p.location for p in todo],
                               "buttons": [p.button_number for p in todo],
                               **_host_bound_report(current)})
    if not todo:
        return emit(True, {"wrote": 0, "note": "already correct", **_host_bound_report(current)})
    if not radio_source_mounted(args.ip, link=link):
        return emit(False, {"error": NOT_MOUNTED})
    if not args.confirm:
        return emit(False, {"would_write": len(todo),
                            "missing_streams": [p.location for p in todo],
                            "buttons": [p.button_number for p in todo],
                            "note": "re-run with --confirm to write these",
                            "sharing": SHARING_NOTE, **_host_bound_report(current)})
    return _restore(args, todo, wanted, emit, link)


def _restore(args: argparse.Namespace, todo: Sequence[PresetEntry], wanted: Sequence[PresetEntry],
             emit: Emit, link: SpeakerLink) -> int:
    """Write the buttons, after the same backup relativize takes: a restore that stops part way
    has overwritten buttons whose old content would otherwise exist only if `backup` was run."""
    saved = _backup(args.ip, args.outdir, link)
    if not saved.presets_path:
        return emit(False, {"error": "could not back the presets up first, so nothing was written",
                            "saved": saved.to_json()}, code=2)
    wrote: list[str] = []
    for entry in sorted(todo, key=lambda p: p.button_number):
        try:
            _store(args.ip, entry, service=args.service if args.absolute else "", link=link)
            wrote.append(entry.name)
        except SpeakerError as exc:
            return emit(False, {"wrote": wrote, "error": f"{entry.name}: {exc}",
                                "backup": saved.presets_path}, code=2)
        time.sleep(0.5)
    try:
        current = link.get(f"http://{args.ip}:{API_PORT}/presets")
    except SpeakerError as exc:
        return emit(False, {"wrote": wrote, "error": f"written, but not read back: {exc}",
                            "backup": saved.presets_path}, code=2)
    after = slots_to_write(parse_presets(current), wanted)
    return emit(not after, {"wrote": wrote, "still_missing": [p.location for p in after],
                            "backup": saved.presets_path, "sharing": SHARING_NOTE,
                            **_host_bound_report(current)})


def main(argv: list[str] | None = None) -> int:
    return run(argv)


def run(argv: list[str] | None = None, *, link: SpeakerLink | None = None) -> int:
    """main with every call to the speaker behind one SpeakerLink."""
    link = _link() if link is None else link
    args = build_parser().parse_args(argv)
    cmd = Command(args.cmd)

    def emit(ok: bool, data: dict[str, object], code: int = 1) -> int:
        """One JSON envelope on every path. 1 is a definite no, 2 is a question left unanswered."""
        return emit_envelope(cmd.value, ok, data, code=code)

    if cmd == Command.HARVEST:
        return _harvest(args, emit)
    if cmd == Command.VALIDATE:
        return _validate(args, emit)
    try:
        args.ip = parse_speaker_ip(args.ip)
    except ValueError as exc:
        return emit(False, {"error": str(exc)}, code=2)
    if cmd == Command.BACKUP:
        saved = _backup(args.ip, args.outdir, link)
        if not saved.presets_path:
            return emit(False, {"saved": saved.to_json(), "presets": None}, code=2)
        if not saved.preset_count:
            return emit(False, {"saved": saved.to_json(), "presets": 0, "next": NO_PRESETS_NEXT})
        return emit(True, {"saved": saved.to_json(), "presets": saved.preset_count})
    if cmd == Command.RELATIVIZE:
        return _relativize(args.ip, args.outdir, confirm=args.confirm, emit=emit, link=link)
    return _check_or_restore(args, cmd, emit, link)


def _host_bound_report(current: str) -> dict[str, object]:
    """Which radio buttons carry a host in their location, as a warning that does not fail.

    That is an absolute Orion location, whatever host it names (the service's, or a dead Bose one),
    or the legacy /custom/v1/playback form. The station on such a button can be right, so the check
    passes; it is the location that stops playing once that host moves or is gone, and `relativize`
    is what fixes it. Returns the envelope keys.
    """
    buttons = [step.button for step in relativize_plan(current)]
    if not buttons:
        return {"host_bound": []}
    return {"host_bound": buttons,
            "warning": f"buttons {buttons} name a host in their location and stop playing when "
                       f"that host moves or is gone; `relativize` stores them again in the "
                       f"relative form"}


def _relativize(ip: str, outdir: str, *, confirm: bool, emit: Emit, link: SpeakerLink) -> int:
    """Store every host-bound preset on this speaker again in the relative form.

    The same station, name, art and button; only the location loses its host, so the preset follows
    the service instead of naming the address it had when it was saved. AfterTouch's Health page
    offers the same fix. Backed up first, and refused in the boot window like any other write.
    """
    try:
        plan = relativize_plan(link.get(f"http://{ip}:{API_PORT}/presets"))
    except SpeakerError as exc:
        return emit(False, {"error": str(exc)}, code=2)
    buttons = [step.button for step in plan]
    if not plan:
        return emit(True, {"rewrote": [], "note": "no radio preset names a host"})
    if not confirm:
        return emit(False, {"would_rewrite": buttons, "note": "re-run with --confirm to write these",
                            "sharing": SHARING_NOTE})
    if not radio_source_mounted(ip, link=link):
        return emit(False, {"error": NOT_MOUNTED})
    saved = _backup(ip, outdir, link)
    if not saved.presets_path:
        return emit(False, {"error": "could not back the presets up first, so nothing was written",
                            "saved": saved.to_json()}, code=2)
    rewrote: list[int] = []
    for step in plan:
        try:
            link.post(ip, "storePreset", step.body)
        except SpeakerError as exc:
            return emit(False, {"rewrote": rewrote, "error": f"button {step.button}: {exc}",
                                "backup": saved.presets_path}, code=2)
        rewrote.append(step.button)
        time.sleep(0.5)
    try:
        after = link.get(f"http://{ip}:{API_PORT}/presets")
    except SpeakerError as exc:
        return emit(False, {"rewrote": rewrote, "error": f"written, but not read back: {exc}",
                            "backup": saved.presets_path}, code=2)
    check = relativize_read_back(plan, after)
    return emit(check.ok, {"rewrote": rewrote} | check.to_json()
                | {"backup": saved.presets_path, "sharing": SHARING_NOTE})


@dataclass(frozen=True)
class RelativizeReadBack:
    """What the speaker holds on each rewritten button after the writes.

    Each button must still be there and still play the same stream it played before; a button that
    is merely no longer absolute could be empty, or hold another station.
    """

    still_absolute: tuple[int, ...]
    lost: tuple[int, ...]
    changed: tuple[dict[str, object], ...]

    @property
    def ok(self) -> bool:
        return not (self.still_absolute or self.lost or self.changed)

    def to_json(self) -> dict[str, object]:
        return {"still_absolute": list(self.still_absolute), "lost": list(self.lost),
                "changed": list(self.changed)}


def relativize_read_back(plan: Sequence[RelativizeStep], after: str) -> RelativizeReadBack:
    """Compare each planned button's stream before the write with what /presets reports now."""
    slots = parse_presets(after).slots()
    absolute = {step.button for step in relativize_plan(after)}
    lost: list[int] = []
    changed: list[dict[str, object]] = []
    for step in plan:
        location = slots.get(step.button, "")
        before, now = stream_url_from_location(step.old), stream_url_from_location(location)
        if not location:
            lost.append(step.button)
        elif now != before:
            changed.append({"button": step.button, "before": before, "after": now})
    return RelativizeReadBack(tuple(sorted(absolute & {s.button for s in plan})), tuple(lost),
                              tuple(changed))


if __name__ == "__main__":
    sys.exit(main())
