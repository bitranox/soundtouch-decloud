# When it does not work

Start at the service's own health tab, `http://<service-host>:8000/admin`. It checks whether a
speaker's URLs still point at the dead cloud, which is the most common cause by a wide margin.

## Symptom to cause

| Symptom                                                                | Cause                                                                                                                                                                                                                                                                             |
|------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Service starts, finds no speakers at all                               | Bridge networking. Discovery is multicast; use host networking, or on Docker Desktop `render --network ports` and add each speaker by IP                                                                                                                                          |
| One speaker missing, others found                                      | Asleep, on a guest network, or on a different subnet                                                                                                                                                                                                                              |
| Speaker in STANDBY stops answering ping and :8090                      | Asleep in Wi-Fi power save, or a wedged radio. Ping it beside a standby neighbour for 60 s before acting; see below                                                                                                                                                               |
| `/sources` lists no radio source                                       | `bmxRegistryUrl` still points at the dead cloud                                                                                                                                                                                                                                   |
| All four URLs local, still no radio source                             | No account bound; `soundtouch_find.py` says `needs-account` (see migration.md for firmware that reports a paired speaker as unbound, and `account_inferred`)                                                                                                                      |
| `soundtouch_find.py` says `unreadable`                                 | A read of `/info`, `/sources`, `/presets`, the URLs on port 17000 or the registry failed, usually while it boots; `not_read` lists which, `*_error` says why. Wait 90 seconds and run it again; if it stays, `soundtouch_onboard.py --ip <speaker-ip> reboot --confirm`           |
| `find --service` says `other-service`                                  | Its URLs name another address than that service, usually an old one (`other_service` lists `want` and `have`); it plays only until its next restart. Run onboard's `migrate --confirm` with that `--service`, then `reboot --confirm`                                             |
| Presets accepted, gone after every reboot                              | The boot wipe. Try a per-speaker account id, then the player's "Keep ours" or "Refresh sources on speaker"; see references/presets.md                                                                                                                                             |
| Preset selected, nothing plays, gives up after ~20 s                   | The location is a raw stream URL, not the Orion station adapter                                                                                                                                                                                                                   |
| Buffering, then gives up after ~20 s                                   | Format is right. Either the audio never arrived, or upstream issue #604                                                                                                                                                                                                           |
| Stations and presets fail though every URL is local and all read READY | The service's registry names another host: a copied install's `settings.json` `server_url` beats `SERVER_URL`. `soundtouch_find.py` says `registry-foreign`; see below                                                                                                            |
| Everything worked, then all speakers broke at once                     | The service's address changed. Re-render the compose file, migrate and reboot every speaker again, then run `soundtouch_presets.py check --ip <speaker-ip> --template <template>` and `relativize` any buttons it lists under `host_bound`; see service-setup.md and presets.md   |
| Values written, all accepted, gone after reboot                        | `envswitch` was written before the `sys configuration` writes                                                                                                                                                                                                                     |
| SSH worked, gone after a reboot                                        | The flash marker was never written                                                                                                                                                                                                                                                |
| Speaker plays but ignores presets, source reads LOCAL                  | A Lifestyle console sitting on its own input, not SoundTouch                                                                                                                                                                                                                      |
| Everything else checks out, plays nothing, service sees NO request     | Stuck in setup. `/now_playing` says `SETUP` or `EVENT_IN_WRONG_STATE`; see below                                                                                                                                                                                                  |
| Answers at once from its own subnet, no DNS and no stream beyond it    | The router pinned a static ARP entry to the speaker's other interface; see below                                                                                                                                                                                                  |
| Plain-HTTP stations play, every HTTPS one dies at BUFFERING            | The speaker's clock. No RTC battery, so a power cut resets it to 2015 and TLS fails. `soundtouch_find.py` reports this as `clock-wrong`, read from the speaker's own Date header and so also on a box with no shell; see access-and-rooting.md                                    |

## A standby speaker stops answering: asleep or a wedged radio

A speaker whose `/now_playing` source reads `STANDBY` and stops answering looks asleep, and asleep
means leave it alone. Tell the two cases apart with a control before acting: from a host on the
same LAN, ping the suspect and a neighbour that is also in standby on the same Wi-Fi side by side
for 60 seconds.

- **Asleep:** every ping is answered, only late (Wi-Fi power save, a few ms up to a few hundred),
  and `:8090` still answers promptly. Leave it.
- **Wedged radio:** nearly every ping and API call is lost (observed: 1 of 60 pings answered,
  against 60 of 60 for the neighbour) while the speaker's `tx failed` counter keeps climbing. A
  sleeping radio does not transmit, so a climbing counter means it is awake and its frames go
  unacknowledged. Read the counter over SSH (see access-and-rooting.md) whenever a request gets
  through, with `iw dev wlan0 station dump` (the `tx failed:` line), several times across the
  episode. With SSH closed neither the counter nor the uptime can be read: the ping test alone
  then only says the suspect is unreachable while its neighbour is not, and pings coming back
  after a `sys reboot` are the only signal left, so read them as consistent with a wedged radio
  (or with an episode that ended by itself), not as proof.

Reboot only once that test says wedged radio. Send a warm reboot over the diagnostic port and
retry it about every 20 seconds until one gets through:

```bash
printf 'sys reboot\r\n' | nc <speaker-ip> 17000
```

A warm reboot keeps the clock. Where SSH is open, confirm it happened by the speaker's uptime
(`cat /proc/uptime` over SSH, see access-and-rooting.md), not by pings coming back, and then keep
sampling pings and `tx failed` for at least an hour: the state can rebuild within minutes to hours,
and a recurrence means the reboot cleared a symptom and is not a fix, so do not automate it. A
reboot also cannot tell a fault in the speaker from interference at its spot, because both come
back after a reset; only moving the box separates them. This rests on a single site, and episodes
there also ended by themselves after several hours.

## The registry names another host

Every radio source a speaker mounts, and every relative preset it plays, comes from the base URLs
in the service's BMX registry (`http://<service-host>:8000/bmx/registry/v1/services`). The service
fills in its own address there, taken from `server_url` in `settings.json` in its data directory.
That setting BEATS the `SERVER_URL` the container was started with, so a service whose data
directory was copied from another install - a cloned container, a restored backup, a moved
machine - keeps sending every speaker to the old address. Every speaker still reads migrated,
every source still reads READY, and radio fails; absolute presets that name the right host keep
playing, which hides it further.

`soundtouch_service.py health --service <service>` says no when it happens, and `soundtouch_find.py`
says `registry-foreign` for any speaker whose port 17000 answers (it reads the registry address from
the speaker's own configuration). To see it by hand:

```bash
curl -s http://<service-host>:8000/bmx/registry/v1/services | grep -o 'http[s]*://[^/"]*' | sort | uniq -c
```

Every address listed must be the service's own, apart from `https://all.api.radio-browser.info`
and `https://boserp.radioapi.io`, which are real third-party services. In AfterTouch's DNS mode
the registry names `https://content.api.bose.io` on purpose; the checks report that as `dns-mode`,
not as a fault.

To fix it, stop the service, set `server_url` and `https_server_url` in `settings.json` to the
service's own address (or change it on the Settings page, which saves the same file), start it,
and run `health` again. Then **reboot every speaker**, one at a time:

```bash
uv run scripts/soundtouch_onboard.py --ip <speaker-ip> reboot --confirm
```

A speaker reads the registry when it starts and keeps the base URLs it got until it restarts.
`health` and `soundtouch_find.py` read the registry from the SERVICE, so both say ok straight
after the fix while every speaker still resolves against the old address. Measured: until the
speaker restarts, a relative preset fetches nothing and leaves the speaker on its previous station;
after one reboot the same button plays. `reboot` puts the
volume back afterwards, because a reboot can reset it (two ST20s came back at 10), and if a
speaker does not return on its address it says so: one on plain DHCP can come back on another.
The same applies after ANY registry change, including moving the service to a new address.

## It answers, and refuses every source

A speaker can pass every check in the table and still be silent: all four URLs local, account
bound, six presets in the adapter format, `LOCAL_INTERNET_RADIO` READY, wired and reaching the
internet. Nothing above explains it, because the fault is the speaker's own state machine, stuck
in setup. `/now_playing` is the only endpoint that shows it, in one of two shapes:

```bash
curl -s http://<speaker-ip>:8090/now_playing
# before anyone has touched it:
#   <nowPlaying ... source="SETUP"><ContentItem source="SETUP" isPresetable="true" /></nowPlaying>
# after a button has been pressed:
#   <error value="1043" name="EVENT_IN_WRONG_STATE">NowPlaying not supported in current state: Inactive</error>
```

Both mean the same thing, and neither is a normal idle state. `STANDBY` is what a healthy sleeping
speaker returns.

The speaker sends that error document with HTTP status 500 (observed on six readings in a row from a
stuck speaker, while a healthy one answered 200). `curl -s` prints it anyway, but a script that
treats an error status as "no answer" throws the diagnosis away and reports a speaker that did
answer as unreachable. Read the body. `soundtouch_onboard.py` does, and its `play` reports
`stuck_in_setup` instead of a timeout.

**The tell that separates this from every row above: the speaker issues NO request at all.** A
preset press leaves nothing in the service's interaction record, because the speaker never gets as
far as asking. Inspecting the service therefore finds nothing wrong, correctly, and that clean bill
of health is the misleading part.

Clear it with a POWER key press over HTTP, the API's own power button:

```bash
curl -X POST -d '<key state="press" sender="Gabbo">POWER</key>'   http://<speaker-ip>:8090/key
curl -X POST -d '<key state="release" sender="Gabbo">POWER</key>' http://<speaker-ip>:8090/key
```

Read `/now_playing` straight after the release call: it returns `STANDBY` at once, and a
preset then plays. There is no waiting involved, so if it still answers
`EVENT_IN_WRONG_STATE` on that immediate read, the key press did not take and a restart is
the next step. Only the HTTP path has been measured; whether the physical button on the
unit clears the same state is untested, so use the call.

What puts a speaker into this state is not established. It has been seen on a speaker that
had been up for hours rather than one freshly booted, so do not assume a recent restart or
a power blip explains it, and do not expect a migration to be involved.

**Do not reach for a reboot or a power cycle first.** Both do clear it, and both are the wrong
first move: they cost the 55-to-92-second readiness window for something a key press fixes in a
second, and they put the presets through a boot for no reason. Reach for a restart only if the key
press does not take.

## Reachable next door, dead beyond the router

A speaker that answers at once from a machine on its own subnet, but resolves no name and plays no
stream, can be cut off by the router's ARP table rather than by anything on the speaker. A
SoundTouch has two MAC addresses, one wired and one wireless. Reserving one address for both gives
the router two DHCP reservations for it, and some routers (pfSense among them) keep a PERMANENT ARP
entry for a reservation when its "ARP Table Static Entry" option is ticked. If that entry names the
interface the speaker is not using, machines on the same subnet still reach it, because they look
up its MAC themselves, while everything the router forwards to it goes to the dead interface.

The device ID does not settle which MAC is the right one: it is the WIRED MAC, and a speaker on
Wi-Fi answers from the other.

On the router (a pfSense shell, or Diagnostics > ARP Table):

```bash
arp -an | grep 192.0.2.30     # "permanent" is a pinned entry; a learned one shows "expires in"
```

Untick "ARP Table Static Entry" on every reservation of that speaker, both MACs, and apply. Then
remove the stale entry with `arp -d 192.0.2.30` and check that `arp -an` shows it with `expires
in`, not `permanent`. Keep the reservations themselves: they are what keeps the address fixed.

## One question per command

```bash
# What does the speaker actually have? (the live layer)
printf 'getpdo CurrentSystemConfiguration\r\n' | nc <speaker-ip> 17000

# What will apply after a reboot?
curl -s http://<speaker-ip>:8090/info | grep -o '<margeURL>[^<]*'

# Which sources are mounted? Read the status ATTRIBUTE; the tags are self-closing
curl -s http://<speaker-ip>:8090/sources

# What presets does it hold, and in what format?
curl -s http://<speaker-ip>:8090/presets

# What is it doing right now?
curl -s http://<speaker-ip>:8090/now_playing

# Is it bound to an account?
curl -s http://<speaker-ip>:8090/info | grep -o '<margeAccountUUID>[^<]*'
```

The live layer and `/info` CAN disagree straight after a `sys configuration` write. That is not a
fault: one is what is running, the other is what survives a reboot.

The persisted layer cannot be read back at all. `envswitch` answers `Invalid Command Option` to a
read; it is write-only, and only a reboot reveals what it holds.

## How long things take

Measured over ten observed reboots, and it is a RANGE, not a moment:

| Step                                     | Time                          |
|------------------------------------------|-------------------------------|
| `sys reboot` until the speaker drops     | 2.3 to 5.3 s                  |
| Able to answer `getpdo` over 17000 again | 55 to 92 s, median about 70 s |
| Radio sources ready                      | after that, not with it       |

**Readiness is per-port, not a single moment.** Port 8090 and the diagnostic port do not come back
together: waiting for 8090 and then immediately reading over 17000 returns an empty response on a
box that is otherwise up. A booting speaker also answers a bare HTTP 400 with an empty body before
its services are ready, which reads as a rejection rather than as "too early". Wait for the
interface you are about to use, not for a different port to answer first.

**Do not call anything broken before 90 seconds**, and after a power cycle give it a full 2 minutes
before concluding a port is genuinely closed rather than slow. Most "it did not work" reports are a
check made thirty seconds after a reboot.

Presets returning after a power cut depends on the speaker fetching them from the service once
it is up, so give it the same two minutes, then run
`soundtouch_presets.py check --ip <speaker-ip> --template <template>` rather than assuming either way.

## Still stuck: read the upstream documentation

The project is actively developed and its own guides move ahead of anything written here. When the
table above does not cover the symptom, or the fix does not hold, FETCH AND READ these rather than
guessing:

- `https://github.com/gesellix/bose-soundtouch/blob/HEAD/docs/content/docs/guides/TROUBLESHOOTING.md`
- `https://github.com/gesellix/bose-soundtouch/tree/HEAD/docs/content/docs/guides` for the rest:
  GETTING-STARTED, MIGRATION-GUIDE, MIGRATION-SAFETY, DEVICE-INITIAL-SETUP, SELF-HOSTING,
  RASPBERRY-PI, HTTPS-SETUP, MUSIC-SERVICES, SURVIVAL-GUIDE, CLI-REFERENCE
- `https://github.com/gesellix/bose-soundtouch/tree/HEAD/docs/content/docs/analysis` for how the
  firmware actually behaves, and `.../docs/content/docs/reference` for the model support matrix and
  the API endpoint list. Those two directories hold most of what is not in `guides`.
- `https://github.com/gesellix/bose-soundtouch/issues` when it looks like a bug rather than a
  misconfiguration. Several behaviours here are known upstream issues, including radio sources not
  activating after an in-place migration.

Read the page and act on what it says. If it turns out to be a known upstream issue, tell the owner
that plainly: it saves them hunting for a mistake they did not make.

## The service's own record of what happened

With `RECORD_INTERACTIONS` on, every request a speaker made is on disk under the data directory, in
UTC. That answers "did the speaker ever actually call us" definitively, which no amount of
inspecting the speaker can.

The timestamps are UTC and the container's clock is UTC. Correlating them with something seen at the
speaker means converting to local time first; comparing them raw comes out hours apart and invites a
confident wrong conclusion.
