# Standing the service up, and finding the speakers

The replacement is **AfterTouch** (`github.com/gesellix/bose-soundtouch`). It plays the part the
Bose cloud used to: it serves the account and its presets, publishes the list of source types, and
provides the playback adapter that internet radio runs through.

## Phase 2: where it runs, and pinning the address

Ask the owner where it will run. It needs Docker, and it must sit on the SAME network as the
speakers. A NAS, a Raspberry Pi, a small home server or an always-on PC all work.

**Then pin that machine's address, and say why.** Each speaker stores the service address in its own
configuration. If the address later changes, every speaker breaks at once, long after the change,
and nothing points at the cause. Either give the machine a static address, or reserve its address on
the router by its MAC. Ask the owner which they can do; if neither, stop here, because the rest of
the procedure will come undone.

Routers differ too much to give steps for each. Tell the owner the reservation is usually under
DHCP, LAN or Connected Devices in the router's web interface, and that it works by MAC address. To
read the machine's own MAC and current address:

```bash
ip addr            # Linux: look for "link/ether" and "inet"
ipconfig /all      # Windows
ifconfig           # macOS
```

If they cannot find it, the router's client list shows the same MAC beside the machine's name.

### A static address must lie outside the router's DHCP range

A reservation is safe wherever it sits. A STATIC address is not: one inside the range the router
hands out works for weeks, until the router gives the same address to a phone or a TV, and then
the service and every speaker that points at it break together. So before setting a static
address, find the range. The router's DHCP page states it (start and end address, or start and a
count).

When there is no router login, or a wrong password would lock the admin page (some consumer
routers lock it for hours after two failed attempts), ask the router's DHCP server itself. From a
Linux machine on the speakers' network, as root:

```bash
sudo "$(uv python find '>=3.11')" scripts/soundtouch_dhcp.py probe --address 192.0.2.10 --dev eth0
```

It needs Python 3.11 or newer, which a bare `python3` may not be (Debian 11 ships 3.9, Ubuntu 22.04
3.10), so it runs on the Python `uv python find` names, the one the preflight checked. The `$(...)`
runs as you, before `sudo`, so root needs no `uv`.

`--dev` is that machine's network interface (`ip addr` lists them; on a Proxmox host it is the
bridge, such as `vmbr0`). It asks the DHCP server about the two addresses next to the one you
want, as a new client would, and never completes a lease. The envelope's `verdict` holds one
word, and its `advice` says in a sentence what that word means for this address and what to do.
`outside` (exit 0) means the address is outside the range and nothing answers on it. Exit 1 means
pick another: `inside` (the router can hand it out), `in-use` (something answers on it, which is
expected when the service machine already holds it), or `other-subnet` (it is not on the network
the router serves at all, named in the envelope's `network`). `no-answer` (exit 2) means no DHCP
server replied on that interface, or it replied for only one of the two neighbours (each DISCOVER
is sent up to three times first; `unanswered` lists the neighbours that got no offer): run it
again. Before saying `outside` it needs proof
that the server hands out the address a client asks for: as two new clients it asks for two
addresses near the ones it was offered that nobody holds yet, and both must come back (the
envelope's `control` shows what was asked and offered). `cannot-tell` (exit 2) means they did not:
the server ignores requested addresses, or those two were taken, so the probe cannot read its
range. It runs on Linux only
and needs root; without either, or after `cannot-tell`, read the range from the router.

## Phase 3: Docker

Docker is the easiest route, not the only one. AfterTouch also ships pre-built binaries, installs
with `go install`, has its own Raspberry Pi and systemd deployment guides, and can run ON one of the
speakers. If the owner already has a way to run a service, do not make Docker a gate.

Check first, and only offer to install if it is missing:

```bash
docker --version && docker compose version && docker info
```

`docker compose version` answers without the Docker engine; `docker info` is the one that needs it,
as `docker compose up` will. Or run `uv run scripts/soundtouch_service.py check-docker`, which
answers the same in JSON (`daemon` false and `daemon_error` when the engine does not answer, with
a `next` saying whether to start it or to add the user to the docker group), and
`install-hint <system>` for the instruction below.

If that fails, ask which system the machine runs and walk them through it:

| System                          | What to tell them                                                                                       |
|---------------------------------|---------------------------------------------------------------------------------------------------------|
| Windows or macOS                | Install Docker Desktop from docker.com, then start it and re-run the check                              |
| Ubuntu, Debian, Raspberry Pi OS | `curl -fsSL https://get.docker.com \| sh`, then `sudo usermod -aG docker $USER` and log out and back in |
| Fedora, RHEL                    | `sudo dnf install docker docker-compose-plugin` then `sudo systemctl enable --now docker`               |
| Synology, QNAP                  | Install the Container Manager or Container Station package from the vendor's package centre             |

Re-run the check afterwards and confirm all three commands answer before continuing. On Linux, if
`docker info` says permission denied (or `docker` needs `sudo`) after installing, the group change
has not taken effect yet: they must log out and back in. If it says it cannot connect to the
daemon, the engine is not running: start Docker Desktop, or `sudo systemctl start docker`.

## Phase 4: the container

Let the script write it, so the file and the guide cannot drift apart:

```bash
uv run scripts/soundtouch_service.py render --host <service-host> --out docker-compose.yml
```

It refuses a loopback address, and anything in `--host` but an IP address or a host name (no
`http://`, no port). `--version` must be an image tag and `--data-dir` may hold no control
character. Every value it is given is written as a quoted string, so a password holding `#`,
`: ` or `$` arrives in the service exactly as typed. It produces this:

```yaml
services:
  soundtouch-service:
    image: "ghcr.io/gesellix/bose-soundtouch:latest"
    container_name: soundtouch-service
    restart: unless-stopped
    network_mode: host
    environment:
      PORT: 8000
      HTTPS_PORT: 8443
      DATA_DIR: /app/data
      SERVER_URL: "http://192.0.2.10:8000"
      MGMT_USERNAME: admin
      MGMT_PASSWORD: "change_me!"
      RECORD_INTERACTIONS: "true"
      DISCOVERY_INTERVAL: 5m
    volumes:
      - "/opt/soundtouch/data:/app/data"
```

`192.0.2.10` stands for the pinned address from phase 2. It appears here AND in every speaker's
configuration, so if it ever changes, re-render this file and migrate the speakers again. That is
the reason phase 2 pins it. It is also why a speaker cannot simply be told a new address from the
service's own settings: a speaker only learns one at migrate time. Re-migrating is not the whole
move, though: stores that hold station URLs with the address written in need changing too
(migration.md, "Moving the service to a new address").

There is no `HTTPS_SERVER_URL` in it on purpose: the service derives the HTTPS address from
`SERVER_URL` (same host, `https`, on `HTTPS_PORT`), so setting it only adds a second copy of the
address to keep in step.

**Settings saved in the admin UI beat this file.** The service keeps them in `settings.json` in
its data directory and gives them precedence over environment variables. So if the address in
the UI's Settings was ever saved, re-rendering the compose file with a new `SERVER_URL` changes
nothing: change it in Settings too, or check `settings.json`, before concluding the new address
did not take. The same file travels with the data directory, so a service set up by copying
another install (a cloned container, a restored backup) keeps advertising the address it was
copied from. Its BMX registry then sends every speaker there for radio, while the speakers
themselves look correctly migrated. After any such copy, and after every address change, run:

```bash
uv run scripts/soundtouch_service.py health --service http://192.0.2.10:8000
```

Run right after `docker compose up` or a restart, it keeps asking for up to 30 seconds while the
connection is refused (the service is still starting; `--wait` changes the time, `--wait 0` asks
once); any other failure is answered at once. It exits 1 and names `settings.json` when the
registry advertises another address. Give it the
address the SPEAKERS use: run with `127.0.0.1` or `localhost` it reports the registry as `unjudged`
and still exits 0, because a loopback address says nothing about which host the speakers should be
sent to. After
correcting it, reboot every speaker: a speaker reads the registry when it starts, so until then it
keeps using the old address even though `health` already says ok.

**Which networking mode depends on the operating system, and getting it wrong is the commonest way
this setup disappoints.** Automatic discovery is SSDP and mDNS, which are multicast, and Docker's
bridge does not forward multicast into a container.

| Host                          | Mode                       | What it means                                                                                    |
|-------------------------------|----------------------------|--------------------------------------------------------------------------------------------------|
| Linux (Pi, NAS, server, LXC)  | `--network host` (default) | The service finds the speakers by itself                                                         |
| Docker Desktop, Windows/macOS | `--network ports`          | Host networking does not behave the same way there; publish the ports and add each speaker by IP |

On a bridge the service still works. It answers, it serves the account, it migrates and it plays.
What it cannot do is find the speakers on its own, so they are added by address instead:

```bash
uv run scripts/soundtouch_service.py render --host <service-host> --network ports --out docker-compose.yml
# add a speaker by IP, once per speaker
curl -X POST "http://<service-host>:8000/api/setup/devices" \
     -H 'Content-Type: application/json' -d '{"ip":"<speaker-ip>"}'
```

The address goes in a JSON body; without one the call answers 400. The service contacts the
speaker right away to read what it is, so a speaker that is off or unreachable answers 502 rather
than being added blind. The admin UI's "add by IP" field does the same call.

**Never mix the two.** A `ports:` block alongside `network_mode: host` is invalid, Docker only
warns, and the leftover block reads as though it applies.

**`SERVER_URL` must not be `localhost` or `127.0.0.1`.** It is the address the SPEAKERS are told to
call back to. Pointing it at loopback tells every speaker to call itself. So every script that
WRITES the service address refuses a loopback, unspecified or multicast host with exit 2, by one
rule: the service script's `render --host`, onboard's `migrate` and `enable-ssh`, and the presets
script's `restore --absolute`. Commands that only read (`health`, `find`, onboard's `state`) still take
`127.0.0.1`, as the machine they run on sees the service.

**Change `MGMT_PASSWORD`.** The default that ships is published in upstream's own documentation, so
leaving it means anyone who can reach the machine can drive the Management API (`/api/mgmt/*`,
which always asks for these credentials), and the admin area gate described below cannot be
switched on at all. `render` warns when it is left alone; `--mgmt-password` sets it.

**Pinning a version: the image tag carries no `v`.** Releases and git tags are `v0.122.1`; the image
on ghcr is `0.122.1`. A pin to `v0.122.1` cannot be resolved, and because the running container is
unaffected, that only surfaces at the next restart. Check a pin before relying on it:
`docker pull ghcr.io/gesellix/bose-soundtouch:<version>`. Let `render` write the pin:
`--version 0.122.1`, never `--version v0.122.1`.

Put the file in a directory of the owner's choosing. Any path works; `/opt/soundtouch` is only a
convention. The data directory is a separate choice: the file mounts `/opt/soundtouch/data` unless
`render` is given `--data-dir <path>`, wherever the file itself lives. Create it first, then render
the file into it:

```bash
mkdir -p /opt/soundtouch/data && cd /opt/soundtouch
uv run <skill>/scripts/soundtouch_service.py render --host <service-host> --out docker-compose.yml
```

Then start it and confirm it answers:

```bash
docker compose up -d
curl -s -o /dev/null -w '%{http_code}\n' http://<service-host>:8000/health
```

A `200` means the service is up. If `docker compose` reports a permission error on Linux, the owner
is not yet in the `docker` group: either log out and back in, or use `sudo docker compose` for now.
Do not leave them guessing which.

The admin interface is at `http://<service-host>:8000/admin`, and its health tab is the first place
to look when something is wrong later, not the last. It does not only report: its QuickFixes act,
including one that pushes the service's stored presets back onto a speaker without a reboot.

The `/api/setup/*` calls in this skill are open by default, whatever `MGMT_PASSWORD` is set to.
They sit behind the Management API login only when the admin area gate is switched on: Settings
(`admin_area_auth` set to `enabled`). The service refuses to switch it on while the credentials are
still the published default (`admin` / `change_me!`), so change `MGMT_PASSWORD` (`render
--mgmt-password`) and `MGMT_USERNAME` (`render` has no flag for it; edit the line in the rendered
file) first. Once it is on, every call here needs `-u <user>:<password>`, and without it
answers 401 without explaining why.

## Phase 5: finding the speakers

The service discovers them by itself. Check what it found:

```bash
curl -s http://<service-host>:8000/api/setup/devices
```

Each speaker's `device_id` is its Ethernet MAC in upper case with no separators.

**If a speaker is missing, it is usually not broken.** In order:

1. Ask the owner to press a button on the speaker, or start something playing on it. A speaker
   idling in power-save answers when it is polled, and pressing a button is the simplest way to make
   that happen. This is harmless and resolves most cases.
2. Confirm the speaker is on the same network as the service, not a guest network and not a
   different subnet. Multicast does not cross subnets, so a speaker on the other side of a router is
   invisible to discovery even though it is perfectly healthy.
3. Check from a machine on the same network segment as the speaker. A machine that cannot see it
   proves nothing about the speaker until you know that machine can see the rest of the network.

A speaker that has not been seen recently also has no entry in the router's address table. That is
not evidence it is unreachable, only that it has not spoken lately.
