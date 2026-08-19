# Tests

Stdlib-only tests — no Python packages beyond the standard library, no AC
hardware and no Midea Cloud account required. One external tool *is* needed:
`run_all.sh` lints all five shell files with **shellcheck** and fails without it
(`shellcheck: command not found`, exit 1). Install it (`brew install shellcheck`,
`apt install shellcheck`) or run the other parts individually.
Run everything with:

```bash
bash tests/run_all.sh
```

Contents:

- `test_refresh_tokens.py` — unit tests for `midea_refresh_tokens.py`
  (config loading/atomic write, token extraction, and the credential-free
  discover invocation: exact argv, the empty-`{}` isolation config written 0600
  into a per-call temp dir, temp-dir cleanup on both success and error, a single
  invocation with no fallback, that the removed `--username`/`--password` flags
  are rejected, and the msmart-missing probe).
  It also covers the `@reboot` catch-up (`--only-if-due`) across several classes:
  reading `refresh_state.json` (every unusable shape yields an empty state, and
  only a *present* but broken file is reported); the age helper (the
  `isinstance(True, int)` trap, the `NaN`/`Infinity` that `json.load` accepts, and
  an integer too large to become a float — each with a counter-check that
  `json.load` really admits the literal, so the guard is not anchored to an
  assumption); the full decision table for `refresh_is_due`, including both
  thresholds' exact boundaries, the two thresholds pinned to their *purpose*
  (below the weekly beat / at least a day) rather than only their order, and a
  future timestamp resolved in *opposite* directions per field with the
  attempt-field block bounded to a symmetric window; writing the state (0600, no
  `.tmp` orphan, and above all that one stamp never erases the other); `main()`
  itself (exit 0 without reading the config when not due, exit 1 for
  `--only-if-due` without `--all`, no state written for a `--name` run or an empty
  device list, the attempt recorded even when the device loop raises — which pins
  it *before* the loop — and no success on a partial failure); the module anchor
  and git-ignore of the file; and the test-harness isolation itself — the mixin
  pins `STATE_PATH` into a temp dir and a module-level guard fails the run if any
  test ever writes the real one. The decision logic is mutation-checked: a battery
  of deliberate breaks (both boundaries, the future clamps, the bool and finite
  guards, the stamp order, the merge that must not erase) was confirmed to turn
  the suite red, and the same was done for the installer's two crontab scanners.
- `test_ensure.py` — unit tests for `midea_ieco_ensure.py` (config loading, the
  apply-retry hardening, and the offline `list`/no-argument overview — exit 0,
  no network contact, and never prints token/key).
- `test_conn.py` — unit tests for `midea_conn.py`, the one place that reaches
  into `msmart-ng`'s internals to release a connection. Three layers, because no
  single one of them would have caught the defect it replaced: a loopback server
  that counts real accepts and disconnects (so closing is observed, not
  believed — including a mutation clamp carrying the old, ineffective
  implementation, which must fail the same assertion); a fidelity check that no
  device fake in the suite offers a teardown name the real object lacks; and a
  contract test pinning the private path against the real library. That last one
  runs as a **subprocess** — this suite registers an `msmart` stub, so an
  in-process check would have verified the stub instead. It skips only when
  `msmart-ng` is not installed at all; CI runs it in the `install-smoke` job with
  `MIDEA_IECO_REQUIRE_MSMART` set, under which a skip is a failure. A crashed
  probe fails everywhere — a guard that turns its own breakage into a green run
  is worse than no guard. `test_conn.py` also covers the `tools/` probes by
  starting them as a user would, from a foreign working directory — `py_compile`
  checks syntax only and would not notice an import that fails to resolve.
- `test_ble_check.py` — unit tests for `midea_ble_check.py`, the passive BLE
  exposure check. Four layers: the pure evaluation (band boundaries, masking,
  filtering by Midea's company id) against shape-faithful fakes of bleak's scan
  result; the *statement* the report makes — above all that seeing no Bluetooth
  device at all is reported as an adapter problem, not as "no unit in range",
  which would be the most dangerous false statement this tool could make; the
  **read-only promise**, pinned against the module's syntax tree so that no
  connecting bleak API (`BleakClient`, `write_gatt_char`, `start_notify`, …) can
  appear in the code, and the only bleak import stays the scanner. That check
  walks the AST rather than the text on purpose: its first version searched for
  strings and tripped over a comment that *ruled out* the forbidden call — a
  guard that cannot tell prose from code forces the reasoning out of the source.
  The fourth layer is a contract test against the real `bleak`; it **skips** while
  the optional extra is not installed (`requirements-ble.txt`), because the rest
  of the suite must stay green without it.
- `_stub_msmart.py` — registers a minimal fake `msmart` package so the modules
  import without the real dependency. Deliberately shape-faithful: it mirrors the
  real teardown path (`_lan._disconnect`, synchronous) and offers no
  `close`/`disconnect`/`stop`, because the real `AirConditioner` has none.
- `test_install.sh` — extracts individual `install.sh` functions and exercises
  them in isolation (the atomic 0600 `devices.json` write, cron-line quoting
  incl. both logs covered by the logrotate line, device-name validation, the
  triplet device write, the directory-ownership safety of `ensure_install_dir`,
  the pipefail-safe version extraction, the shell-safe wrapper-heredoc quoting
  for all four generated wrappers, rejection of the reserved device names
  `all`/`list`, the obsolete-`credentials.json` hint that never deletes, the
  per-line cron language check, the notice about a managed cron job that is no
  longer active — including the quote-aware tokenizer behind it — and the i18n
  catalog check in both directions).
  Since the `@reboot` catch-up line exists, both cron scanners are also pinned
  against confusing it with the weekly refresh, in *opposite* directions: the
  language notice must offer the catch-up line rather than the weekly one for
  correction, and the inactive-job notice must still report a deleted weekly line
  even when a catch-up line is present. It further asserts *how many* managed lines
  reach `crontab -` — four, and exactly one weekly and one `@reboot` among them.
  That count is the assertion that was missing before: the fourth line was added
  and the whole suite stayed green without a single assertion seeing it.
  It also runs the **real installer end-to-end** in a fully stubbed sandbox —
  `--update`, and onboarding with and without discovered devices, with an empty
  crontab and with foreign jobs already in it — and asserts what actually reaches
  `crontab -`, including that existing entries survive byte-identically. Nothing
  leaves the sandbox — though that is a checkpoint someone has to re-run rather
  than a standing assertion the suite makes (`KNOWN_GAPS.md`, gap 7): `HOME` and
  the install/bin directories point into a temp dir and no network is touched.
  What actually keeps it there is the `unset` of the whole `MIDEA_IECO_*` family
  at the head of the file — `install.sh` resolves its install directory from
  `MIDEA_IECO_RESOLVED_DIR` first and exports that variable itself, so an
  inherited value aims every end-to-end run at a foreign directory.

  The network commands are stubbed on top of that, as defence in depth — but not
  uniformly, and it is worth knowing which sandbox does what:

  | sandbox | `python3` | `pip` | `crontab` | `git` | `curl` / `unzip` |
  |---|---|---|---|---|---|
  | onboarding | probe answers, real interpreter otherwise | yes | yes | loud failure | loud failure |
  | `--update` | yes | yes | — | functional shim, exits 0 | loud failure |
  | temp-leak | yes | — | — | silent `exit 0` | silent `exit 1` |

  A green run does *invoke* those stubs — measured with instrumented stubs: nine
  calls in total (8 × `git`, 1 × `curl`, 0 × `unzip`). What holds is not that there
  are none, but that none of them reaches the real binary.

  The stubbing is also not what keeps a *real* run inside its directory:
  `python3 -m venv` creates the venv, and `setup_venv_and_deps` then sources
  `venv/bin/activate`, which puts `venv/bin` in front of `PATH` — the packages are
  installed by the *venv's own* `pip`, which a `PATH` stub cannot intercept. Inside
  these sandboxes the fake `activate` leaves `PATH` alone, so there the `PATH` stub
  does fire — measured with instrumented stubs: **48** calls inside the two
  end-to-end sandboxes (44 onboarding, 4 `--update`), and 55 in the whole run once
  the three `pip`-snippet tests are counted in. The onboarding `python3` stub
  answers only the installer's probe calls and delegates the `devices.json` write
  to the real interpreter, so the test does not merely check its own stub.
- `test_wrapper.sh` — functional tests for `midea_ieco_ensure.sh`, the wrapper
  behind the Siri shortcuts and SSH calls: that every argument (especially
  `--only-if-on`) reaches Python unchanged, that the exit code is passed through,
  that a missing venv produces a clear error instead of a cryptic `exec` failure,
  and that the wrapper *becomes* the Python process (same PID) rather than forking
  — the property `exec` is there for. The wrapper runs as a copy in a sandbox
  against a fake venv Python. Four time quantities in here hang together and are
  asserted to: the start budget for that fake Python (4 s, and at least 2 s) must
  stay below the time limit `run_all.sh` applies to this file (8 s), which must stay
  well below the stall a left-behind process produces (20 s); on top of that the file
  measures its own total runtime against that same limit, so a merely slow file fails
  with an assertion naming it rather than with the guard's collective message. Get that order wrong and the guard
  in `run_all.sh` stops catching its own fault — which is what happened once.
- `KNOWN_GAPS.md` — behaviour that still survives deliberate mutation, with the
  cost of each gap and the cheapest way to close it. Read it before assuming a
  green run means a behaviour is covered, and update it whenever you close one.

## Verifying that a test actually protects something

A green suite is not evidence on its own. The habit this project uses: copy the
repo to `/tmp`, break the behaviour in the source, and confirm the suite goes red.
Several tests here exist because that exercise found assertions that could no
longer fail — for example one checking for German wording in a subprocess that had
since switched to English. Text assertions are therefore derived from the message
catalogue (`_longest_literal`) rather than retyped, so a reworded message moves the
assertion with it instead of quietly voiding it.
