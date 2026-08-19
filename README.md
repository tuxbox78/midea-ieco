# midea-ieco

> 🇩🇪 **Deutsch:** Die vollständige deutsche Anleitung findest du hier: [README_german.md](README_german.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE) ![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg) ![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-informational.svg)

**Keep iECO reliably enabled on your Midea PortaSplit — automatically, locally, without the app.**

Small, reliable command-line tools for local control of the **iECO mode** (and general power/status) of Midea air conditioners, including the Midea PortaSplit and compatible models from Comfee, Toshiba, Carrier, Klimaire, and others. They avoid relying on an unstable cloud connection during normal operation.

`msmart-ng` controls iECO directly over the local network. The per-device token and key it needs are fetched locally with `midea-local` and stored in `devices.json` — **no Midea Cloud password is ever required**, because those tokens are bound to the device, not to your account (see *[Retrieve token/key pairs](#3-retrieve-tokenkey-pairs)* below).

**What it does**

- Re-enables **iECO** automatically whenever a unit has dropped out of it — typically after a manual power cycle
- Runs entirely on your **local network** (no cloud dependency in normal operation), triggered by cron, Siri Shortcuts, or Homebridge
- **Never changes your target temperature** — it only ensures iECO is active at the setpoint you already chose

> ℹ️ **ECO ≠ iECO.** The remote's ECO button (fixed 24 °C) and app-only iECO (your own setpoint, adaptive) are *different* modes. This project is about **iECO** — see [Background: ECO vs. iECO](#background-eco-vs-ieco) for the full distinction.

## Compatibility & requirements

- **Air conditioners:** Midea PortaSplit and iECO-capable Midea rebrands (Comfee, Toshiba, Carrier, Klimaire, …), already added to the **MSmartHome / Midea Smarthome** app and connected to Wi-Fi.
- **Operating mode:** the unit must be running in **Cool** or **Heat**. iECO is tied to the operating mode and is silently discarded in **Auto**, **Dry** and **Fan only** — by the unit itself, not by this tool. See [Which modes support iECO](#which-modes-support-ieco).
- **Where it runs:** a small, **always-on** computer on the same LAN as the unit — Raspberry Pi, home server, NAS, or Mac. **Python 3.11+** (current Raspberry Pi OS ships it). (Not the iPhone itself.)
- **Network:** the host must reach each unit on **TCP port 6444**, with no client/AP isolation on that segment. A **fixed IP** (DHCP reservation) is recommended but not required — you can always edit it later in `devices.json`. VLAN separation between IoT devices and computers is fine as long as routing and firewall rules permit that port; see [Network troubleshooting](#network-troubleshooting).
- **Midea app (one-time only):** each unit must already be set up and online in the **MSmartHome / Midea Smarthome** app — that is how it joins your Wi-Fi. Afterwards the app is not needed, and **these scripts never ask for your Midea account or password**: device tokens are fetched locally (see *[Retrieve token/key pairs](#3-retrieve-tokenkey-pairs)*).

## Scope & alternatives

This tool does **one thing well**: keep iECO (and basic power/status) set on your units, from cron or a shortcut, **without Home Assistant or any always-running smart-home server software**. That is its entire purpose.

If you want full climate control (temperature, mode, fan, dashboards, rich automations), or you **already run Home Assistant**, use a Home Assistant integration instead. Note that the two common ones differ on exactly the point this project is about:

- [`midea-ac-py`](https://github.com/mill1000/midea-ac-py) is built on `msmart-ng` — the same library this project uses for control — and **does expose iECO**, listed among its advanced controls.
- [`midea_ac_lan`](https://github.com/wuwentao/midea_ac_lan) offers a wide range of controls but **cannot set iECO**. It is built on `midea-local`, which has no iECO property at all (verified against 6.6.1 and 6.11.0 in July 2026); the `eco` preset it does offer is the plain, fixed-24 °C ECO mode described above — an easy mix-up, and one this documentation got wrong itself until a user pointed it out.

Either way, an integration only gives you the *control*. Re-enabling iECO after it was lost — typically a power cycle outside the app — still needs an automation on top. This project is for the narrower case: "I have a Raspberry Pi / Mac / small server, I don't want Home Assistant, and I just want iECO to stay on."

## Quick install (one-liner)

The fastest way to get started is the automated installer. It works on Debian/Ubuntu/Raspberry Pi OS, Fedora/RHEL, Arch Linux, Alpine, openSUSE, and macOS (with Homebrew):

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/tuxbox78/midea-ieco/main/install.sh)"
```

By default, the installer places all program files in `/opt/local/midea-ieco` and a small wrapper command called `midea-ieco` in `/opt/local/bin`. Both locations are configurable — either by editing the `DEFAULT_INSTALL_DIR` / `DEFAULT_BIN_DIR` variables at the top of `install.sh` (useful if you downloaded the script manually), or via environment variables without editing anything:

```bash
MIDEA_IECO_DIR=/your/custom/path MIDEA_IECO_BIN_DIR=/your/custom/bin \
  bash -c "$(curl -fsSL https://raw.githubusercontent.com/tuxbox78/midea-ieco/main/install.sh)"
```

The installer, its update mode, the whole onboarding **and both command-line tools at runtime** are **bilingual (English/German)** — including `--help` and every status and error message. The language follows your locale automatically — English by default, German on a `de_*` locale (`LANG` / `LC_ALL` / `LC_MESSAGES`). Force it explicitly with the `MIDEA_IECO_LANG` environment variable (`en` or `de`), which is handy for the one-liner:

```bash
MIDEA_IECO_LANG=de \
  bash -c "$(curl -fsSL https://raw.githubusercontent.com/tuxbox78/midea-ieco/main/install.sh)"
```

A downloaded script also accepts a `--lang en|de` flag (e.g. `install.sh --lang de`).

If the install directory doesn't exist yet, the installer creates it and hands ownership to you (using `sudo` only if its parent isn't writable). It never takes over a directory that already exists: if the install directory is present but not writable, it stops and shows your options (choose another path via `MIDEA_IECO_DIR`, fix the permissions yourself, or remove it). The small `midea-ieco` wrapper is placed into the bin directory with a single `sudo install` step when that directory is root-owned (e.g. MacPorts' `/opt/local/bin`), without changing the directory's ownership.

> **Before you begin:** Make sure each unit is already added to the **MSmartHome / Midea Smarthome** app and connected to Wi-Fi. The installer needs **no Midea account or password** — it discovers your devices on the local network and fetches their tokens directly.

The installer will:

1. Detect your OS and package manager, and install missing prerequisites (`python3`, `python3-venv`, `git`/`curl`)
2. Create a Python virtual environment and install `msmart-ng` and `midea-local`
3. Discover your devices on the local network (a UDP broadcast — no cloud login)
4. Let you confirm the discovered IP/device-id per unit and just give each a name (or enter everything by hand) to build `devices.json`
5. Retrieve token/key pairs and store them securely (`chmod 600`)
6. Create the `midea-ieco`, `midea-ieco-update`, and `midea-ieco-refresh-tokens` wrapper commands, offer to add the bin directory to your `PATH`, and offer an optional test run and cron job setup

### Manual installation (alternative)

If you prefer to install everything yourself instead of using `install.sh`:

```bash
# 1. Clone or download the repository
git clone https://github.com/tuxbox78/midea-ieco.git
cd midea-ieco

# 2. Create a Python virtual environment and install dependencies
# (required on Debian/Ubuntu/Raspberry Pi OS – do NOT use pip directly as root)
sudo apt-get install -y python3-venv   # only needed once if python3-venv is missing
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 3. Discover your devices on the local network and note each IP and device id
#    (a local UDP broadcast — no cloud login):
python3 -c "from midealocal.discover import discover; [print(d.get('ip_address'), d.get('device_id')) for d in (discover() or {}).values()]"

# 4. Assign fixed IP addresses to your air conditioners in your router
#    (DHCP reservation by MAC address) so that the configuration stays stable.
#    Not required — you can edit the IP later directly in devices.json.

# 5. Create devices.json from the template, then edit it (see "One-time setup" below)
cp devices.example.json devices.json

# 6. Retrieve token/key pairs for all devices (no Midea account or password needed)
python3 midea_refresh_tokens.py --all

# 7. Test: enable iECO on one device (the unit must be reachable on the network)
python3 midea_ieco_ensure.py LivingRoom

# The SSH/Shortcuts wrapper midea_ieco_ensure.sh ships executable; the cron
# examples below call the venv Python directly and do not need it. If your
# download method dropped the executable bit, restore it with:
chmod +x midea_ieco_ensure.sh
```

## One-time setup (manual path details)

### 1. Find device IDs and IP addresses

```bash
python3 -c "from midealocal.discover import discover; [print(d.get('ip_address'), d.get('device_id')) for d in (discover() or {}).values()]"
```

This is a local UDP broadcast — no cloud login. Record the device ID and IP address for every device.

### 2. Create `devices.json`

```json
{
  "devices": [
    {
      "name": "LivingRoom",
      "ip": "192.168.0.186",
      "port": 6444,
      "id": 888888888888881,
      "token": "",
      "key": ""
    },
    {
      "name": "Bedroom",
      "ip": "192.168.0.185",
      "port": 6444,
      "id": 888888888888882,
      "token": "",
      "key": ""
    }
  ]
}
```

The token and key may initially be empty; `midea_refresh_tokens.py` retrieves them in the next step.

### 3. Retrieve token/key pairs

```bash
python3 midea_refresh_tokens.py --all
```

The script runs `python3 -m midealocal.cli discover --debug`, extracts the token and key from its output, **verifies each candidate against the actual device**, and writes the working one back to `devices.json` (atomically, at `chmod 600`). **No Midea account or password is involved.**

> **Where do the token and key come from — and why no Midea password?** They are bound to the **device** (its UDP id), not to a cloud account, and any authenticated cloud session may request them for any device. Today only the **NetHome Plus** cloud API still issues them: Midea has server-side-disabled the `getToken` endpoint on the MSmartHome and Meiju clouds (they answer `errorCode 3004 "value is illegal"` — verified against a real unit in July 2026), and your MSmartHome account does not even exist on the NetHome Plus cloud. So `midea-local` — exactly like `msmart-ng` — signs in with its **built-in** helper account, and this project passes **no credentials at all**. The real safeguard is elsewhere: every candidate is verified against the device before it is stored, and an existing value is overwritten only on success — so if Midea ever disables this last API too, your last known-good tokens stay in place and local control keeps working. (The mechanism is identical in `midea-local` 6.6.1 and 6.10.0; verified against the pinned 6.6.1.)

You can also add a new device directly by name and IP address:

```bash
python3 midea_refresh_tokens.py --name Kitchen --host 192.168.0.190
```

The same command also **updates the stored IP** of a device that already exists under that name: the new address is used for this refresh and kept only if it succeeds, so a mistyped, unreachable IP never replaces a working one. (With `--all`, or when two devices share a name, `--host` cannot be assigned unambiguously and is not applied.)

## Updating

To update an existing installation to the latest version:

```bash
midea-ieco-update
```

This refreshes the **code, the pinned dependencies, and the wrapper commands**, and does **not** touch your `devices.json` or cron jobs. It works whether the installer set things up via `git` or a ZIP download. The command is created automatically during installation, next to `midea-ieco` in the bin directory (so it is on your `PATH` if that directory is). If a `credentials.json` left over from 0.1.x is still on disk, the updater reminds you it is now unused and can be removed.

Under the hood it re-runs the installer in a dedicated update mode (`install.sh --update`): no onboarding questions, no reconfiguration. It fetches the new files first and then re-executes the freshly fetched script, so the running updater is never the file being overwritten. Afterwards it prints the version change and points to [`CHANGELOG.md`](CHANGELOG.md).

**Re-running the installer is safe, too.** If you run `install.sh` again on a configured system, it detects the existing `devices.json`, skips onboarding, refreshes code/dependencies/wrappers, and exits — it will not overwrite your device configuration. To deliberately redo device setup, run `install.sh --reconfigure`. Your existing `devices.json` is backed up to `devices.json.bak` first, and existing token/key values are carried over per device — so even if the subsequent cloud refresh fails, your working credentials are never lost (and a credential-less `devices.json` will never overwrite a token-bearing backup).

> **Note:** If you rely on `git`-based updates, don't edit `install.sh` (or other tracked files) in place — local modifications make the fast-forward `git pull` skip, and the updater will tell you and continue with the existing files. Use the `MIDEA_IECO_DIR` / `MIDEA_IECO_BIN_DIR` environment variables instead of editing the script.

## Daily use

### See what's configured

Run `midea-ieco` with no argument, or with `list`, for an instant offline overview — what the tool does, where its config lives, which devices are configured (name, IP and port only, **never** token or key), and the most common commands:

```bash
midea-ieco
midea-ieco list
```

It never contacts a device, so it responds immediately even when nothing is reachable. Without the bin directory on your `PATH`, use `venv/bin/python3 midea_ieco_ensure.py list`.

### Ensure iECO is enabled (powers on if necessary)

```bash
python3 midea_ieco_ensure.py LivingRoom
python3 midea_ieco_ensure.py all
```

This does **not** change your target temperature. It only ensures iECO is active at whatever temperature the unit is already set to.

### Only re-enable iECO when the unit is already on

This is recommended for cron:

```bash
python3 midea_ieco_ensure.py all --only-if-on
```

With `--only-if-on`, the script never turns on a unit. A unit that is off is left untouched; iECO is enabled when a unit is on and needs it. This makes frequent cron runs safe without starting an air conditioner that was intentionally switched off.

### Leave a deliberately chosen silent/mute mode alone

Some units (e.g. the Midea PortaSplit) offer an outdoor **silent / "Mute"** mode. On the unit itself, that mode and iECO are mutually exclusive: enabling one drops the other. So if you switch a running unit to silent mode on purpose, the tool would normally re-enable iECO on the next cron run and thereby cancel your silent mode.

To prevent that, the tool leaves iECO **untouched** whenever a *running* unit reports its silent mode as active — it only restores iECO that was lost *unintentionally* (e.g. after a power cycle), never a setting you chose on purpose. A unit that does not report the capability, or that is switched off, is handled exactly as before.

If you would rather force iECO regardless of silent mode, pass `--ignore-out-silent`:

```bash
python3 midea_ieco_ensure.py all --ignore-out-silent
```

### Refresh token/key values

If a device reports `Connection reset`, a timeout, or a token/key problem:

```bash
midea-ieco-refresh-tokens --name LivingRoom
midea-ieco-refresh-tokens --all
```

This wrapper command is installed next to `midea-ieco`; without the bin directory on your `PATH`, the equivalent is `venv/bin/python3 midea_refresh_tokens.py --all`. It needs **no Midea account or password**.

In practice, device tokens often remain valid for a long time. Refresh them when a unit is re-paired or reconnected to the network, or whenever local authentication starts failing. Your Midea account password is irrelevant here — it is never used.

## Cron automation

If you didn't use `install.sh`'s automatic cron setup, edit your crontab with `crontab -e`:

```cron
# Every 20 minutes: re-enable iECO without turning units on
*/20 * * * * cd /opt/local/midea-ieco && venv/bin/python3 midea_ieco_ensure.py all --only-if-on >> ieco.log 2>&1

# Every Sunday at 03:00: refresh device tokens as a precaution
0 3 * * 0 cd /opt/local/midea-ieco && venv/bin/python3 midea_refresh_tokens.py --all >> refresh.log 2>&1
```

Remember log rotation, for example with `logrotate` or simply:

```cron
0 0 1 * * truncate -s 0 /opt/local/midea-ieco/ieco.log /opt/local/midea-ieco/refresh.log
```

### Catching up a missed token refresh

The weekly line above only helps if the machine is running at that moment. A host that is switched off on Sunday at 03:00 skips the refresh **silently** — and expired tokens are the most common way this tool stops working. One more line closes that gap:

```cron
# At every start: refresh tokens, but only if the weekly run was actually missed
@reboot sleep 120 && cd /opt/local/midea-ieco && venv/bin/python3 midea_refresh_tokens.py --all --only-if-due >> refresh.log 2>&1
```

`--only-if-due` is what makes this safe to run at every start. The tool keeps a small file `refresh_state.json` next to `devices.json` and refreshes only when the last **complete** refresh is at least 6 days old *and* the last attempt at least 24 hours old. Otherwise it prints one line and exits 0 without contacting a single device:

```text
Token refresh is not due yet - nothing done (last full refresh: 2026-07-26T03:00:11Z, last attempt: 2026-07-26T03:00:04Z).
```

Both guards are needed. `@reboot` means "the cron daemon started", not "the system booted" — a package upgrade of cron triggers it as well — so without the second guard a machine that restarts often would run a full refresh against your units every single time. The `sleep 120` gives the network a moment to come up; it is a grace period, not a wait-for-network, and if the run fails anyway the weekly line stays the backstop.

Every `--all` run keeps that file up to date, including the weekly one and the one the installer performs during setup — so on a working installation the catch-up finds nothing to do and stays quiet.

> **On a new installation the installer writes this line for you** — it offers all four lines together. An installation that already carries the `# midea-ieco-managed` marker is left untouched on principle, so an *existing* setup does not get the line automatically; add it by hand from the block above. `--only-if-due` requires `--all` — combined with `--name` it exits with a usage error, because the recorded state is a statement about all devices, not about a single one.

### What the installer says about an existing crontab

When `install.sh` runs on a machine that is already set up — most often a plain
re-run of the `curl … | bash` one-liner — it reads your crontab and may print one of
the notices below. **None of the three notices changes anything** — they only print
lines for you to copy.

That is a statement about the notices, not about the installer as a whole. If your
crontab already carries the `# midea-ieco-managed` marker, nothing is written to it
at all. If it does **not** carry the marker and you answer *yes* to the cron
question, the installer appends its four lines to whatever your crontab already
contains. It appends rather than replaces, and it refuses to write when reading the
crontab twice gave different results — but it does write. A crontab you care about
is worth a `crontab -l > crontab.backup` beforehand.

- **"at least one job is not active"** — your crontab carries the
  `# midea-ieco-managed` marker, so the installer counts it as already set up and
  writes nothing. But one of the two jobs has since been deleted or commented out,
  which means that part of the product silently does not run at all. The missing line
  is printed ready to paste. A job that runs through `midea_ieco_ensure.sh` or through
  the `midea-ieco` / `midea-ieco-refresh-tokens` commands counts as active — you are
  not being asked to add a second one. Two shapes can still fool it: a job started
  from a line *without* our marker, and one invoked under a name the check cannot
  know (a personal wrapper, a shell variable, a command substitution). Both make it
  report a job that is in fact running, so check `crontab -l` before pasting —
  adding a second line means two connections every 20 minutes to a unit that
  tolerates one. The `@reboot` catch-up line is deliberately **not** counted among
  the expected jobs: it is an addition rather than a replacement, and demanding it
  would report a missing job to every installation that predates it.
- **"reading the current crontab returned different results twice in a row"** — this
  appears only if you answer *yes* to the cron question, which the plain re-run
  described above never gets to ask: it stops before that point. You will see this
  one during first-time setup, or with `--reconfigure`. `crontab -l` reports "there
  is no crontab" and "I could not read it" in exactly the same way, and mistaking the
  second for the first would mean replacing your crontab with our four lines. The
  installer therefore reads it twice and, if the two results disagree, writes nothing
  and asks you to add the lines by hand.
- **"your existing cron jobs do not set `MIDEA_IECO_LANG`"** — the jobs predate the
  language pass-through and log in English, because cron runs without a locale. The
  corrected lines are printed; whether to adopt them is your call.

## Logs

The cron jobs are the only thing that writes log files. `midea_ieco_ensure.py` and `midea_refresh_tokens.py` just print to standard output/error; the cron lines above redirect that into files with `>> …log 2>&1`. **Run either script manually (or over SSH/Siri) and nothing is written to a file** — the output goes to your terminal instead. If you never set up cron, no log files exist.

### Which files, and where

| File | Written by | Contains |
|---|---|---|
| `ieco.log` | the every-20-minutes `midea_ieco_ensure.py all --only-if-on` job | one block per run: each unit's before/after state and the overall result |
| `refresh.log` | the weekly `midea_refresh_tokens.py --all` job | one block per run: token retrieval and verification per unit |

Both live in your install directory — by default `/opt/local/midea-ieco/`, or wherever `MIDEA_IECO_DIR` points. Both are git-ignored (`*.log`), so they are never committed.

To capture a **manual** run the same way, redirect it yourself:

```bash
cd /opt/local/midea-ieco
venv/bin/python3 midea_ieco_ensure.py all --only-if-on >> ieco.log 2>&1
```

### What a run looks like

A healthy `ieco.log` block — the living-room unit was on with iECO off (so it gets enabled); the bedroom was off and is left untouched:

```text
[Wohnzimmer] Status vor Aktion: power=True, mode=COOL (2), ieco=False, eco=False
[Wohnzimmer] Status nach Aktion: power=True, mode=COOL (2), ieco=True, eco=False
[Wohnzimmer] OK: iECO ist aktiv (vom Geraet bestaetigt).
[Schlafzimmer] --only-if-on aktiv und Geraet ist aus. Keine Aktion, keine weiteren Abfragen.
Gesamtergebnis: OK.
```

A unit running in a mode that cannot carry iECO is reported plainly and left alone — with `--only-if-on` this is not an error (see [Which modes support iECO](#which-modes-support-ieco)):

```text
[Buero] Betriebsmodus AUTO (1) unterstuetzt kein iECO (nur COOL oder HEAT).
[Buero] --only-if-on aktiv: keine Aktion, kein Fehler.
```

> **Which language your logs are in.** Both tools are bilingual and default to
> **English**; German appears only when `MIDEA_IECO_LANG=de` is set (or the locale
> is `de_*`). The installer writes the language it resolved at setup time into the
> cron line, so your log files keep speaking that language. The samples above are
> from a German installation — an English one prints `Status before action`,
> `OK: iECO is active`, `Overall result: OK.` and, on failure, `ERROR`.
>
> The German phrases mean: *Status vor/nach Aktion* = state before/after the action ·
> *OK: iECO ist aktiv* = iECO confirmed on · *Geraet ist aus* = unit is off, skipped ·
> *Bereits im gewuenschten Zustand* = already correct, nothing to do ·
> *Betriebsmodus … unterstuetzt kein iECO* = wrong operating mode, skipped ·
> *Gesamtergebnis: OK.* = the whole run succeeded. A line containing **FEHLER**
> (German) or **ERROR** (English) is a failure for that unit.

Because the cron lines use `2>&1`, warnings from the underlying `msmart-ng` library land in the same file. Logs contain device names, IP addresses, and power/iECO state; your device tokens and keys live in the `chmod 600` `devices.json`, and the tools do not print them. In every message that goes through either tool's message catalogue, each inserted value has its runs of 32 or more hex characters replaced by a marker such as `[hex:128]`. That is not a formality: the raw cloud reply quoted after a failed token refresh contains the cloud's token list, and `msmart-ng` raises errors that embed raw packet dumps (`Packet is too short: <hex>`).

The catalogue is not the only way into that file, so two further guards close two more channels: library output written through Python's `logging` goes through a redacting log handler, and a traceback from an unhandled or chained exception goes through a redacting `excepthook`. That matters in practice — checked against the pinned `msmart-ng` 2026.7.0, no `warning`/`error` record names a token or key, but four of them dump a raw receive buffer from the device connection — at `WARNING`, so active at the level the tools configure. At `INFO` the library logs the device's local key outright.

Two limits are worth knowing, because none of this is a guarantee about the whole file:

- The redaction matches *contiguous* hex. The same value split by spaces, grouped, or rendered as a Python byte string is not recognised. Widening the pattern is not possible without also hiding device ids and checksums, so this is documented rather than half-fixed.
- The log files are created with your normal umask — usually world-readable, unlike `devices.json`.

`tests/KNOWN_GAPS.md` (gap 11) lists the channels found so far, which guard covers each, and what is left — including routes no guard sees, such as `warnings.warn()` and a credential that was never hexadecimal.

### Reading and monitoring them

```bash
tail -n 40 /opt/local/midea-ieco/ieco.log     # last run (newest lines at the bottom)
tail -f  /opt/local/midea-ieco/ieco.log       # follow live
grep -nE 'FEHLER|ERROR' /opt/local/midea-ieco/*.log    # jump straight to problems
grep -E 'Gesamtergebnis|Overall result' /opt/local/midea-ieco/ieco.log | tail -n 5
```

> **No timestamps.** The scripts don't print the date/time, so entries are ordered only by append (newest last). To stamp each line, pipe through `ts` (from the `moreutils` package) — but note that cron treats `%` specially, so escape it as `\%`:
>
> ```cron
> */20 * * * * cd /opt/local/midea-ieco && venv/bin/python3 midea_ieco_ensure.py all --only-if-on 2>&1 | ts '\%Y-\%m-\%d \%H:\%M:\%S' >> ieco.log
> ```

### Keeping them from growing: rotation

With no rotation, `ieco.log` gains a block every 20 minutes and grows steadily. Two options:

- **Simple (shipped):** the optional monthly `truncate` cron job shown under [Cron automation](#cron-automation) empties both files on the 1st of each month. It keeps them tiny but keeps **no** history — right after it runs the files are empty, which is normal.
- **With history:** use `logrotate` instead (and then drop the `truncate` job). Create `/etc/logrotate.d/midea-ieco`:

  ```
  /opt/local/midea-ieco/*.log {
      weekly
      rotate 8
      compress
      missingok
      notifempty
      copytruncate
  }
  ```

  `copytruncate` matters here: the log is an appended-to file with no daemon to signal, so logrotate copies then truncates it in place instead of renaming it.

> **Permissions.** cron typically creates the logs world-readable (mode 0644, depending on the daemon's umask); the config files with secrets stay at 0600. The logs hold no secrets, but if you consider device names/IPs sensitive, run `chmod 600 /opt/local/midea-ieco/*.log` once — appending and `truncate` both preserve the mode, so it sticks.

## Siri and iOS Shortcuts

The simplest solution without additional server software is the native iOS Shortcuts action **Run Script over SSH**.

### Linux host requirements

- An OpenSSH server running and reachable on the local network or through a VPN
- A dedicated SSH key for the iPhone (recommended instead of password authentication)

### Setup

1. In Shortcuts on the iPhone, create a new shortcut and add **Run Script over SSH**.
2. Enter the host, username, and authentication method (SSH key recommended).
3. Use a command such as:

   ```bash
   /opt/local/bin/midea-ieco LivingRoom
   ```

   or, without the wrapper:

   ```bash
   cd /opt/local/midea-ieco && venv/bin/python3 midea_ieco_ensure.py LivingRoom
   ```

4. Name the shortcut, for example **Living room iECO**.
5. Call it with Siri, for example: *"Hey Siri, start living romm ieco."*

> **Tip for non-interactive SSH sessions:** Use `venv/bin/python3` directly rather than `source venv/bin/activate && python3`. It is more robust because non-interactive shells can handle `source` differently.

For all devices, use `all` in place of the device name. Add `--only-if-on` if Siri must not turn on an intentionally powered-off unit.

### Alternative: Homebridge and HomeKit

If you prefer regular switches, status display, scenes, and automations in Apple Home, use Homebridge with `homebridge-cmd4`. It can map arbitrary shell commands to on/off/status operations, such as `midea_ieco_ensure.py LivingRoom` for "on." This is more work than the SSH Shortcuts option but provides full HomeKit integration.

## Which modes support iECO

iECO is **tied to the operating mode**. The unit accepts the command in every mode but silently discards it in modes that do not carry iECO — and nothing on the display tells you.

Measured on a Midea PortaSplit (model `2060008E`) on 27 July 2026, stepping through all five modes on the remote:

| Operating mode | iECO |
|---|---|
| **Cool** (2) | ✅ works |
| **Heat** (4) | ✅ works |
| Auto (1) | ❌ discarded |
| Dry (3) | ❌ discarded |
| Fan only (5) | ❌ discarded |

This matches how `msmart-ng` decodes the iECO capability internally (`1,3,8 - Cool, 3,4,8 - Heat`): depending on the model, iECO is bound to Cool, to Heat, or to both — no other mode ever appears. On some units Heat may therefore not work either, but **no** unit supports Auto, Dry or Fan only.

**The practical consequence: if you run your unit in Auto, iECO is unavailable** — through this tool *and* through the Midea app. Switch to Cool (or Heat) to use it.

`midea_ieco_ensure.py` checks the mode before it does anything, so it no longer attempts a write that cannot succeed:

```text
[Buero] Betriebsmodus AUTO (1) unterstuetzt kein iECO (nur COOL oder HEAT).
```

With `--only-if-on` (the recommended cron job) this is deliberately **not** an error — a mode you chose on purpose is not a fault, and the run stays quiet. On an explicit call (`midea-ieco Buero`) it exits non-zero, because you asked for iECO and did not get it; nothing is switched in that case, not even the power state.

> **Measuring your own unit:** if your model behaves differently, `tools/probe_ieco_current_mode.py` checks whether iECO holds in the mode currently set. Set the mode on the remote, then run it once per mode. Results are welcome in an issue — they help widen this table beyond a single model.

## Network troubleshooting

If you see `No response from host` for every request, the most likely causes are:

- **Client isolation / AP isolation** active in your router for the WLAN the air conditioner is connected to — disable this for the relevant network segment
- **VLAN separation** between IoT devices and computers — ensure your server and both air conditioners are on the same VLAN, or create a firewall rule permitting TCP port 6444
- **IP address changed** — always assign fixed IP addresses (DHCP reservation by MAC address) in your router; if it did change, point the tool at the new address with `midea_refresh_tokens.py --name <device> --host <newIP>` (the stored IP is updated on a successful refresh), or edit `devices.json` manually
- **Device is in WLAN power-saving mode / sleep** — verify the device is reachable with `ping 192.168.x.x` and `nc -zv 192.168.x.x 6444`
- **Firewall on the server** blocking outgoing connections to port 6444 — check with `iptables -L` or `ufw status`

### When token verification fails

`midea_refresh_tokens.py` names the reason for every rejected candidate. It prints in **English by default**, and in German when your locale asks for it — set `MIDEA_IECO_LANG=de` (or `en`) to force a language, which is worth adding to your crontab since cron usually runs without a locale.

The distinction between these causes matters, because they have nothing to do with each other:

| Message | What it means | Where to look |
|---|---|---|
| *device actively rejected the token* | The unit is reachable and answered — it just refuses this token. Network and firewall are fine. | The token does not match this unit. Possible causes: firmware that handles local login differently, or a udpId variant the cloud lookup does not cover |
| *device answered, but the key does not decrypt its reply* | The handshake came back and the unit is the right one — only the key half of the pair does not belong to it | The clearest sign that the stored credentials are stale. Re-run the token retrieval |
| *device accepts the connection but does not answer* | TCP connects, but nothing comes back | Most often the single-connection limit below. Close the Midea app, wait a few minutes, retry |
| *no answer at all while connecting* | Nothing responded at that address | Wrong IP in `devices.json`, unit switched off, or a firewall dropping the packets — check with `ping <IP>` and `nc -zv <IP> 6444` |
| *no connection could be established* | Nothing reachable at that address and port at all | Wrong IP in `devices.json`, unit off the network, DNS/routing problem, or port 6444 closed |

The first two rows are both *answers*: the unit is there and talking. If **every** attempt ends that way, network and reachability are fine and the stored credentials simply do not belong to this unit — the tool says so and points at the token retrieval.

There is one more pattern worth knowing: **a Midea unit holds only a single local connection**, and after rapid repeated attempts it stops answering for a while — the Midea app on your phone occupies that same connection. If the unit answers the first candidates and then goes quiet for all the remaining ones, those later attempts were never meaningfully tested. The tool spaces its attempts out for exactly this reason and points the pattern out when it sees it — but only when the answers really did come first and nothing was answered afterwards; otherwise it stays silent rather than guessing. Wait a few minutes with the app closed before drawing conclusions.

## Known Midea app/firmware quirks

Some early PortaSplit units have been reported to **switch themselves on/off or change modes on their own**, traced to a Midea app/cloud bug rather than the hardware ([connect.de, in German](https://www.connect.de/news/midea-portasplit-probleme-stoerung-schaltet-sich-automatisch-ein-und-aus-app-fehler-loesung-3209868.html)). Midea's own suggested workaround is to **block the unit's Internet access at the router** — which is exactly the setup this project is built for: with the cloud cut off, local LAN control keeps working normally.

If you see unexpected on/off or mode changes, that is most likely this device-side issue, not `midea_ieco_ensure.py`: the script only ever toggles iECO (and, without `--only-if-on`, power), and it logs every action to `ieco.log` so you can confirm exactly what it did and did not do.

## FAQ

**Does this change my target temperature?**

No. It only ensures iECO is active at whatever setpoint the unit already has. It never writes a temperature.

**iECO won't switch on at all — what's wrong?**

Most likely the operating mode. iECO works only in **Cool** and **Heat**; in **Auto**, **Dry** and **Fan only** the unit discards the command without any indication — that is the unit's behaviour, not a limitation of this tool. Since version 0.3.0 the script names this explicitly instead of reporting a generic failure. See [Which modes support iECO](#which-modes-support-ieco).

**iECO was off again later — did something break?**

No, and this is exactly what the tool is for. What is well established is that iECO is lost when the unit is switched off and on **outside the app** — at the unit itself or with the IR remote. It does not come back on its own, and nothing on the display tells you. (Switching off and on *through the app* keeps it, which is why not everyone runs into this.) Whether iECO *additionally* ends by itself after roughly eight hours of undisturbed operation is **not confirmed** — see the note under [Background: ECO vs. iECO](#background-eco-vs-ieco). Either way it makes no difference here: the recommended cron job (`--only-if-on`, every 20 minutes) reads the real state from the unit and re-enables iECO only when it is actually off.

**Do I need a Raspberry Pi or a server?**

You need some computer that is on when you want the automation to run — a Raspberry Pi, NAS, home server, or an always-on Mac — on the same LAN as the AC. An iPhone alone cannot run cron; for Siri you run the script over SSH on such a host (see [Siri and iOS Shortcuts](#siri-and-ios-shortcuts)).

**Does it work when the Midea cloud is down?**

Yes. Normal operation is entirely local over your LAN. The cloud is only contacted to fetch or refresh device tokens (`midea_refresh_tokens.py`), never for day-to-day iECO control.

**Do I need my Midea account or password?**

No. Device tokens are fetched over the local network using `midea-local`'s built-in helper account — Midea only issues those tokens through one cloud API now, and it is not the MSmartHome one, so your MSmartHome login could not fetch them anyway. Tokens are bound to the device, not your account, so the installer never asks for a password and none is stored. You only need the MSmartHome app once, to get the unit onto Wi-Fi.

**Do I need Home Assistant?**

No — running without it is the point (see **Scope & alternatives** above). If you already use Home Assistant and want iECO there, pick [`midea-ac-py`](https://github.com/mill1000/midea-ac-py): it is built on the same `msmart-ng` library and exposes iECO as a control. `midea_ac_lan`, despite its wider feature set, cannot set iECO at all. In either case you still need an automation to re-enable iECO after a power cycle — which is what this tool does out of the box.

## Background: ECO vs. iECO

<details>
<summary><b>Why this project exists — the ECO/iECO distinction, energy savings, and why the app isn't enough</b></summary>

### ECO vs. iECO — two different, easily confused modes

Midea air conditioners like the PortaSplit have **two separate energy-saving modes** that are frequently mixed up, including in some earlier drafts of this document. It is important to distinguish them correctly:

| | **ECO** (button/remote) | **iECO** (app/cloud only) |
|---|---|---|
| Activation | Physical button on the unit or remote control | Only through the MSmartHome / Midea Smarthome app |
| Target temperature | **Fixed automatically at 24 °C**, fan set to Auto | **Whatever target temperature the user has set** (e.g. 21 °C, 25 °C, etc.) — not fixed |
| Mechanism | Simple fixed setpoint | Cloud-connected, adaptive algorithm that fine-tunes compressor output around the user's chosen setpoint |
| Auto-shutoff | Can auto power off after a period of inactivity at setpoint | Lost whenever the unit is power-cycled outside the app; an additional ~8-hour timeout is often claimed but **unconfirmed** (see the note below) |
| Availability | Available offline, works with the IR remote | Requires the unit to stay connected to Wi-Fi/cloud while active |

In short: **iECO does not force 24 °C.** It works at any temperature you have configured on the unit; it simply makes the compressor regulate more gently and efficiently around that setpoint instead of running at full unrestricted power. This project is specifically about **iECO**, not the simpler button-activated ECO mode.

### What iECO does

Midea advertises iECO as saving up to 60% compared with standard operation, with up to eight hours of operation using only 1.2 kWh at typical settings ([Midea Corporate](https://www.midea.com/th-en/news/energy-saving-air-conditioner)). Note that this "eight hours" is a **consumption** figure — it does not say iECO switches off after eight hours; the two are easily conflated (see the note further down). A German ten-hour practical test using the PortaSplit measured about 100 W lower consumption in iECO than in Auto mode while maintaining a comfortable room temperature of 24.5–25.7 °C ([4-Happy-Home on YouTube](https://www.youtube.com/watch?v=ia4gUxGh5ms)). Community reports confirm that iECO can be run successfully at other target temperatures as well, such as 21 °C, with correspondingly adjusted (not fixed) energy use.

Measurements made for this project — two identical units, each behind its own power meter (Shelly Plus Plug S), ten days in June 2026 at an unchanged 23 °C setpoint — found **2 to 3.8 kWh per day and unit** of additional consumption when iECO was not active, with no apparent comfort or cooling advantage from running without it. The cleaner of the two comparisons (same daily pattern on all days) came out at 3.8 kWh/day — roughly half the consumption with iECO; the second unit, where everyday use interfered on some days, at 2.0–3.2 kWh/day.

To be clear about what that is: an everyday measurement, not a lab test. The with/without days are different calendar days, outdoor temperature and solar gain were not logged, and the period is short. What does support comparability: the **overnight base load is practically identical** on iECO and non-iECO days (~104–120 Wh on the office unit), so the difference is not simply "hotter days" — it arises in the active cooling hours, where the peak hourly value roughly doubles to triples without iECO.

### The problem: iECO disappears after manual use

iECO can currently be enabled **only through the MSmartHome / Midea Smarthome app**; there is no physical iECO button on the remote control (that button only controls the simpler, fixed-24°C ECO mode described above).

> **About the "eight hours":** you will find the claim that iECO ends on its own after roughly eight hours — including in earlier versions of this document. Treat it with caution. Midea's own "up to eight hours with only 1.2 kWh" is a *consumption* figure, not a timeout, and several PortaSplit owners report never observing such a cut-off; any interaction (opening the app, using the remote, adjusting the target temperature) appears to reset such a timer anyway, so it would rarely be seen in practice. This has not been isolated in a controlled measurement here. **What is reproducible is the next paragraph** — and that is what this project exists for.

If the air conditioner is subsequently switched off and on manually—at the unit or with the remote—iECO remains off. This is easy to miss because the unit otherwise appears to work normally, still respecting whatever target temperature was last set. Instead of remembering to open the app and re-enable iECO after every manual power cycle, this project automates that task reliably in the background.

### Why not just use the Midea app?

The app does not provide conditional logic such as "enable iECO only if the unit is already on," nor does it offer a public, documented API for third-party automation such as cron jobs or Siri. The libraries used here (`msmart-ng` and `midea-local`) communicate with the device on the local network, giving you control over when iECO is set without a cloud dependency during routine use.

</details>

## Included files

| File | Purpose |
|---|---|
| `install.sh` | One-shot installer (also the `--update` engine behind `midea-ieco-update`): sets up venv, dependencies, `devices.json`, tokens, the wrapper commands, and cron job |
| `midea_ieco_ensure.py` | Checks and sets power status and iECO for one or all configured devices |
| `midea_refresh_tokens.py` | Retrieves fresh token/key pairs (no cloud password) and updates `devices.json` |
| `midea_ieco_ensure.sh` | Wrapper for SSH/Shortcuts: runs `midea_ieco_ensure.py` with the venv Python and forwards all arguments |
| `midea_i18n.py` | Shared English/German language resolution used by both Python tools |
| `midea_conn.py` | Releases a device's LAN connection. `msmart-ng` offers no public way to do this, so the one place that reaches into its internals is isolated here |
| `devices.example.json` | Template for `devices.json` — copy it, then fill in your devices |
| `devices.json` | Your local device config (name, IP, port, ID, token, key). Generated locally, **git-ignored** |
| `refresh_state.json` | When a full token refresh was last started and last succeeded. Written by every `--all` run that reaches the device loop (a run that aborts first — no devices, unreadable config — leaves it untouched), read on every `--all` run and acted on by `--only-if-due`. Timestamps only, no secrets — but `chmod 600` like its neighbour. Generated locally, **git-ignored** |
| `midea_ble_check.py` | Passive check of how far your units broadcast their Bluetooth identity — see [Bluetooth (BLE) exposure](#bluetooth-ble-exposure). Reads advertisements only: no connection, no command |
| `requirements-ble.txt` | The optional `bleak` dependency that only `midea_ble_check.py` needs — deliberately not part of the normal install |

## Development lessons learned

This table documents specific observations made while developing this setup with `msmart-ng` in 2026. It is a reference rather than universal troubleshooting guidance: internal APIs can change between versions. When in doubt, inspect the version actually installed:

```bash
python3 -c "import inspect; from msmart.device.AC.device import AirConditioner as AC; print(inspect.signature(AC.__init__))"
```

| Symptom | Cause observed during development | Solution |
|---|---|---|
| `TypeError: device_selector() got an unexpected keyword argument` | The `midea-local` API changed | Inspect the installed signature with `python3 -c "import inspect; from midealocal.devices import device_selector; print(inspect.signature(device_selector))"` |
| `Device is not capable of property IECO` | Capabilities were never queried on the object used for `apply()` — `supports_ieco` is populated only by `get_capabilities()` | Call `get_capabilities()` on the fresh, authenticated `AC` object before setting capability-bound properties and calling `apply()`. For *setting*, the order relative to `refresh()` does not matter; for *reading* the current state it does — see the next row |
| iECO is set without any error, but the unit stays out of it | The operating mode does not carry iECO. `supports_ieco` only says the *unit* can do iECO — it collapses `msmart-ng`'s per-mode capability (`1,3,8 - Cool, 3,4,8 - Heat`) into one bool, so the permitted mode cannot be read back at runtime. `msmart-ng` sends the command regardless (no mode guard, and `apply()` warns for eco/turbo/swing but not for iECO), and the firmware discards it in silence | Only set iECO in **Cool** or **Heat**; measure your own unit with `tools/probe_ieco_current_mode.py`. See [Which modes support iECO](#which-modes-support-ieco) |
| `device.ieco` (or `eco`) reads `False` although the mode is active on the unit | `refresh()` only polls the properties in `_supported_properties`, and that set is populated by `get_capabilities()`. On a fresh object that merely authenticated and refreshed, IECO is never polled, so `device.ieco` stays at its default `False` | Call `get_capabilities()` **before** `refresh()` whenever the true state is read (status display, post-`apply()` verification). `midea_ieco_ensure.py` does this for the initial status read. The verification round does **not** ask a second time: it carries the capability the unit already reported in this run into the fresh object via `override_capabilities({"additional_capabilities": ["IECO"]}, merge=True)`, which arms the same property poll without another roundtrip |
| Capability query times out / `Failed to query capabilities` although the token/key are correct | Initially misread as "the unit answers `get_capabilities()` only while powered on" — neither the `msmart-ng` code nor the final flow supports that; a connection left broken by a previous failed attempt produces the same symptom (see next row) | Retry on a completely fresh connection: `midea_ieco_ensure.py` re-creates the `AC` object and re-queries capabilities on every retry. The shipped flow queries capabilities before powering the unit on. The tool no longer draws any conclusion about the unit from an unanswered query — see the next row |
| The log says `Device reports no iECO capability` for a unit that demonstrably does iECO | A lost capability roundtrip is indistinguishable from a negative answer. `get_capabilities()` does not raise on packet loss — it logs `Failed to query capabilities` and returns (`msmart/device/AC/device.py:602-611`) — and `Capability.DEFAULT` carries no `IECO`, so a fresh object always starts at `supports_ieco == False`. The `refresh()` that follows reconnects and re-authenticates transparently (`msmart/lan.py:589-599`), which resets `online` to `True` and hides the failed exchange: `msmart-ng` heals the connection exactly one step *after* the verdict was formed | The tool captures `device.online` **between** `get_capabilities()` and `refresh()` and blames the unit only when that query was actually answered; otherwise it reports that the query produced no usable answer and calls the iECO support unknown. If only the optional *additional* capabilities request is lost, the run continues **whenever iECO already arrived in the first block** — that is the common case and it is deliberately not treated as a failure. Should a unit report iECO only in the second block, the same loss does end the run, with the "no usable answer" message rather than a claim about the unit. Note the limit: `online` counts *raw* responses, so an answer that arrives but cannot be decoded is still blamed on the unit — see `tests/KNOWN_GAPS.md` |
| `[Errno 104] Connection reset by peer` after several attempts | A failed connection attempt left the `AC` object with a broken socket state | Create a **new** `AC` object for every retry |
| A token/key pair is saved and stops working right away, although the refresh reported success | `msmart-ng` does not report network errors out of `refresh()`: `Device._send_command` catches `ProtocolError`/`TimeoutError`, logs them and returns an empty response list, so `refresh()` returns normally. A unit that completed the handshake and then went quiet therefore looked like a passed verification | Do not treat "no exception" as proof. `device.online` is the observable counter-signal — `msmart-ng` sets it to `len(responses) > 0` in `_send_commands_get_responses`, the funnel every command passes through. `midea_refresh_tokens.py` now rejects such a candidate instead of saving it, and `midea_ieco_ensure.py` says so rather than blaming iECO |
| Later token candidates report "device does not answer", or the verification after `apply()` times out — while the unit itself is fine | Connections were never released. `msmart-ng`'s `AirConditioner` has no `close`, `disconnect` or `stop`, so a helper probing for those three names did nothing at all. The socket stayed open and the next step opened a **second** concurrent connection to a unit that tolerates exactly one — the tool produced the very silence it then reported | Close through the private, **synchronous** `device._lan._disconnect()`. Isolated in `midea_conn.py`; `tests/test_conn.py` proves against a loopback server that the socket really closes, and the `install-smoke` CI job pins that private path so a future `msmart-ng` release cannot quietly turn the teardown back into a no-op |
| Token/key suddenly stop working | Usually the preceding socket issue, less often a real token invalidation | Run `midea_refresh_tokens.py --name <device>` |
| `msmart-ng discover --auto` sometimes returns keys that stop working soon after | Both `msmart-ng` and `midea-local` sign in with a built-in helper account, and tokens are device-bound (not account-bound) — so this is not about *which* account. Those transient failures were most likely the fresh-socket issue above, not real key expiry | Use `midea_refresh_tokens.py` (via `midea-local`): it **verifies each token against the device** before saving and keeps the last good value on failure |
| `getToken` fails / no `tokenlist` when a `cloud_name` of MSmartHome or Meiju is used | Midea disabled the token API on those clouds (`errorCode 3004 "value is illegal"`); only NetHome Plus still issues tokens (verified July 2026) | Let `midealocal` use its default (NetHome Plus) helper account — pass no `cloud_name`/credentials. `midea_refresh_tokens.py` does this and additionally pins the CLI away from any user-global config |
| Confusion between "ECO" and "iECO" in logs/UI | Midea's own documentation and app use similar naming for two different mechanisms | Remember: normal ECO = fixed 24 °C via button/remote; iECO = user's own setpoint via app/cloud algorithm |

## Bluetooth (BLE) exposure

On 18 August 2026 heise Security [reported](https://www.heise.de/hintergrund/Mobile-Klimaanlage-Midea-PortaSplit-laesst-sich-von-jedermann-fernsteuern-11417163.html) that a PortaSplit can be controlled over Bluetooth Low Energy by anyone standing close enough. This section explains what that means for this project, what actually helps, and how to measure your own exposure.

### What was found

The attack does not go through the official `msmart` SDK but through a parallel OEM interface, `com.midea.oem.iot.sdk.ble`, which **has no PIN concept at all**. Control commands are AES-encrypted, but the key is derived from the data the unit itself broadcasts continuously: the advertisement carries the serial number and MAC, and a fixed derivation turns them into the root key. Encryption is present; authentication is not. Whoever can hear the radio can talk.

heise reproduced this on a real PortaSplit that was already paired over Wi-Fi **and** secured with a PIN — switching it on and off, changing between cooling and heating, and changing the target temperature, while the owner's app kept working alongside it. So neither pairing status nor the app PIN protects against it.

The limits matter as much as the finding: this works **only within Bluetooth range** — a radius of roughly ten metres — and there is no path to it over the internet or Midea's cloud. The realistic attacker is a neighbour on the next balcony, not someone on another continent. Midea initially saw no vulnerability; on the evening of the disclosure the company announced an OTA firmware update, at that point still in validation and testing.

### Does it affect this project?

**No — and that is worth stating precisely, because the two paths are easy to confuse.** This project controls your units over the **local network**: TCP port 6444, authenticated with the per-device token/key pair in `devices.json`. That is a different channel with different credentials. Nothing in this project speaks, scans or enables Bluetooth, and the BLE flaw neither weakens the LAN path nor is weakened by it.

**Your units, however, are very probably affected.** The public reference implementation of the BLE protocol describes itself as covering Midea and Hualing air conditioners in general, not the PortaSplit specifically — this is the generic Midea IoT BLE stack, and it is the same radio the app uses when it onboards a unit. Any unit that was set up through the app has the module. To find out for certain, measure it (below).

### What helps — and what only looks like it does

| Measure | Effect |
|---|---|
| Setting a PIN in the app | **None.** The OEM path does not know the PIN concept — verified by heise against a PIN-secured unit |
| Removing the unit from Wi-Fi, deleting the app | **None.** BLE is a separate radio and keeps advertising regardless |
| Turning Bluetooth off on the unit | **Not possible.** There is no documented way in the manual, on the control panel or in the app; the radio module is built in, not a removable dongle |
| Removing the radio module physically | Effective in principle, but it voids the warranty, means opening a refrigerant appliance — **and it also removes the LAN control this project depends on** |
| Moving the indoor unit away from the outside wall, window or balcony door | **The one practical measure.** BLE drops off steeply with distance and walls; this directly shrinks the attack surface |
| Unplugging the unit when away | Completely effective, rarely practical |
| Waiting for the announced OTA firmware update | The actual fix — no date announced as of this writing |

**One tension is worth planning for.** An OTA update will in all likelihood be delivered through Midea's cloud (Midea has not said how, so this is inference, not fact). That means the units probably have to stay Wi-Fi- and cloud-connected to receive the fix. Anyone who cut the units off from the cloud after the token-API restriction may also have cut them off from the patch. Leaving them online costs this project nothing: after the one-time token fetch, everyday operation is local either way.

**How bad is it, honestly?** Confidentiality is barely affected — what leaks is a serial number and a MAC, a fingerprinting and inventory concern rather than personal data. What is affected is integrity and availability: someone within radio range can switch your unit off, heat instead of cool, or run up your bill. Annoying and potentially expensive, not dangerous — and it requires someone physically near you.

### Measuring your own exposure

`midea_ble_check.py` answers the only question you can actually act on: **from where is my unit reachable?** It needs the optional `bleak` library, which the installer deliberately does not install — nothing in the normal iECO path touches Bluetooth:

```bash
midea-ieco-update                    # existing installs: fetches the new tool and its wrapper
cd /opt/local/midea-ieco && venv/bin/pip install -r requirements-ble.txt
midea-ieco-ble-check                 # or: venv/bin/python3 midea_ble_check.py
midea-ieco-ble-check --timeout 30    # longer scan for a weak signal
```

```text
2 Midea device(s) in range (out of 24 Bluetooth device(s) seen):
  AA:**:**:**:**:11   -52 dBm  very strong (same room / direct line of sight)  name=(none)  payload=0131[masked:22]4445
  AA:**:**:**:**:22   -79 dBm  usable (this is the range an attacker would work in)  name=net_ac_1234  payload=0151[masked:22]4445
```

The number that matters is the **signal strength**, not the hit itself. Run the check on your always-on host first to confirm it sees your units at all, then repeat it from a laptop or phone **where an attacker would stand** — the neighbouring balcony, the stairwell, the pavement. What still shows a signal there is reachable from there; what does not, is not. That is the measurement that tells you whether moving the indoor unit is worth doing.

Two design decisions are worth knowing:

- **It only listens.** The tool reads freely broadcast advertisements — the same thing any phone's Bluetooth scanner app shows. It never opens a connection, performs no handshake, touches no GATT characteristic and sends no control command. That line is deliberate, and `tests/test_ble_check.py` pins it against the module's syntax tree so it cannot quietly erode. This project measures the exposure; it does not demonstrate it.
- **Output is masked by default.** Addresses and advertisement payloads carry the serial number and MAC that the BLE key is derived from. In radio range that is readable by anyone anyway — but a log file, a screenshot or a forum post carries it somewhere it would otherwise never reach. The default output is safe to share; `--show-raw` prints everything in full and says so.

**What a hit does not mean.** A hit means "reachable from here over the air". It does **not** mean "vulnerable". A unit keeps broadcasting its advertisement after a firmware fix too — broadcasting *is* its normal function. Because the check performs no handshake, it cannot distinguish a patched unit from an unpatched one, and it does not pretend to. The reverse is the stronger statement: what shows no signal from a given spot cannot be controlled over BLE from that spot.

If the check reports no Bluetooth devices **at all**, that is a statement about your adapter, not about your units — the tool says so rather than reporting a clean bill of health.

## Security notes

- **No Midea Cloud password is stored anywhere.** Since 0.2.0 the scripts fetch device tokens without any cloud credentials, so there is no password file to protect. (If you upgraded from 0.1.x, an old `credentials.json` may still be on disk — it is now unused; the installer points this out, and you can safely `rm` it. It stays **git-ignored**.)
- `devices.json` holds sensitive values (each device's token/key): keep it at `chmod 600`. It is **git-ignored**, so your real values are never tracked — only the `devices.example.json` template is. (An early commit did track a `devices.json`, but it contained only non-functional dummy placeholders; no real credentials exist anywhere in the git history.)
- `midea-local.json` is a throwaway 0600 file `midea_refresh_tokens.py` writes **only inside a private per-call temporary directory** — an empty `{}` that pins the `midealocal` CLI to a deterministic, credential-free lookup (independent of any user-global config). It never lands in the project tree and is removed immediately; the name is **git-ignored** as a safety net.
- For Siri over SSH, use SSH-key authentication and do **not** expose SSH to the Internet using port forwarding. Use a VPN (e.g. Tailscale) for remote access instead.

## In the media

German tech outlets that have covered this project or used its measurements:

| Date | Outlet | Topic |
|---|---|---|
| 25 Jul 2026 | **techboys.de** — Gary Madeo | [Midea's token-API shutdown](https://www.techboys.de/portasplit-home-assistant) — a later update added this project's test protocol on which cloud still issues device tokens |
| 26 Jul 2026 | **Caschy's Blog** — Carsten Knobloch | [Saving energy with iECO on the PortaSplit](https://stadt-bremerhaven.de/midea-portasplit-wie-ihr-mit-ieco-strom-spart/) — introduces the ECO/iECO distinction and links this project |
| 26 Jul 2026 | **techboys.de** — Gary Madeo | [The iECO mode in practice](https://www.techboys.de/portasplit-ieco) — built on this project's consumption measurements (Shelly logs, day-by-day tables, the 2–3.8 kWh range) |
| 27 Jul 2026 | **SmarthomeAssistent** — Dennis Jakobi | [Free tool secures PortaSplit access and saves power](https://www.smarthomeassistent.de/midea-ieco-kostenloses-tool-sichert-portasplit-zugriff-und-soll-strom-sparen/) — a portrait of this project, following the outlet's own report on the token-API shutdown |
| 27 Jul 2026 | **t3n** — Jörn Brien | [How an open-source tool aims to cut the PortaSplit's power use](https://t3n.de/news/strom-sparen-ieco-midea-portasplit-1754965/) — a full portrait of this project: the hidden iECO mode, up to 60% savings, and fully local control after the one-time token fetch |
| 27 Jul 2026 | **mobiflip** — René Hesse | [Open-source tool secures local control](https://www.mobiflip.de/midea-portasplit-open-source-tool-sichert-lokale-steuerung/) — a follow-up centred on this project's token-API findings and its local-only control |
| 30 Jul 2026 | **allround-pc.com** — Arian Krasniqi | [Cut your power use with this open-source tool](https://www.allround-pc.com/news/midea-portasplit-kuehlt-durch-den-sommer-mit-diesem-open-source-tool-senkt-ihr-den-stromverbrauch) — presents the tool as the remedy: the hidden iECO mode, up to 60% savings, purely local control |

For transparency: I supplied the measurement data, the API protocol and screenshots to `techboys.de` and am credited there as the source. Two pieces followed a press e-mail from me containing the same API findings — **SmarthomeAssistent** and the follow-up **mobiflip** article (which notes that I pointed its editors to the tool); the SmarthomeAssistent piece states openly that no independent test of the tool was available to its editors. **t3n** and **allround-pc.com** covered the project without any contact from me. The articles themselves were written and fact-checked independently by their authors — no money changed hands in any direction, and I had no say over the wording. The underlying raw data is described under [Background: ECO vs. iECO](#background-eco-vs-ieco); the measurement's limitations are stated there as openly as in the articles.

## License and sharing

This project is licensed under the [MIT License](LICENSE) — you may use, share, and adapt these scripts freely, provided the copyright notice stays included. The libraries it builds on, [`msmart-ng`](https://github.com/mill1000/midea-msmart) and [`midea-local`](https://github.com/rokam/midea-local), are MIT-licensed as well. This project is not affiliated with Midea and does not replace official Midea support.

---

> 🇩🇪 **Deutsche Anleitung:** [README_german.md](README_german.md)
