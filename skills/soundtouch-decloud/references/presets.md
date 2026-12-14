# Presets: backing them up, writing them, keeping them

## Back up first, always

Do this BEFORE migrating. A migration can empty the account's stored presets (it has emptied a
whole speaker's list, recovered only from the backup), and if that happens the only copy left is
this backup. AfterTouch v0.129.0 and later warns before a Sync overwrite that shrinks a preset
set. Back up anyway: that guard covers Sync, not every route, and the backup is one command.

```bash
uv run scripts/soundtouch_presets.py backup --ip <speaker-ip> --outdir ./backup
```

Or by hand, straight from the speaker:

```bash
curl -s http://<speaker-ip>:8090/presets > presets-backup.xml
curl -s http://<speaker-ip>:8090/info    > info-backup.xml
```

`backup` reports the number it saved as `presets`; check it is the number the owner expects. A
backup holding no presets exits 1 (`ok: false`), and so does a `harvest` of such a file, because an
empty list has two causes that need opposite actions. Its files are still written (`saved` lists
them), and its `next` names both: a speaker still starting answers with an empty list for a while,
so wait 90 seconds and back it up again; a speaker that has no presets yet (find says
`needs-presets`, or it was factory reset) answers the same for good, and then this empty backup is
the right one. Go on with the migration and give it its presets from a template built from the
stations the owner wants, never from that empty backup. Never retype values out of a terminal:
the locations carry query strings that a wrapped terminal line silently truncates.

## Where a station's stream URL comes from

The `location` in a template is the PLAIN stream URL of the station. Producing a correct one per
button is its own job, and it is where a preset that is accepted at write time and never plays
usually comes from. Never write a stream into a preset without fetching it first.

### 1. Harvest what the owner already had

```bash
uv run scripts/soundtouch_presets.py harvest --backup <presets.xml> --out <speaker>.json
```

Two sources for that XML, and only the first is yours to rely on:

- whatever `backup` saved before the migration. This is the one that matters: nothing else
  captures the pre-migration presets on the path this skill uses. The service does NOT write a
  preset backup when a speaker migrates. The only copies it takes then are
  `SoundTouchSdkPrivateCfg.xml` and `/etc/hosts`, over SSH, as `.bak` files under
  `accounts/<account>/devices/<id>/`, and with `method=telnet` - what `migration.md` tells you
  to use - not even those.
- `<data-dir>/accounts/<account>/devices/<id>/Presets.xml`, the service's own stored list for
  that speaker. It is written every time a preset is saved, by the speaker, the player, the CLI or
  a Sync, and when a preset is shared from another speaker of the account. So it holds the
  speaker's presets as the SERVICE last saw them, which after a migration is the new list, not
  the pre-shutdown one. `<data-dir>` is the host path mounted as the service's data volume, so it
  is whatever the compose file says (`service-setup.md`).

A station that got replaced is not lost on the service either: AfterTouch keeps every preset it
has stored, and everything that has played, in its preset catalog (`catalog.json` in the data
directory, 100 entries by default), and the player's preset editor offers them to pick again.

A preset stored while the Bose cloud was alive points at the Orion station adapter and carries the
real stream inside its `data` parameter, base64url JSON with a `streamUrl` key. So the owner's own
old presets usually already CONTAIN the direct stream and there is nothing to search for. A preset
that came from a CATALOGUE source instead, TuneIn and its kind, holds a station id and no stream at
all. `harvest` leaves those as an empty `location` and names them in `needs_research`, keeping the
button and the station name for whatever replaces them.

A preset that is not radio at all - a Spotify album, a track from a media server - is carried over
exactly as stored and marked `"keep": true`, and `harvest` names it under `kept`. The skill does
not manage those: `validate` reports them as `kept` without fetching anything, and `check` and
`restore` never touch their buttons.

A template with an empty `location` cannot be written to a speaker: `check` and `restore` refuse
the file and name the button. That is deliberate. A half-researched template is not a set of
presets.

### 2. Ask the owner what they actually want on the buttons

Harvest yields the OLD list. Whether that is still the wanted list is the owner's decision, not
yours, and asking is cheaper than researching six stations they have stopped listening to. Ask it
as a choice:

- the same stations, each with a stream that works again
- some of the old ones, and something different on the rest
- a fresh set, ignoring what the buttons used to hold

Only then go looking, and only for the stations that survive that answer.

### 3. Research the ones that need it

For a station with no recoverable stream, or one whose harvested stream is dead, find the station's
CURRENT direct stream endpoint: search for the station's own streaming page, its published stream
or "listen live" link, or a public radio directory entry. What you want is the endpoint that
returns audio, not the player page that wraps it.

Two things that are not a stream and are easy to mistake for one:

- a **landing page**. `text/html` is a page with a player on it, never a stream.
- a **playlist**. A published "stream link" is very often an `.m3u` or `.pls` that merely LISTS the
  endpoint. It is served as `audio/x-mpegurl`, so a check for `audio/` passes it, and the preset
  built on it plays nothing.

HLS (`.m3u8`, recognisable by `#EXT-X-` lines) is a segment list. Prefer a plain MP3 or AAC endpoint.

### 4. Prove every stream before it reaches a button

```bash
uv run scripts/soundtouch_presets.py validate --template <speaker>.json
```

It fetches each `location` and reports per button: `audio` (playable), `playlist`, `hls`,
`not-audio`, `dead` (an error status, or no answer at all, a server that closes the connection
without sending anything included), `missing` for a hole `harvest` left and nobody has researched yet, or `kept`
for a non-radio preset it does not fetch, plus two for a server that answers but not in HTTP:
`icy` (a SHOUTcast v1 `ICY 200 OK`; this check cannot read the stream, so play it on one speaker
before relying on it) and `unreadable` (anything else). A `playlist` is never playable, because a preset built on
the `.m3u` or `.pls` itself plays nothing; its first entry is followed exactly one level and named
as `resolved_to`, with its own verdict as `resolved_verdict`. When that reads `audio`, put the
`resolved_to` URL into the template in place of the playlist and validate again. `missing` and `dead` are kept apart on purpose: `dead` means the station
moved or ended and needs a replacement stream, `missing` means nobody has looked for one. Exit 0
when every button is playable, 1 when any is not, 2 when the template cannot be read.

Run it from the machine the SERVICE runs on. That is the host that will fetch the stream on the
speaker's behalf, and it is the only vantage point whose answer counts: a stream that resolves from
a laptop on a different network has proved nothing about the one that matters.

This step is not ceremony. Harvesting one household's six pre-shutdown presets and fetching each
one, a station saved years earlier answered 404 while the other five still played. There is no way
to tell those apart without fetching them, and the preset built on the dead one would have been
accepted by the speaker and stayed silent.

## Why a preset that looks right never plays

A `LOCAL_INTERNET_RADIO` preset's `location` does NOT mean "play this URL". The speaker FOLLOWS the
location and expects a station document describing the stream. Give it the stream URL itself and it
receives audio where it expected a document, holds the source about twenty seconds, and discards it
without ever buffering.

The service provides the document at its Orion station adapter. The form to write is the RELATIVE
one, the same form AfterTouch's own player and `soundtouch-cli preset store` write since v0.138.0:

```
/station?data=<blob>
```

`<blob>` is standard base64 (with padding, then query-escaped) of the JSON
`{"name":...,"imageUrl":...,"streamUrl":...}`. The script builds it byte for byte the way upstream
does (`BuildOrionLocation` in `pkg/service/bmx/bmx.go`), so the player's catalog, its
stored-versus-reported comparison and its sharing between speakers all see one format.

The location names no host. The speaker puts the `LOCAL_INTERNET_RADIO` base URL from its BMX
registry in front of it, the way it already does for TuneIn and Radio Browser, so a preset stored
this way keeps playing when the service moves to another address. That makes the registry
load-bearing: it must name an address the speakers can reach. `soundtouch_service.py health --service <service>` and
`soundtouch_find.py` both check it, see "The registry names another host" in troubleshooting.md.

Right:

```xml
<ContentItem source="LOCAL_INTERNET_RADIO" type="stationurl"
             location="/station?data=eyJuYW1lIjoi..."
             sourceAccount="" isPresetable="true"><itemName>Example Radio</itemName></ContentItem>
```

Two other forms play too, and every script here reads them:

- The ABSOLUTE Orion form, `http://<service-host>:8000/core02/svc-bmx-adapter-orion/prod/orion/station?data=<blob>`:
  the same station with the host written in. AfterTouch before v0.138.0 writes it, and so does
  `restore --absolute --service <url>`, for a speaker whose firmware cannot resolve the relative
  form: that form is verified upstream on firmware 27.0.6 only, so try one button on older
  firmware first. It keeps working only while the service stays at that address, so convert it
  with `relativize` (below) or the quick fix on AfterTouch's Health page.
- The legacy playback form, `http://<service-host>:8000/custom/v1/playback/<base64url>?name=<name>`,
  written by some of the service's own playback paths and by the player's older catalog entries:
  AfterTouch v0.138.1 lists some stations twice with no hint of the form, and the older entry
  writes this one. It names the host too, so `relativize` converts it as well. It rebuilds the
  relative form from the stream its base64 carries, takes the name from the slot's `itemName` (or
  from `?name=` when the slot has none) and the picture from its `containerArt`. A location whose
  base64 does not decode is left alone, since rewriting it would store a station with no stream.

`check` reads all three, and a bare stream URL, by the stream they stand for rather than by the
string, so a button stored in either Orion form counts as correct. `check` and `restore` also list
every radio button whose location names a host under `host_bound`, with a `warning`: an absolute
Orion location, whatever host it names (a dead Bose one included), or a legacy playback location
whose base64 decodes.
That does not change the exit code, because the station on those buttons can be right; the host
is what stops it playing once that address moves or is gone.

Wrong, and accepted at write time:

```xml
location="https://radio.example.com/stream"
```

This is what `/now_playing` tells you:

| What you see                                 | What it means                             |
|----------------------------------------------|-------------------------------------------|
| source set, no play status, gone after ~20 s | the location is a raw stream URL          |
| buffering, then gone after ~20 s             | the format is right, the audio never came |
| buffering, then playing                      | correct                                   |

Reaching the buffering state is the proof that the preset format and the service are both right.

## Why presets vanish on every reboot

The speaker asks its account for presets shortly after boot, but does not mount the radio source
until roughly seventy seconds later. Presets naming a source that does not exist yet are discarded,
and the speaker's own list comes back empty.

Measured on one speaker on 2026-08-08, on a service build OLDER than 0.129.0. Read it as the shape
to expect rather than as exact numbers for every model, and read the version qualifier as part of
the measurement: it is one speaker on one build, and "Measure it before you automate" below is
there because that is not enough to plan on.

```
+67s  radio source not READY yet    presets on the speaker: 6
+73s  account sync completed        presets on the speaker: 0
      after the source mounted, a scheduled restore rewrote them: 6, stable over 3 minutes
```

The last line is a restore run putting the presets back, NOT the speaker recovering on its own. The
distinction decides whether you need any automation at all, and this trace cannot settle it, because
it was captured with a restore loop already running.

**The service's own copy is NOT overwritten.** That is worth being precise about, because the
opposite is the intuitive reading and it changes what you do about it. A byte-exact capture upstream
shows the service serving the correct preset data at the moment of the reboot resync, with the
stored copy for that device untouched afterwards; the wipe happens after that, inside the speaker's
own firmware, with no further network exchange. So this is recoverable by writing the presets back,
and it does not corrupt the canonical copy.

It is **not fully root-caused** upstream, and what it correlates with is the speaker being one of
several devices under the SAME account. A setup with a distinct account id per speaker has not
reproduced it. If one speaker in a multi-speaker home keeps losing presets, try that before
anything else below.

The skill's own safety net is a snapshot kept off the speaker AND off the service, written back by
hand after the source has mounted when nothing better applies; `restore` refuses on its own while
the radio source is not READY yet. One JSON file per speaker, named by device id; pass `--name`
and `--device-id` to `harvest` so the template records them:

```json
{
  "deviceId": "00005E005300",
  "name": "Example Speaker",
  "presets": [
    {
      "buttonNumber": 1,
      "name": "Example Radio",
      "location": "https://radio.example.com/stream",
      "contentItemType": "stationurl",
      "source": "LOCAL_INTERNET_RADIO"
    }
  ]
}
```

The `location` here is the PLAIN stream URL. The script builds the relative Orion wrapping when it
writes, so neither these files nor the presets name the service's address (unless `restore
--absolute` is used). `buttonNumber` is a whole number 1 to 6; on a radio entry `source` is one of
`LOCAL_INTERNET_RADIO`, `TUNEIN`, `RADIO_BROWSER` and `contentItemType` is `stationurl`, and
`check` and `restore` refuse the template otherwise (exit 2). An entry with
`"keep": true` is a non-radio preset `harvest` carried over; it is left alone.

```bash
# reports, never writes
uv run scripts/soundtouch_presets.py check --ip <speaker-ip> --template <speaker>.json

# writes the buttons that are wrong - run it by hand, once, when check says so
uv run scripts/soundtouch_presets.py restore --ip <speaker-ip> --template <speaker>.json --outdir ./backup --confirm
```

Before its first write `restore` saves the speaker's presets to `--outdir` (the current directory
without it), the same backup `relativize` takes, and names that file as `backup` in the envelope;
when the backup cannot be taken it writes nothing (exit 2). A restore that stops part way has
then still not lost the buttons it overwrote.

### Converting host-bound presets to the relative form

Presets saved before AfterTouch v0.138.0, or written with `restore --absolute`, name the
service's address, and so does any button holding the legacy `/custom/v1/playback` form.
`relativize` stores each such button again in the relative form - same station, name, picture and
button - after backing the speaker's presets up, and refuses while the radio source is not READY.
It then reads the presets back and exits 0 only when every rewritten button is relative, still
there and still plays the stream it played before; otherwise `still_absolute`, `lost` (the button
came back empty) and `changed` (another stream, `before` and `after`) name the buttons, and
`backup` in the envelope names the presets file saved first. Without `--confirm` it only lists the
buttons it would change:

```bash
uv run scripts/soundtouch_presets.py relativize --ip <speaker-ip> --outdir ./backup
uv run scripts/soundtouch_presets.py relativize --ip <speaker-ip> --outdir ./backup --confirm
```

A `lost` or `changed` button comes back from that backup in two steps: `harvest` turns the saved
presets file into a template, and `restore` writes every button of it that the speaker does not
hold (in the relative form, like any restore). A `still_absolute` button still plays its station;
run `relativize` again for it.

```bash
uv run scripts/soundtouch_presets.py harvest --backup <backup-presets.xml> --out restore-me.json
uv run scripts/soundtouch_presets.py restore --ip <speaker-ip> --template restore-me.json --outdir ./backup --confirm
```

Check the registry first (`soundtouch_service.py health --service <service>`): a relative preset resolves through it,
so on a service whose registry names another host the conversion turns working presets into
silent ones. If the registry was corrected since the speakers last started, reboot them before
converting: a speaker resolves against the registry it read at boot, not the one the service
serves now (see "The registry names another host" in troubleshooting.md). `relativize` rewrites
every host-bound button of the speaker in one run; there is no option for a single button. After
it, prove one rewritten button plays, volume down first, with a button `rewrote` lists in place of
the 3: `soundtouch_onboard.py --ip <speaker-ip> play --preset 3 --expect <station> --confirm`.
Account sharing may carry the change to the other speakers of the account, which is harmless: it
is the same station.

`check` reports which BUTTONS are wrong, not just which streams are absent. The right station on
the wrong button is still wrong, and comparing streams alone calls that correct.

**A restore is not local to the one speaker it names.** Since AfterTouch v0.137.0, speakers on one
account share their presets: a preset stored for one is passed on to the others (by default when
they already hold the same presets, or hold none). `restore` says so in its output. Before running
it on a home with several speakers, decide whether the template is right for all of them.

### Emptying one button

The Bose SoundTouch app stopped working with the cloud, so never ask the owner to change a preset
"in the app". AfterTouch's player (`http://<service-host>:8000/app`) does it: "Empty this slot"
on the button, then "Empty it". It is a preset write like any other, so take a `backup` of the
speakers first and get the owner's yes. The same call over the service API, with the speaker's
address and a button 1 to 6:

```bash
curl -X DELETE "http://<service-host>:8000/api/control/devices/<speaker-ip>/preset/3"
# 200 {"success":true,"data":{"message":"Cleared preset 3"}}
```

It is not local to that speaker either. The call goes to the speaker, which reports the change to
the service, the path preset sharing hangs off. Measured on six speakers of one account
(AfterTouch v0.142.0): within 30 seconds the button was empty on every one of them, in each
speaker's own `/presets` and in the service's stored copy of each. Whether a speaker holding
another station on that button is spared is not measured, so tell the owner, before they say yes,
that it can reach every speaker of the account. The station stays in the catalog, so it can be
put back. Afterwards take that button's entry out of each affected speaker's template: `check`
and `restore` judge only the buttons a template lists, so an entry left in makes `check` report
the button and `restore` write the station back.

The service's stored copy for a speaker is at
`curl -s "http://<service-host>:8000/api/control/devices/<speaker-ip>/stored-presets/"`. An answer
with `"available": true` and no `rows` means either an empty stored list or no stored copy at
all: the service answers the same when it holds no `Presets.xml` for the speaker, or a 0-byte
one, so this call cannot tell a missing copy from an empty one.

### Measure it before you automate

Restoring once by hand fixes today. Whether it has to happen again is a QUESTION about this
installation, not a property of SoundTouch, and it is cheap to answer: schedule the read-only
`check` for a week and read what it found. Do that before installing anything that writes.

One line per speaker. `check` reports and never writes, so this is safe to leave running whatever
the answer turns out to be:

```bash
0 * * * * cd /path/to/skill && uv run scripts/soundtouch_presets.py check --ip <speaker-ip> --template <file> >> /var/log/soundtouch-check.log 2>&1
```

After a week, read the log rather than your memory of it. Each run appends a JSON envelope, so the
count of bad readings is one command:

```bash
grep -c '"ok": false' /var/log/soundtouch-check.log
```

Zero means the wipe is not happening on this installation and there is nothing to automate. A
non-zero count tells you how OFTEN, which is the number that decides what to do next, and the
envelopes themselves say which speaker and which buttons.

Measured at one site with six speakers: a restore loop running every two minutes for weeks wrote
presets exactly ONCE, in its first hour, cleaning up a loss that predated it. In none of its other
runs did a speaker answer while short of its presets.

That is one site on one service build, and it is offered as a reason to measure yours, not as a
result to copy. Two things to try first if the wipe IS happening on yours: give the speaker its own
account id rather than one shared across the home, and open the admin Health tab at
`http://<service-host>:8000/admin`, whose QuickFix pushes the service's stored presets back onto a
speaker without a reboot.

That is why this skill installs no restore on a timer. An always-on restore loop is not free, and
all three costs are quiet:

- **It overrules the owner.** `restore` rewrites any button whose stream does not match the
  template, so a station retuned ON THE SPEAKER is reverted at the next run, within two minutes.
  The template file is the authority and nothing announces that.
- **It hides the event you wanted to know about.** A loss that self-heals in two minutes is a loss
  nobody ever hears about, so nobody can tell whether the loop is still earning its place, or
  whether the service update three months ago fixed the wipe outright.
- **It does not stay on one speaker.** Since AfterTouch v0.137.0 each write reaches the other
  speakers of the account, so a loop repairing one box overrules the owner on all of them.

### What to use instead of a repair loop

The service keeps each speaker's presets itself and has the tools to reconcile them. In the order
to reach for them:

1. **The service's stored copy and the speaker's own fetch.** AfterTouch stores each speaker's
   presets, and a speaker fetches them from it when it is switched on or rebooted. That fetch is
   also where the wipe above lands, so do not assume it heals: reboot once and `check`. When it
   does not come back by itself, the next items push the stored list on demand.
2. **The "AfterTouch and the speaker disagree" warning** in the player, above the preset tiles.
   Where a button holds different things on the two sides it lists both: "Keep ours" puts what
   the service stores onto the speaker, "Take the speaker's" stores what the speaker has. Either
   way the other entry stays in the catalog, so the choice can be undone.
3. **"Refresh sources on speaker"** in the player, or the admin Health tab's QuickFix at
   `http://<service-host>:8000/admin`, to push the stored presets now instead of at the next fetch.
4. **`soundtouch-cli setup sync --confirm`** (AfterTouch's own CLI; admin "Sync Data") imports a
   speaker's whole list into the service.
   It refuses an import that would shrink what is stored unless confirmed, and it is never shared
   to the other speakers.
5. **This skill's snapshot and `restore`**, by hand, when all of the above disagree with what the
   owner wants. The per-speaker template is the copy that lives OFF the service, so it survives a
   lost data directory.

The upstream guide describes the first four in full:
https://gesellix.github.io/Bose-SoundTouch/docs/guides/PRESETS/

### Alert, do not auto-repair

What an owner actually needs is to be TOLD when presets go missing. A writer that repairs silently
answers a different question, and answers it in a way that destroys the evidence.

Build the alarm on `check`, which never writes, and act on its EXIT CODE. The two failures are not
one failure and must not share a threshold:

| Exit | What it found                                                         | How patient to be                                                                                                                                                       |
|------|-----------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 0    | every speaker answered, every button holds its stream                 | nothing to do                                                                                                                                                           |
| 1    | a speaker ANSWERED and is short of its presets                        | this is the real thing. Report the first one                                                                                                                            |
| 2    | a speaker could not be read at all, or the template could not be read | a speaker is usually asleep or on flaky WiFi, so require a long streak before mailing; the envelope's `error` says which, and a template error does not heal by waiting |

Collapsing 1 and 2 into one "it failed" branch is the mistake that makes the alarm useless, and it
is the shape a shell `if` falls into by default. Measured at the same site: one WiFi speaker that
sleeps was unreadable over and over while never once being short of presets. An
alarm that mailed on any non-zero exit would have been almost entirely that speaker napping, and
the owner would have learned to ignore it before a real loss ever arrived.

A workable shape, hourly:

- Keep a per-failure STREAK across runs in a small state file.
- Exit 1 mails at a streak of 1. A preset loss is rare and does not heal on its own.
- Exit 2 mails only after most of a day of consecutive failures. At an hourly cadence, 8 is a
  reasonable default and 24 is a quiet one; pick from what your own week of readings shows.
- Hold a due alert for a few minutes and re-check before sending it, because a speaker that has
  been unreachable for half an hour can be back three minutes later.
- Sit out a cooldown after mailing, and send one message when it recovers.
- Say WHICH failure it is in the subject. They need different responses: a short speaker wants
  a `restore` run, an unreachable one wants someone to look at the network.

**`check` does not prove the service is up.** It reads the speaker's stored presets and compares
them with the template, and it never contacts the service to do it, so a service that died after a
`:latest` pull leaves `check` reporting 0 on every speaker while nothing would actually play. The
alarm above watches preset drift and reachability, not the service. Watch the service separately,
and pin its image rather than tracking `:latest` if a silent update is the thing being guarded
against.

`validate` is the other half, on its own schedule. It fetches the stations themselves, which is the
one failure neither the speaker nor the service can report: a station can go off the air with
everything locally correct. Weekly is enough.

Tell the owner what to expect. With an alarm and no repair loop, presets that vanish and do not
come back at the speaker's next fetch STAY vanished until someone acts - "Keep ours" in the player,
or a `restore` run - and that is the point: they find out.

### After every AfterTouch update

The Orion wrapping this skill writes is a copy of upstream's, so it can fall out of step. `check`
reads the stream back out of whatever a slot holds instead of comparing strings, so a format
change shows up as an alarm rather than as silent rewrites. After updating the service, save one
preset from the player, then run `check` against a template that holds that station on that
button. Exit 0 means the two still agree. Exit 1 on a slot you can hear playing means the format
moved: stop using `restore` until this skill is updated. Run `soundtouch_service.py health --service <service>` as
well: an update can reset or re-read the service's settings, and relative presets play only while
its registry names the service's own address.

## Acceptance: listen, do not count

Counting presets proves they were written, not that they play.

1. Turn the volume down first.
2. Play one preset and watch until it reaches the playing state.
3. Play a DIFFERENT preset and watch again. One working station does not prove the set works.
4. Put the volume back.
5. Reboot, wait three minutes, and check what the presets do on their own. This step MEASURES; it
   does not presuppose an answer. Presets still there is the common result and means nothing
   more is needed. Presets gone is the wipe, and sends you to "Measure it before you automate"
   and the service's own tools, not to a timer.

When checking that a second preset played, require the station NAME to change. Waiting only for the
playing state passes instantly when the speaker is already playing the previous preset, which proves
nothing at all. Onboard's `play` command applies this rule itself: it reads `/now_playing` right
before the press (`before` in its output) and passes only when, after the press, the station named
by `--expect` plays AND either the speaker showed another station name than `before`
(`proof: changed`) or the playing station is exactly the name the pressed button stores
(`proof: preset-name`). The expected station still playing from before the press is not proof,
and neither is that station's status changing (a station a wake resumed goes from buffering to
playing on its own).
