# Pointing a speaker at the local service

## A speaker carries FOUR service URLs, not one

| Field            | What it does                          | Value after migration                                 |
|------------------|---------------------------------------|-------------------------------------------------------|
| `margeServerUrl` | Account, presets, device registration | `http://<service-host>:8000`                          |
| `bmxRegistryUrl` | The list of source TYPES, so: radio   | `http://<service-host>:8000/bmx/registry/v1/services` |
| `statsServerUrl` | Telemetry                             | `http://<service-host>:8000`                          |
| `swUpdateUrl`    | Software update                       | `http://<service-host>:8000/updates/soundtouch`       |

Rewriting only the account URL is the single most common mistake, and it produces a speaker that
looks migrated: it registers, it syncs presets, and it plays nothing at all. Radio source types
reach the speaker ONLY through `bmxRegistryUrl`. While that still points at the dead cloud the
speaker mounts no radio source, discards every preset that names one, and then sends its empty
preset set back to the service.

## The write order decides whether any of it survives

Write the four `sys configuration` commands FIRST, then `envswitch boseurls set`, then reboot.

`envswitch boseurls set` does not only set its own two values: it SAVES the current runtime state to
the layer that survives a reboot. Run it first and it saves the OLD values, so every `sys
configuration` written afterwards is discarded at the next boot even though each one answered `OK`.
Nothing reports this. The speaker simply comes back on the old configuration.

`envswitch` also accepts only two URLs, the account and the update one. `bmxRegistryUrl` and
`statsServerUrl` can ONLY be set by `sys configuration`, so a migration that skips those commands
never sets them at all.

The skill's own command writes them in that order and reads the result back from the speaker:

```bash
uv run scripts/soundtouch_onboard.py --ip <speaker-ip> --service http://<service-host>:8000 migrate --confirm
```

`--service` must be `http(s)://host[:port]` and nothing else: an IP address or a host name, an
optional port, no path, no quote, no space. Anything more is refused with exit 2 before a single
command is sent, because the value goes into telnet command lines and into a field the firmware
hands to a shell.

Without `--confirm` it only prints the commands it would send (`would_run`). With it, the envelope
carries the `getpdo` read-back (`urls`, `cloud_leftovers`, `still_injected`, `missing`,
`not_as_written`) plus every telnet reply, and `ok` is true, exit 0, only when all four URLs are
present, each one is exactly the value written for `--service`, none names the Bose cloud, none
carries a `;`, and every reply reached the prompt. `not_as_written` lists each field whose
read-back differs from what was written, as `want` and `have`: a speaker that kept an OLD local
service address shows up there and nowhere else. That read-back is the LIVE configuration; run
`reboot --confirm` next.

The service can do the same:

```bash
curl -X POST "http://<service-host>:8000/api/setup/migrate/<deviceId>?method=telnet&target_url=http://<service-host>:8000"
```

Use `method=telnet`. The xml method needs SSH open, and telnet is what this skill has tested. If a
speaker ends up with its runtime and persisted layers disagreeing after an in-place migration,
re-running with telnet is the documented fix.

Pauses between the commands are unnecessary: the whole sequence sent back to back lands as
completely as one spaced over seconds. When automating, wait for the `->` prompt and NOT for the
string `OK`, because `envswitch boseurls set` replies `Setting Bose Server URLs to ...` and never
says `OK`.

## Verify from the speaker, not from the service

The service cannot see what the speaker actually stored. Ask the speaker:

```bash
printf 'getpdo CurrentSystemConfiguration\r\n' | nc <speaker-ip> 17000
```

The value sits on the line AFTER its field name:

```
margeServerUrl {
  text: "http://<service-host>:8000"
}
```

Any `bose.com`, `bose.io` or `bosecm.com` still present means the migration is incomplete. So does
any `;` in a value, which means an injection was never cleaned up, and so does a field that is not
listed at all. `uv run scripts/soundtouch_onboard.py --ip <speaker-ip> state` does this read for
you: it reports `cloud_leftovers`, `still_injected` and `missing` alongside the radio `sources`, and
exits 0 only when all three are empty. Given `--service` as well, it also reports `not_as_written`
and exits 0 only when every URL is the one that service asks for. `soundtouch_find.py` applies the
same rule, so the two never disagree: such a speaker reads `needs-migration` there (with the
`still_injected` and `missing` fields when they are not empty), and with `--service` one whose URLs
name another address reads `other-service`, its `other_service` field being onboard's
`not_as_written`.

## Reboot, then wait

| Way                                                               | Needs       |
|-------------------------------------------------------------------|-------------|
| `uv run scripts/soundtouch_onboard.py --ip <ip> reboot --confirm` | telnet only |
| `POST /api/setup/reboot/<deviceId>?method=telnet`                 | telnet only |
| `POST /api/setup/reboot/<deviceId>`                               | SSH open    |
| Unplug it                                                         | nothing     |

**The HTTP endpoint takes a method, and defaults to SSH.** Called bare on a speaker without SSH it
answers 500 without saying why, which reads as a broken service. Adding `?method=telnet` makes it
send `sys reboot` over the diagnostic port instead, so no speaker needs rooting just to be
restarted.

Do not trust the reply that it is rebooting. Confirm port 8090 actually drops, then comes back.
A wait that only checks for "back up" reports success instantly when the reboot never happened.

`reboot --confirm` does that check itself: it fails if port 8090 never drops within 60 seconds or
never comes back within 180. It then polls `/sources` for up to `--sources-wait` seconds (default
240) until internet radio is ready: `LOCAL_INTERNET_RADIO` READY and every source the speaker lists
READY. A source the speaker never lists reads `ABSENT` and does not count against it, for example
`RADIO_BROWSER` on the Wireless Link Adapter (firmware 20). A reboot can also drop the volume, so
the command reads it beforehand and puts it back; the envelope carries `down_after_s`,
`up_after_s`, `sources`, `volume_before` and `volume_after`, and `ok` is false (exit 1) when radio
is not ready or the volume did not return.

**An ok from `reboot` does not cover the speaker's state: read `/now_playing` before calling it
done.** A speaker can come back from this reboot stuck in setup, with its four URLs read back
right, every source READY and all six presets in `/presets`, and then ignore every preset button.
Measured once, on one of six speakers re-migrated to a new service address. `reboot`, `state` and
`soundtouch_find.py` all read it as fine; only `/now_playing` shows it:

```bash
curl -s http://<speaker-ip>:8090/now_playing
```

`STANDBY` or a station is fine. `source="SETUP"`, or an `EVENT_IN_WRONG_STATE` error, is cleared
by one POWER key press over HTTP, press then release, as in troubleshooting.md ("It answers, and
refuses every source"). Press it only on that reading: POWER switches the speaker between on and
standby, so on any other reading it changes what the owner sees instead of clearing anything.

Timings to tell the owner:

| After a reboot | What happens                     |
|----------------|----------------------------------|
| about 2 s      | the speaker asks for its account |
| about 70 s     | the web API answers again        |
| about 73 s     | account sync completes           |
| about 80 s     | radio sources are ready          |

Readiness varies by speaker, so do not declare failure before roughly 90 seconds.

## If the sources never mount

All four URLs correct and the radio sources never reaching READY means the speaker has no
account bound. Without one it never contacts the account URL at all, so this is stronger than "the
sources are missing". (If the sources read READY and radio still fails, check the registry
instead: `soundtouch_find.py` reports that as `registry-foreign`.)

```bash
uv run scripts/soundtouch_find.py --ip <speaker-ip>
```

A `needs-account` verdict means `/info` was read, its `margeAccountUUID` is empty, AND
`LOCAL_INTERNET_RADIO` is not READY. Some firmware reports the field empty while paired (the
Wireless Link Adapter on 20.0.6, see `access-and-rooting.md`), and a service before v0.141.0 then
files the speaker under the account `default` as well (upstream issue 780), so neither says it is
bound. On v0.141.0 or later, run `pair-account` (below) again for such a speaker: the service files
it under the account, with its live presets stored first, before the speaker is told. Measured on
one such adapter, the pairing then went through `/setMargeAccount` over HTTP and its `/info`
named the account from then on. Its
radio says it is bound either way: by the rule above, a speaker without an account never mounts its radio sources. So when
`LOCAL_INTERNET_RADIO` reads READY, `soundtouch_find.py` takes that as the binding, goes on to the
later checks, and says so in the speaker's `account_inferred` field rather than calling it
`needs-account`. Opening SSH on such a speaker still needs onboard's `--assume-paired`
(access-and-rooting.md), because that check runs on `/info` alone. `unreadable` means a read of `/info`,
`/sources`, `/presets`, the service URLs or the registry failed (`not_read` lists which), so the account may be
unknown rather than missing. The advice names the cause: a read of `/info`, `/sources` or `/presets`
that failed while the speaker starts passes after about 90 seconds; a closed port 17000 does not
pass with time (see access-and-rooting.md); an unreadable registry is the service's fault, checked
with `soundtouch_service.py health --service <service>`. A speaker that was registered to the Bose cloud brings its account with it; one that was
factory reset does not. Ask the service which accounts it already knows, then bind:

`<deviceId>` is the speaker's Ethernet MAC in upper case with no separators. Read it from the
service's own device list, or from the speaker, rather than typing it out:

```bash
curl -s "http://<service-host>:8000/api/setup/devices"      # what the service knows
uv run scripts/soundtouch_find.py --ip <speaker-ip>          # or ask the speaker
```

Each entry in the device list carries `device_id`, `name`, `ip_address`, `mac_address`,
`product_code`, `firmware_version`, `device_serial_number`, `product_serial_number`,
`discovery_method`, `account_id` and a `components` list (type, category, firmware version and
serial number of each board). Two of them need care:

- `product_code` does not tell the models apart: it reads `SoundTouch` for a SoundTouch 20 and for
  the Wireless Link Adapter alike. Take the model from the speaker's own `/info` `<type>`.
- `account_id` reads `default` for a device the service has not bound to an account. On a service
  before v0.141.0, the Wireless Link Adapter on firmware 20 stays at `default` while its radio
  sources read READY (upstream issue #780), the same speaker whose `/info` names no account (see
  above). On v0.141.0 or later, `pair-account` moves it under the account.

The service also has a Management API under `/api/mgmt/`, for linking Spotify and Amazon accounts
and for local accounts. It sits behind HTTP Basic Auth with `MGMT_USERNAME` and `MGMT_PASSWORD`
(`render --mgmt-password` sets the password), and nothing in this walkthrough needs it. A real path
there answers 401 without the credentials and a guessed one 404; neither means the service is
broken.

```bash
curl -s  "http://<service-host>:8000/api/setup/account-id-suggestions/<deviceId>"
curl -X POST "http://<service-host>:8000/api/setup/pair-account/<deviceId>?account_id=<account-id>"
```

The service does the pairing by talking to the SPEAKER: it resolves the device id to an address and
tries the speaker's own HTTP call first, falling back to telnet. So the speaker has to be known to
the service and reachable from it, but it does NOT need to be pointing at the service yet. That is
why pairing works before migration, and why it fails with a 404 when the service has never seen the
device: add it by address first.

```bash
curl -X POST "http://<service-host>:8000/api/setup/devices" \
     -H 'Content-Type: application/json' -d '{"ip":"<speaker-ip>"}'
```

The address goes in a JSON body; without one the call answers 400. The service reads the speaker
straight away, so an unreachable speaker answers 502 instead of being added.

The account id is a QUERY parameter. The body of this call is never read, so an id sent there is
simply absent, and the 400 that comes back is for the missing `account_id` parameter. It does NOT
have to be seven digits. Seven digits is what the service GENERATES, so that is what most accounts
look like, but the endpoint accepts any path-safe identifier - which matters because a speaker can
arrive carrying something else entirely, and a seven-digit rule would reject it and drop the
device.

Prefer this endpoint over the speaker's own `setMargeAccount`: on newer firmware that returns 404,
on some units the handler wedges, and it returns 502 when the speaker never had an account. The
firmware also wants a full acknowledged pass through its pairing exchange rather than that call on
its own.

Never call `POST /setMargeAccount` with an empty body to test. It has been observed returning 200
while silently clearing the account and unbinding a working speaker. A later retry on the same
device returned 400 and changed nothing, so this is state-dependent: not a rule you can rely on in
either direction, and a good reason not to probe with it.

**Think before putting every speaker on one account.** They may share one, as they did with Bose,
and presets are stored per device inside it. But a shared account is the condition that the
reboot-time preset wipe correlates with, and a setup using a distinct account id per speaker has not
reproduced it. If presets keep vanishing on one speaker in a multi-speaker home, that is the first
thing to change. See `presets.md`.

## Moving the service to a new address

When the service moves to another machine, stop the old one and carry its whole data directory
across, as upstream's guide "Moving AfterTouch to Another Host" describes
(`https://github.com/gesellix/bose-soundtouch/blob/HEAD/docs/content/docs/guides/MOVING-HOSTS.md`):
it holds the accounts, the stored presets and the certificate authority the speakers already
trust, and under that authority the service issues itself a certificate for the new address.
This is the copy SKILL.md's "Copying a service's data directory" warns about, so correct
`server_url` and `https_server_url` in its `settings.json` before the speakers are migrated
("The registry names another host" in troubleshooting.md).

Re-rendering the compose file (service-setup.md), migrating and rebooting every speaker, then
`relativize` for the host-bound presets (presets.md) moves the speakers' URLs, their registry and
their buttons. It does not move a station URL that another store already holds with the old
address written in, and each of those stays silent while every check reads ok. Measured after one
such move: a zone master's 21 channels, 40 places in the service's own data directory and every
speaker's own recently-played list still named the old address. Change each store too:

- **The service's data directory.** `catalog.json` at its top and every
  `accounts/<account>/devices/<deviceId>/Recents.xml` hold absolute station locations. With the
  container stopped (`docker compose stop`, or while it is stopped for the move anyway), rewrite
  the old base address to the new one, then start it again. This keeps a `.bak` copy of each
  file it changes and stops if a file no longer parses; delete the copies once the service works
  on the new address. It replaces one spelling of the old address. If the sweep below still lists
  one of these files, run it again with the spelling it holds, ended at the port or at the `/`
  after the host (`'https://192.0.2.10:8443'`, `'http://192.0.2.10/'`), never at the bare
  address, which would also rewrite `192.0.2.100`:

```bash
python3 - 'http://192.0.2.10:8000' 'http://198.51.100.20:8000' \
    <data-dir>/catalog.json <data-dir>/accounts/*/devices/*/Recents.xml <<'EOF'
import json, shutil, sys, xml.etree.ElementTree as ET
old, new, *files = sys.argv[1:]
for f in files:
    text = open(f, encoding="utf-8").read()
    if old not in text:
        continue
    out = text.replace(old, new)
    (json.loads if f.endswith(".json") else ET.fromstring)(out)  # stop if it no longer parses
    shutil.copy2(f, f + ".bak")
    open(f, "w", encoding="utf-8").write(out)
    print(f, text.count(old))
EOF
```

- **Each speaker's own recently-played list**, `curl -s http://<speaker-ip>:8090/recents`. An item
  picked from it that names the old host stays silent. The scripts here do not write that list,
  and whether it refreshes from the service's `Recents.xml` at the next reboot is not measured, so
  tell the owner to start such a station from a preset or the player instead. A hit there is an
  entry to avoid, not a store you can change.
- **Anything else that stores station URLs**: a third-party zone master, a home-automation scene,
  a script. Each needs the same change. Where it accepts the relative form `/station?data=...`
  (presets.md), store that: it names no host, so the next move leaves it alone.

Finish with a sweep, on the service machine and on any machine that runs a zone master or a
home-automation system (add any other directory such a machine keeps its data in, and sweep for
the old host name as well if the service was ever reached by one), and treat every hit in the
first command as a store still to change:

```bash
sudo grep -rlwF --exclude-dir=interactions --exclude='*.bak' '192.0.2.10' /etc /opt /var/lib
curl -s http://<speaker-ip>:8090/recents | grep -cwF '192.0.2.10'   # each speaker; see above
```

Leave out `-I`: it skips binary files, and a binary database (a zone master's, a home-automation
system's) is one of the stores that can hold the old address. `-w` keeps `192.0.2.10` from
matching `192.0.2.100`. The excluded `interactions/` directory is the service's record of past
requests, not a store. A binary file is changed through the program that owns it, never by
rewriting its bytes.
