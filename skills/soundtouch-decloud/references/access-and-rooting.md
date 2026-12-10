# Getting access to a speaker

Everything here is done over the network, with the scripts in this skill. There is no USB step.

**Port 17000 is the diagnostic port.** It needs no credentials and speaks a small command language
ending each reply with a `->` prompt. Everything the migration needs can be done here, and most
owners never need more.

It is open on most models, but not a guarantee: some hardened firmware builds do not expose it, and
on a vanilla ST10 running 27.0.6 a probe found `envswitch` itself missing from the command table
while other units on the same firmware family accept it. Treat a missing `envswitch` as a
property of that unit, not a broken speaker: no script checks for it in advance, and its reply
shows in the `telnet` array of the `migrate` or `enable-ssh` envelope. Say so to the owner rather
than retrying. Where the port is closed, `soundtouch_find.py` cannot read the service URLs and says
`unreadable` with a `telnet_error` naming the closed port; waiting or rebooting does not change
that. Whether such a speaker is set up shows in what it plays (onboard's `play`).

## Port 22 and the clock

**Port 22 is SSH, and is closed on a stock speaker. Open it where you can.** Not to satisfy a
checklist: because the clock repair runs over it, and nothing on the speaker can do that job.

A SoundTouch has no battery-backed RTC and, with the Bose cloud gone, nothing that sets its clock:
no init script starts `ntpd`, `/etc` is a read-only ubifs so none can be added, and its DHCP client
ignores option 42. It keeps good time while powered and resets to 2015 the moment power is cut.
TLS cannot validate a certificate against a clock eleven years out, so every HTTPS station then
dies at BUFFERING and INVALID_SOURCE while a plain-HTTP one plays normally, with every other check
reading green. The speaker cannot repair this itself. The only repair is from outside, over SSH:

```bash
ssh -o HostKeyAlgorithms=+ssh-rsa -o PubkeyAcceptedAlgorithms=+ssh-rsa root@<speaker-ip> \
    'ntpd -q -n -p <lan-gateway>'
```

So a speaker whose SSH stays closed loses its radio at the next power cut and cannot be fixed
remotely. That is the reason to open it. Weigh it against the root-access cost under "Logging in"
below, and put both to the owner rather than deciding for them. Where there is no reason against
it, the answer is open.

### Set the timezone while you are in

This is a standard step for every speaker whose SSH is open, not a fix for a symptom. Check it once
per speaker, and set it wherever it is unset.

`/etc/localtime` on a SoundTouch is a symlink to `/mnt/nv/localtime`, and `/mnt/nv` is the
speaker's writable, persistent store: the same place the SSH marker lives. The factory value is
`/usr/share/zoneinfo/NOT_SET`, which makes the speaker run on UTC. Setup normally replaces it with
a real zone, but a speaker can come through setup and migration with it still unset. Nothing
reports that; the only outward sign is that `date` on the box prints `GMT` where its siblings print
their local zone.

Read it on every speaker, and set it to the OWNER's zone (an IANA name such as `Europe/Berlin`),
never a zone copied from an example. Type it in a root session opened as under "Logging in" below:

```sh
readlink /mnt/nv/localtime
zone=Europe/Berlin    # the owner's zone
test -f /usr/share/zoneinfo/$zone && ln -sf /usr/share/zoneinfo/$zone /mnt/nv/localtime && sync
readlink /mnt/nv/localtime; date
```

The `test -f` matters: a symlink to a zone the firmware does not ship would leave the speaker with
no usable zone at all. If it fails, the link is left untouched; list what the firmware ships with
`ls /usr/share/zoneinfo/<region>`, pick the owner's city or the nearest one in the same zone, and
if nothing fits leave `NOT_SET` in place and tell the owner. No remount is needed, because `/mnt/nv`
is already writable, and the change survives a reboot for the same reason the SSH marker does.
Running processes pick it up at once: measured on a SoundTouch 20 on 27.0.6, the speaker's own web
server switched its `Date` header to local time within the same minute, with no reboot. To undo
it, point the link back at `/usr/share/zoneinfo/NOT_SET`.

Why it is standard: an unset zone is a difference from what setup leaves on a healthy speaker, and
the reason to remove it is that it gets in the way of diagnosis. It also puts every speaker's `Date`
header on the same footing, so the clock reading below compares like with like. In one fleet of six
speakers, the only one left on `NOT_SET` was also the only one that kept dropping into SETUP while
it was running. Nobody has shown that one caused the other, so do not tell an owner that setting
the zone cures that fault. The point is that a speaker which still misbehaves after this step has
one fewer difference to explain.

### Clock display and display language: the rest of an unfinished setup

A speaker that was factory reset after the Bose cloud shut down, and then bound to the account
through the replacement service, never ran the app's own setup. The timezone above is one setting
it misses; two more stay at their factory values, while a speaker set up with the app has all three
already set. Both are on the speaker's own API on port 8090, so they need no SSH, and the firmware
writes its own persistent file when you set them.

Read both on EVERY speaker, not only the one you suspect:

```bash
curl -s http://<speaker-ip>:8090/clockDisplay
curl -s http://<speaker-ip>:8090/language
```

An unfinished speaker reads `timezoneInfo="NOT_SET"` with `userEnable="false"` and
`TIME_FORMAT_12HOUR_ID`, and `<sysLanguage>0</sysLanguage>`. Set it by POSTing the same documents
back, with the owner's zone and the values the owner's OTHER speakers read:

```bash
curl -s -X POST http://<speaker-ip>:8090/clockDisplay --data-binary \
  '<clockDisplay><clockConfig timezoneInfo="Europe/Berlin" userEnable="true" timeFormat="TIME_FORMAT_24HOUR_ID" userOffsetMinute="0" brightnessLevel="70" userUtcTime="0" /></clockDisplay>'
curl -s -X POST http://<speaker-ip>:8090/language --data-binary '<sysLanguage>2</sysLanguage>'
```

Copy `timeFormat`, `brightnessLevel` and the language number from a sibling's GET, not from this
example. The mapping from language number to language is not documented here, so never pick one:
with no sibling to copy from, or with siblings that disagree, leave the language at `0` and ask the
owner which speaker's display language they want copied. Read both back after the POST; it answers
with the new document.

These POSTs, like the timezone link, are CHANGES to the speaker: say what will change and get the
owner's yes first, as for any other write.

Measured on a SoundTouch 20 on 27.0.6: both POSTs returned 200, the read-back showed the new values,
the firmware wrote `ClockDisplay.xml` and `CurrentDisplayLanguage.xml` under
`/mnt/nv/BoseApp-Persistence/1/` itself, and the speaker stayed in STANDBY throughout. NOT measured:
whether the clock POST alone also moves `/mnt/nv/localtime`, because that speaker's link had already
been set by hand. Where SSH is open, set the link as above as well and read it back.

Leave the other files such a speaker lacks alone. `Marge.xml` holds an account token the Bose cloud
issued to that one speaker and nothing can reissue it; a copy from another speaker is that speaker's
token. `IoT.xml` points at Bose's IoT endpoint, which is gone. The rest are history lists, Bluetooth
and AirPlay pairings and changed preferences, which appear by themselves when the speaker is used.

### Reading the clock without a shell

A closed speaker cannot be repaired, but it can still be READ, which is what decides whether the
clock is the fault at all. Its own web server writes its system clock into the `Date` header of
every response, so one request answers the question:

```bash
curl -sD - -o /dev/null http://<speaker-ip>:8090/info | grep -i '^Date:'
```

`soundtouch_find.py` reads that header for every speaker it surveys and reports `clock-wrong` when
the box is more than a day out, so a speaker with a dead clock is not reported as `ready`. It is the
last check, so a speaker with any other fault reports that fault first, and a header that cannot be
read leaves the verdict alone. The envelope's `clock` object carries the `verdict` and the box's own
`reading`.

The reading has limits. It is the box's LOCAL time, which the header then labels GMT, so a correct
clock can read a whole UTC offset out - judge it in days, never in seconds. It is a diagnosis and
nothing more, because no request on that port can set a clock. And it is worth calibrating once on a
speaker whose SSH IS open, where `date` over SSH and the header can be compared within the same
minute: they print the same wall clock, which is what makes the header trustworthy on the speaker
where you have no other way to look.

## Check what is already open

```bash
uv run scripts/soundtouch_find.py --ip <speaker-ip>
```

Never probe a port with the `echo > /dev/tcp/host/port` shell redirect. It is a bash builtin, and
under `sh` (which is dash on Debian and Ubuntu, and is what `docker exec` and `ssh host 'cmd'` often
give you) it fails for every port, so a wide-open port reports as closed and nothing says why.

## Opening SSH

```bash
uv run scripts/soundtouch_onboard.py --ip <speaker-ip> \
    --service http://<service-host>:8000 enable-ssh --confirm
```

It does nothing if port 22 is already open. Otherwise it checks the precondition below and refuses
if it is not met (exit 2, a question left unanswered). Without `--confirm` it reports what it would
run. With it, it writes the injection, polls port 22 for 30 seconds (150 seconds with
`--full-config`, which reboots), reports `ssh_open`, and tells you the next step.

Then run the migration, always. The method leaves shell text in a live configuration value and only
this takes it out:

```bash
uv run scripts/soundtouch_onboard.py --ip <speaker-ip> \
    --service http://<service-host>:8000 migrate --confirm
```

### The precondition that makes it silently do nothing

A genuinely unpaired speaker - factory reset, empty `margeAccountUUID` - **does not poll
`margeServerUrl` at all.** Pointing a reset device's marge URL at a listener recorded zero requests
over ten minutes. The method works by riding a value the speaker reads, so on an unpaired device
there is no read cycle for it to fire on: nothing happens, and nothing says so.

`enable-ssh` refuses in that case rather than appearing to succeed. Bind an account first, per the
account section of `migration.md`, then run it again.

### What it actually sends, and the two forms

The firmware passes the URL value to a shell, so a suffix appended to it runs on the speaker:

```
;touch /tmp/remote_services;/etc/init.d/sshd start
```

The **default form** writes that through the persistence layer alone. It is the field-confirmed
one on the CineMate 520 `lisa` variant, and it is what to try first everywhere:

```
envswitch boseurls set "http://<service-host>:8000;touch /tmp/remote_services;/etc/init.d/sshd start" "http://<service-host>:8000/updates/soundtouch"
```

**The injection fires when the speaker READS the value, and on some units that is only at the next
boot.** Measured on a SoundTouch 20 on 27.0.6.46330: the command was accepted and returned to the
`->` prompt, port 22 stayed refused,
and `state` showed all four URLs clean - because `envswitch boseurls set` writes the STORED
configuration while `state` reads `getpdo CurrentSystemConfiguration`, which is the RUNTIME one.
They are two different values until a boot copies one onto the other, so `getpdo` cannot confirm
this write before a reboot. After one, the runtime `margeServerUrl` carried the injection,
`/tmp/remote_services` existed and `sshd` was running.

A refused port 22 straight after the write is therefore not a failure and not grounds for the fuller
form. `enable-ssh` reports it as a question left unanswered (exit 2) and tells you to run
`reboot --confirm` and check port 22 again; `uv run scripts/soundtouch_find.py --ip <speaker-ip>`
shows it in its `ports` object (key `22`).

Only if port 22 is still refused after that reboot does the speaker need the fuller form, which also
puts the injection on the runtime `sys configuration` key and reboots by itself. Both differences
appear to matter:

```bash
uv run scripts/soundtouch_onboard.py --ip <speaker-ip> \
    --service http://<service-host>:8000 enable-ssh --full-config --confirm
```

It is reported on the SoundTouch Portable (Series I) and some CineMate 520 units, and upstream
records the automation of it as candidate behaviour still awaiting confirmation on hardware. Some
ST10 and CineMate 520 units never start `sshd` over telnet at all and need the serial or U-Boot
route, which is outside this skill.

**A Wireless Link Adapter on 20.0.6 is in that last group.** With either form, each followed by a
reboot and the full readiness window, the injection reaches the runtime `margeServerUrl` every
time, so the write, the persistence and the boot copy all work, and port 22 stays refused. That firmware never passes the value through
a shell. The tell that separates it from a speaker that simply needs more time: `getpdo` shows the
injection live and `sshd` is still not running. Do not keep escalating on such a unit; clean the
injection off with `migrate --confirm` so no shell text is left in a live configuration value, and
tell the owner it needs physical access.

Pauses between the commands are unnecessary: a controlled A/B across three variants found
identical outcomes at zero and five second gaps.

### `remote_services on` is a dead path

`remote_services on` over port 17000 does not exist on firmware 7.x and later, so it is a dead path
on anything this migration targets. That is firmware 27.x, and `sys configuration` and `envswitch` are confirmed working there on ST10,
ST20, ST300, Wave III and Wave IV, with the one ST10 exception noted at the top of this file.

### When the account field lies: `--assume-paired`

The precondition above reads `margeAccountUUID` from `/info`, and on some firmware that field is
EMPTY on a speaker that is properly paired. Measured on the Wireless Link Adapter on 20.0.6: the
field reads empty while the speaker is fetching `/streaming/account/<id>/full` from the service
with `User-Agent: Bose_Lisa/20.0.6`. The refusal is then a false negative, and it blocks the one
device class that most needs looking at. That adapter was paired through the telnet fallback; after
a later `pair-account` that went through `/setMargeAccount` over HTTP (AfterTouch v0.141.0 or
later, see migration.md), its `/info` named the account, which is all the precondition reads.

Confirm the pairing from the SERVICE rather than from `/info`, which is the side that cannot lie
about it - with `RECORD_INTERACTIONS` on, look for that speaker's own requests under the data
directory - then re-run with the bypass:

```bash
uv run scripts/soundtouch_onboard.py --ip <speaker-ip> \
    --service http://<service-host>:8000 enable-ssh --assume-paired --confirm
```

The envelope of the confirmed run then carries `precondition_bypassed`, so a later reader can tell
a skipped check from a satisfied one; a dry run without `--confirm` shows `account: (empty;
proceeding on --assume-paired)`. `soundtouch_find.py` reads the same field but also the radio
sources: once `LOCAL_INTERNET_RADIO` reads READY it treats the speaker as bound and marks it with
`account_inferred` (see migration.md), so `needs-account` from find on such firmware means the radio
has not mounted either. Do NOT reach for this on a speaker that is genuinely unpaired: there the
precondition is right, the injection has no read cycle to fire on, and the run does nothing at all
while appearing to succeed.


## Making it survive a reboot

The method only leaves the marker in `/tmp`, which is cleared on every boot. Skipping this fails
SILENTLY: everything works until the next power cut, and then the speaker looks as though the whole
procedure never happened.

On the speaker, the root filesystem may need remounting first, and `/etc` is the preferred location:

```sh
(touch /etc/remote_services 2>/dev/null || (mount -o remount,rw / && touch /etc/remote_services))
touch /mnt/nv/remote_services
```

Prove it took by rebooting and checking that the `/tmp` marker is gone while a persistent one
remains:

```sh
for f in /etc/remote_services /mnt/nv/remote_services /tmp/remote_services; do
    [ -e "$f" ] && echo "YES $f" || echo "no  $f"
done
```

Only `/tmp` present means access disappears at the next boot.

## Logging in

The firmware only offers old host key algorithms, so a current SSH client refuses it by default:

```bash
ssh -o HostKeyAlgorithms=+ssh-rsa -o PubkeyAcceptedAlgorithms=+ssh-rsa root@<speaker-ip>
```

User `root`, no password. Tell the owner plainly: anyone on their network can log into the speaker
as root once SSH is open. Weigh that against the clock repair above, which is
the thing that usually needs it. To close it again, delete both markers named under "Making it
survive a reboot" (`/etc/remote_services` and `/mnt/nv/remote_services`) and reboot; leaving one
behind keeps SSH open at every future boot.

A factory reset does NOT close it. Reset clears the account, the presets, the four URLs and the
name, but the persisted markers survive and SSH and telnet stay open. Recovery from a reset is
re-migrate, re-pair, rename and restore presets, with no need to re-run the SSH-enable method.

## The upstream CLI

AfterTouch also ships `soundtouch-cli`, which covers similar ground (`setup enable-ssh`,
`setup migrate`, `setup remote-services`, `setup inspect`, `preset store`, `account pair`) and has
options this skill does not wrap, notably `--authorized-key` to install a key instead of relying on
the empty-password login, and `--close-17000` to firewall off the diagnostic port (after which
`soundtouch_find.py` can no longer read the speaker's service URLs and calls it `unreadable` for
good, and onboard's `migrate` cannot reach it). Worth knowing it
exists, and worth reading when a device does something the scripts here do not cover. The procedures
in this skill are the ones tested here, and are what its scripts implement.
