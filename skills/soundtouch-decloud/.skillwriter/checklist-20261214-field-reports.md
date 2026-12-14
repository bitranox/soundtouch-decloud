# skill-writer checklist - soundtouch-decloud (four field reports, 1.13.2)

- [x] Change A: migration.md "Reboot, then wait" adds a `/now_playing` read after an ok
      `reboot --confirm`, with the POWER press gated on a `SETUP` / `EVENT_IN_WRONG_STATE` reading.
      troubleshooting.md no longer says a migration is not involved in the stuck-in-setup state.
- [x] Change B: migration.md gains "Moving the service to a new address" (carry the data
      directory, fix `server_url` and `https_server_url`, rewrite `catalog.json` and every
      `Recents.xml`, each speaker's `/recents`, third-party stores, the sweep). service-setup.md,
      the troubleshooting row for an address change and a SKILL.md common-mistakes row point at it.
- [x] Change C: troubleshooting.md gains a symptom row and "Shows the station, plays nothing"
      (the speaker's own log over SSH, `logread`, the two grep patterns, the 40003/40030 case).
- [x] Change D: presets.md gains "Emptying one button" (player control, the DELETE call, its
      account-wide reach, template upkeep, the `stored-presets` ambiguity). SKILL.md's intro says
      never to send the owner to the Bose app; its routing table names the new topics.
- [x] Receipt held by the coordinator; the editing agent loaded the skill through the Skill tool
      before the first edit.
- [x] Premises checked against code and upstream source:
  - A: `soundtouch_onboard.py` `_cmd_reboot` reads `/sources` and `/volume` only, `state` reads
    getpdo and `/sources`, `soundtouch_find.py` never reads `/now_playing`; so no shipped command
    sees the stuck state after a reboot. `_wake` presses POWER to leave standby, the basis for
    "POWER switches the speaker between on and standby". Recurrence after a migration reboot is
    inherited from the field report (measured on site, one of six speakers).
  - B: false premise found and fixed. The report's `grep -rlI` skips binary files, so it cannot
    find "a binary database included". The shipped sweep drops `-I`, adds `-w` (so the address
    does not match a longer one) and excludes the service's `interactions/` record. Upstream
    v0.142.0 puts `catalog.json` at the data directory's top (`pkg/service/datastore/catalog.go`),
    not under `accounts/<id>/devices/<mac>/` as the report implied; `Recents.xml` is per device
    (`constants.RecentsFile`, `AccountDeviceDir`). The hit counts are inherited from the report.
  - C: soundtouch-zonemaster's public CHANGELOG, entry 0.6.4, records the 40003-told /
    40030-dialled case and the second listener. `logread`, the missing `/var/log/messages` and
    the speaker's BusyBox `sed` without `-E` are inherited from the report.
  - D: upstream v0.142.0 (`94b8072`): `r.Delete("/preset/{slot}", app.HandleRemovePreset)` under
    `/api/control/devices/{id}` (keyed by the address the speaker was reached at), the success body
    `Cleared preset %d` via `sendControlResponse`, the write going to the speaker "the path preset
    sharing hangs off"; `HandleStoredPresets` sets `available` true whenever a datastore is behind
    it, and `readPresetsNoLock` returns an empty list for a missing or 0-byte `Presets.xml`. The
    player labels are "Empty this slot" and "Empty it" (`CatalogPicker.js`); the player is served
    at `/app`. The 30-second account-wide reach on six speakers is inherited from the report.
- [x] Every command the change adds was executed before the GREEN probes, against fakes:
  - The `python3 -` rewrite, extracted verbatim from migration.md with `<data-dir>` substituted,
    run on a planted tree: rewrote `catalog.json` and one `Recents.xml` (one hit each, `.bak`
    written, an XML declaration and `&amp;` kept), skipped a 0-byte `Recents.xml`; on a malformed
    file it raised `ParseError`, exit 1, and wrote nothing.
  - The sweep line, verbatim minus `sudo` and rooted at the planted tree: listed only the planted
    binary database after the rewrite; the same tree with `-I` omitted that database, and without
    `-w` it also listed a file holding only the longer address. The `/recents` count line returned
    1 for one matching and one longer address.
  - The `ssh ... "logread | grep -e ... -e ..."` line, verbatim with the address substituted, run
    through a stand-in `ssh` that executes the remote command under BusyBox `sh` with a sample
    log: printed exactly the two matching lines, exit 0.
- [x] RED (pre-edit text, headless, opus and haiku, 4 questions = 8 cells): A - neither tier read
      `/now_playing` after the reboot. B - both said the text has nothing for the zone master or
      home automation, no command to prove nothing names the old address, and nothing on the
      service's catalog or recents. C - both named no way to find the refused host and port; opus
      flagged zone masters as uncovered. D - both found no call to empty a button (opus: "the
      skill gives no tool or call that empties a preset button").
- [x] GREEN round 1 (edited text, same 8 cells): A - both read `/now_playing` and quoted the gated
      POWER rule. B - both ran the data-directory rewrite, the recents note, the third-party stores
      and the verbatim sweep. C - both ran the verbatim `logread` line and named the 40003/40030
      comparison. D - both used the DELETE call and warned of the account-wide reach before the yes.
- [x] GREEN diffed against RED both ways: every RED check (state, find, health, relativize,
      settings.json, backup) is still present. GREEN-C opus dropped the clock check RED listed;
      accounted: this symptom has its own row now, and the new section's fallback ("go on with the
      other rows of the table above") leads back to the clock row.
- [x] Quote-back (opus and haiku, 9 questions = 2 cells): every quote is verbatim in the final text
      and absent from the pre-edit text (control), checked by script after whitespace
      normalisation. No NONE.
- [x] Re-probes after each fix round on the touched questions: round 2 (B, C, D; 6 cells), round 3
      (B, C, D; 6 cells), round 4 (B; 2 cells). Round 4 found no new undecided gap.
- [x] Tiers opus and haiku throughout; 8 RED cells and 24 GREEN-side cells (8 + 6 + 2 + 6 + 2).
- [x] Width and fence check over the added lines of every touched Markdown file printed nothing
      (prose 100 columns; code lines follow the file's existing code lines); no non-ASCII added.
- [x] The paragraph after each insertion point was read: SKILL.md's "walks an owner through that"
      would have bound to the new sentence and now reads "getting radio and presets back".
- [x] Skill gaps triaged:
  - Closed in text: server_url only vs both fields (migration.md now names both); a port-less
    rewrite spelling would also rewrite a longer address (the text now ends the spelling at the
    port or `/`); `.bak` copies left behind (delete once the service works); hosts other than
    the service machine and a host-name spelling (the sweep sentence covers both); what to
    compare the log lines with (the zone master's SetURL) and a refused advertised port; an empty
    log (read it before any reboot; neither line means no refused connect); where the player is
    and the backup before an empty; template upkeep after an empty; whether a speaker holding
    another station is spared (stated as not measured); carrying the data directory vs the
    common-mistakes row on copying it (the move section names that row and its fix).
  - Declined, covered elsewhere: the POWER key commands and the read after the release are in
    troubleshooting.md, "It answers, and refuses every source", which migration.md points to.
  - Declined, out of scope: configuring a third-party zone master or home-automation system,
    reading its log, and a port test against it; that software owns those steps.
  - Declined, not measured: what an emptied button looks like in `/presets`, a log line's full
    format, whether a speaker's `/recents` refreshes after a reboot (the text says so).
  - Declined with evidence: `https_server_url` vs "derives the HTTPS address": both hold; the
    environment derives it from `SERVER_URL`, while a saved `settings.json` stores
    `server_url` and `https_server_url` separately (upstream `pkg/service/datastore/datastore.go`
    3077-3078).
- [x] Every address, MAC and path added is a reserved documentation value or a placeholder
      (192.0.2.0/24, 198.51.100.0/24, `<speaker-ip>`, `<data-dir>`); no room, speaker or host name.
- [x] Gates: `uv run --no-project --with pytest python -m pytest -q -rs` 637 passed, rc 0;
      `python3 scripts/check_repo.py` all checks passed, rc 0; pyright strict 0 errors, rc 0.
- Decisions: none - this skill keeps no decision ledger; the edit adds measured facts and moves no recorded rule
