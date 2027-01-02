# SPDX-FileCopyrightText: 2026 Frank Seidel <frank@f-seidel.de>
# SPDX-License-Identifier: MIT
"""Unit- und CLI-Tests fuer midea_cron.py - den transaktionalen Schreibhelfer
der Benutzer-Crontab (Plan §7.1 Nr. 1-21).

Jeder Test laeuft in einer eigenen Sandbox mit isoliertem HOME,
XDG_CACHE_HOME, TMPDIR und einer Fake-crontab in PATH. Die Fake-crontab
protokolliert jeden Aufruf (Argumente, Aufrufzahl, LC_ALL) und lehnt `crontab -`
hart ab. Ein Modul-Guard bricht ab, wenn das echte
<HOME>/.cache/midea-ieco beruehrt wuerde. Keine Hardware, keine Netzaufrufe,
kein sleep/Zeitpolling."""

from __future__ import annotations

import fcntl
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest

# Kein Bytecode im Repo-Wurzelverzeichnis durch den Import des Moduls.
sys.dont_write_bytecode = True

# midea_cron.py liegt im Repo-Wurzelverzeichnis (ein Verzeichnis ueber tests/).
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import midea_cron as mc  # noqa: E402

MARKER = b"# midea-ieco-managed"
MARKER_ARG = "# midea-ieco-managed"
LINE_A = "# midea-ieco-managed line A"
LINE_B = "# midea-ieco-managed line B"

_REAL_CACHE = os.path.join(os.path.expanduser("~"), ".cache", "midea-ieco")
_REAL_CACHE_SNAPSHOT = None


def _snapshot_tree(path: str):
    """Vergleichbarer Schnappschuss eines Verzeichnisses (None, wenn es nicht
    existiert) - inkl. Rechte, Groesse und mtime_ns."""
    try:
        root_st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(root_st.st_mode):
        return ("not-dir", stat.S_IFMT(root_st.st_mode), root_st.st_mtime_ns)
    items = [("<root>", stat.S_IMODE(root_st.st_mode), root_st.st_mtime_ns)]
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        filenames.sort()
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, path)
            try:
                st = os.lstat(full)
                items.append((rel, stat.S_IFMT(st.st_mode),
                              stat.S_IMODE(st.st_mode), st.st_mtime_ns,
                              st.st_size))
            except OSError as exc:
                items.append((rel, "error", str(exc)))
    return items


def setUpModule():
    global _REAL_CACHE_SNAPSHOT
    _REAL_CACHE_SNAPSHOT = _snapshot_tree(_REAL_CACHE)


def tearDownModule():
    now = _snapshot_tree(_REAL_CACHE)
    if now != _REAL_CACHE_SNAPSHOT:
        raise AssertionError(
            f"Ein Test hat das ECHTE Cache-Verzeichnis {_REAL_CACHE} veraendert "
            f"(vorher {_REAL_CACHE_SNAPSHOT}, nachher {now}) - HOME/"
            "XDG_CACHE_HOME sind nicht auf die Sandbox gepinnt."
        )


def _indent(text: str, spaces: int = 4) -> str:
    prefix = " " * spaces
    return "".join(prefix + line + "\n" for line in text.splitlines())


def _sh_printf(fd: int, text: str) -> str:
    """Shell-Zeile, die text (inkl. Zeilenumbruechen) exakt auf fd schreibt.
    printf '%b' mit escapten Umbruechen haelt die Zeile einzeilig, damit
    _indent keine Leerzeichen in den Text schiebt."""
    escaped = (
        text.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f"printf '%b' {shlex.quote(escaped)} >&{fd}\n"


class CronTestCase(unittest.TestCase):
    """Basis mit frischer Sandbox fuer JEDEN Testfall."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="midea-cron-test-")
        self.addCleanup(self._tmp.cleanup)
        self.sandbox = os.path.realpath(self._tmp.name)
        self.home = os.path.join(self.sandbox, "home")
        self.xdg = os.path.join(self.sandbox, "xdg-cache")
        self.tmpdir = os.path.join(self.sandbox, "tmp")
        self.bin_dir = os.path.join(self.sandbox, "bin")
        self.cron_file = os.path.join(self.sandbox, "crontab.txt")
        self.calls_log = os.path.join(self.sandbox, "calls.log")
        for d in (self.home, self.xdg, self.tmpdir, self.bin_dir):
            os.makedirs(d, mode=0o700)
        self.cache_dir = os.path.join(self.xdg, "midea-ieco")
        self.write_stub()

    # -- Sandbox-Helfer ------------------------------------------------------

    def env(self, **overrides):
        env = {
            "PATH": self.bin_dir + ":/usr/bin:/bin",
            "HOME": self.home,
            "XDG_CACHE_HOME": self.xdg,
            "TMPDIR": self.tmpdir,
            "FAKE_CRONTAB_FILE": self.cron_file,
            "FAKE_CALLS": self.calls_log,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update(overrides)
        return env

    def write_stub(self, list_body=None, install_body=None) -> None:
        """Schreibt die Fake-crontab in die Sandbox (Mode 0755).

        list_body: Shell-Body fuer `crontab -l`; muss selbst exit aufrufen.
        install_body: Shell-Body fuer `crontab <Datei>`."""
        if list_body is None:
            list_body = (
                'if [ -f "$FAKE_CRONTAB_FILE" ]; then\n'
                '    cat "$FAKE_CRONTAB_FILE"\n'
                "    exit 0\n"
                "fi\n"
                "printf 'no crontab for tester\\n' >&2\n"
                "exit 1\n"
            )
        if install_body is None:
            install_body = (
                'if [ "$#" -ne 1 ]; then\n'
                "    printf 'expected one file argument\\n' >&2\n"
                "    exit 98\n"
                "fi\n"
                'if [ ! -f "$1" ]; then\n'
                "    printf 'candidate file missing: %s\\n' \"$1\" >&2\n"
                "    exit 97\n"
                "fi\n"
                'cp "$1" "$FAKE_CRONTAB_FILE"\n'
                "exit 0\n"
            )
        script = (
            "#!/bin/sh\n"
            "# Fake-crontab fuer tests/test_cron.py: protokolliert jeden Aufruf.\n"
            'if [ "${1-}" = "-l" ]; then\n'
            "    printf 'list LC_ALL=%s\\n' \"${LC_ALL-}\" >> \"$FAKE_CALLS\"\n"
            + _indent(list_body)
            + "fi\n"
            'if [ "${1-}" = "-" ]; then\n'
            '    printf "dash LC_ALL=%s\\n" "${LC_ALL-}" >> "$FAKE_CALLS"\n'
            '    printf "crontab - is forbidden\\n" >&2\n'
            "    exit 99\n"
            "fi\n"
            "printf 'install arg=<%s> count=%s LC_ALL=%s\\n' \"${1-}\" "
            "\"$#\" \"${LC_ALL-}\" >> \"$FAKE_CALLS\"\n"
            + install_body
        )
        path = os.path.join(self.bin_dir, "crontab")
        with open(path, "w", encoding="utf-8") as f:
            f.write(script)
        os.chmod(path, 0o755)

    def write_cron_file(self, raw: bytes) -> None:
        with open(self.cron_file, "wb") as f:
            f.write(raw)

    def read_cron_file(self) -> bytes:
        with open(self.cron_file, "rb") as f:
            return f.read()

    def calls(self) -> list[str]:
        if not os.path.exists(self.calls_log):
            return []
        with open(self.calls_log, encoding="utf-8", errors="replace") as f:
            return [line.rstrip("\n") for line in f]

    def list_calls(self) -> list[str]:
        return [c for c in self.calls() if c.startswith("list ")]

    def install_calls(self):
        """[(arg, argc, LC_ALL), ...] aller nicht-`-l`/nicht-`-`-Aufrufe."""
        result = []
        for line in self.calls():
            m = re.match(r"install arg=<(.*)> count=(\d+) LC_ALL=(.*)$", line)
            if m:
                result.append((m.group(1), int(m.group(2)), m.group(3)))
        return result

    def append_args(self, lines, marker: str = MARKER_ARG):
        args = ["append", "--marker", marker]
        for line in lines:
            args.extend(["--line", line])
        return args

    def run_helper(self, args, stdin: bytes = b"", env=None):
        return subprocess.run(
            [sys.executable, mc.__file__, *args],
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env() if env is None else env,
            cwd=self.sandbox,
            check=False,
        )

    def assert_single_diag(self, proc, needle: str | None = None) -> str:
        """stdout ist genau eine nichtleere Zeile (Diagnose), stderr leer."""
        self.assertEqual(proc.stderr, b"", f"unerwartete stderr: {proc.stderr!r}")
        text = proc.stdout.decode("utf-8", errors="replace")
        self.assertTrue(text.endswith("\n"), f"Diagnose ohne Newline: {text!r}")
        self.assertEqual(text.count("\n"), 1, f"mehr als eine Zeile: {text!r}")
        self.assertTrue(text.strip(), "Diagnose ist leer")
        if needle is not None:
            self.assertIn(needle, text)
        return text

    def temp_leftovers(self, directory: str | None = None) -> list[str]:
        directory = self.cache_dir if directory is None else directory
        if not os.path.isdir(directory):
            return []
        return [
            name for name in os.listdir(directory)
            if name.startswith("cron.") and name.endswith(".tmp")
        ]

    def backup_path(self, cache_dir: str | None = None) -> str:
        base = self.cache_dir if cache_dir is None else cache_dir
        return os.path.join(base, "crontab.bak")

    # -- Gemeinsame Zusicherungen -------------------------------------------

    def assert_cache_0700(self, cache_dir: str | None = None) -> None:
        base = self.cache_dir if cache_dir is None else cache_dir
        st = os.lstat(base)
        self.assertTrue(stat.S_ISDIR(st.st_mode))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o700)

    def assert_backup(self, expected_raw: bytes, cache_dir: str | None = None) -> str:
        path = self.backup_path(cache_dir)
        self.assertTrue(os.path.isfile(path), f"Backup fehlt: {path}")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), expected_raw)
        return path


class ReadTests(CronTestCase):
    """Klassifikation und Rohbytes des Subkommandos `read` (§7.1 Nr. 1-7)."""

    def test_01_read_preserves_raw_bytes(self):
        """§7.1 Nr. 1: rc 0 mit Inhalt - Rohbytes unveraendert auf stdout,
        inkl. fehlendem Trailing-Newline, CRLF und Nicht-UTF-8-Bytes."""
        payloads = {
            "no trailing newline": b"line1\nline2",
            "CRLF": b"line1\r\nline2\r\n",
            "non-UTF-8 and NUL bytes": b"\xff\xfe\x00binar\nline\n",
        }
        for label, payload in payloads.items():
            with self.subTest(label=label):
                self.write_cron_file(payload)
                proc = self.run_helper(["read"])
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, payload)
                self.assertEqual(proc.stderr, b"")
        # Jeder Leselauf ruft crontab -l genau einmal mit LC_ALL=C auf.
        self.assertEqual(self.list_calls(), ["list LC_ALL=C"] * 3)

    def test_02_read_rc0_empty_is_valid_empty(self):
        """§7.1 Nr. 2: rc 0 mit leerem Output -> Exit 0, leer (gueltig leer)."""
        self.write_stub(list_body="exit 0\n")
        proc = self.run_helper(["read"])
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"")

    def test_03_read_no_crontab_rc1_is_empty(self):
        """§7.1 Nr. 3: rc 1, stderr `no crontab for tester` -> Exit 0, leer
        (Vixie/Debian/cronie/Apple)."""
        self.write_stub(list_body=_sh_printf(2, "no crontab for tester\n") + "exit 1\n")
        proc = self.run_helper(["read"])
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"")

    def test_04_read_no_crontab_systemd_cron_rc2_and_rc1(self):
        """§7.1 Nr. 4: rc 2 mit gleichem Text (systemd-cron alt) und rc 1
        (>=2.5.1) -> Exit 0, leer."""
        for rc, text in ((2, "no crontab for tester\n"),
                         (1, "no crontab for root\n")):
            with self.subTest(rc=rc):
                self.write_stub(
                    list_body=_sh_printf(2, text) + f"exit {rc}\n"
                )
                proc = self.run_helper(["read"])
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, b"")
                self.assertEqual(proc.stderr, b"")

    def test_05_read_busybox_enoent_wordings(self):
        """§7.1 Nr. 5: BusyBox-ENOENT-Wortlaut (`cat: ... No such file or
        directory` / `can't open ... No such file`) -> Exit 0, leer."""
        wordings = (
            "cat: /var/spool/cron/crontabs/tester: No such file or directory\n",
            "crontab: can't open 'tester': No such file or directory\n",
        )
        for wording in wordings:
            with self.subTest(wording=wording.strip()):
                self.write_stub(
                    list_body=_sh_printf(2, wording) + "exit 1\n"
                )
                proc = self.run_helper(["read"])
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, b"")
                self.assertEqual(proc.stderr, b"")

    def test_06_read_errors_fail_closed_exit_10(self):
        """§7.1 Nr. 6: permission denied, leerer Stderr oder fremder Text bei
        rc != 0 -> Exit 10 mit Diagnosezeile auf stdout (fail-closed); auch
        nichtleeres stdout mit 'no crontab'-Stderr bleibt ein Lesefehler."""
        cases = (
            ("permission denied", 1, "permission denied\n", "", "permission denied"),
            ("empty stderr", 1, "", "", "rc 1"),
            ("foreign text", 1, "some unrelated failure\n", "",
             "some unrelated failure"),
            ("stdout not empty", 1, "no crontab for tester\n", "some stdout\n",
             "rc 1"),
            ("rc 2 permission denied", 2, "permission denied\n", "",
             "permission denied"),
        )
        for label, rc, stderr_text, stdout_text, needle in cases:
            with self.subTest(label=label):
                self.write_stub(
                    list_body=(
                        _sh_printf(1, stdout_text)
                        + _sh_printf(2, stderr_text)
                        + f"exit {rc}\n"
                    )
                )
                # Eigene Calls-Datei je Subcase, damit nichts verschmutzt.
                calls = os.path.join(self.sandbox, "calls-06.log")
                self.addCleanup(lambda p=calls: os.remove(p)
                                if os.path.exists(p) else None)
                proc = self.run_helper(["read"], env=self.env(FAKE_CALLS=calls))
                self.assertEqual(proc.returncode, 10)
                self.assert_single_diag(proc, needle)

    def test_07_read_sets_lc_all_c(self):
        """§7.1 Nr. 7: LC_ALL=C wird an den crontab-Aufruf uebergeben (auch
        wenn der Aufrufer eine andere Locale gesetzt hat)."""
        self.write_cron_file(b"# inhalt\n")
        proc = self.run_helper(
            ["read"],
            env=self.env(LC_ALL="de_DE.UTF-8", LANG="de_DE.UTF-8"),
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"# inhalt\n")
        self.assertEqual(self.list_calls(), ["list LC_ALL=C"])


class AppendTests(CronTestCase):
    """Transaktion, Guards, Lock, Backup und Readback (§7.1 Nr. 8-21)."""

    def test_08_append_empty_bestand_builds_candidate(self):
        """§7.1 Nr. 8: Leerbestand, zwei Zeilen -> Kandidat beginnt direkt mit
        Zeile 1, endet auf genau ein \\n; crontab nur mit Dateipfad (nie -);
        Temp weg; Backup 0 Byte 0600; Cache 0700."""
        proc = self.run_helper(
            self.append_args([LINE_A, LINE_B]), stdin=b""
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"")

        expected = (LINE_A + "\n" + LINE_B + "\n").encode()
        actual = self.read_cron_file()
        self.assertEqual(actual, expected)
        self.assertFalse(actual.startswith(b"\n"), "fuehrende Leerzeile")
        self.assertTrue(actual.endswith(b"\n"))
        self.assertFalse(actual.endswith(b"\n\n"), "mehr als ein finaler Newline")

        installs = self.install_calls()
        self.assertEqual(len(installs), 1)
        arg, argc, lc_all = installs[0]
        self.assertEqual(argc, 1)
        self.assertEqual(lc_all, "C")
        self.assertNotEqual(arg, "-")
        self.assertTrue(os.path.isabs(arg))
        self.assertTrue(arg.startswith(self.cache_dir + os.sep))
        self.assertTrue(os.path.basename(arg).startswith("cron."))
        self.assertTrue(arg.endswith(".tmp"))
        self.assertFalse(os.path.exists(arg), "Tempdatei nicht entfernt")
        self.assertEqual(
            [c for c in self.calls() if c.startswith("dash ")], []
        )
        for line in self.list_calls():
            self.assertTrue(line.endswith("LC_ALL=C"))
        self.assertEqual(self.temp_leftovers(), [])

        self.assert_cache_0700()
        backup = self.assert_backup(b"")
        self.assertEqual(os.path.getsize(backup), 0)
        lock = os.path.join(self.cache_dir, "cron.lock")
        self.assertTrue(os.path.isfile(lock))
        self.assertEqual(stat.S_IMODE(os.stat(lock).st_mode), 0o600)

    def test_09_append_preserves_existing_and_tolerates_readback_headers(self):
        """§7.1 Nr. 9: Bestehende fremde/unmarkierte Zeilen + angehaengte
        Zeilen -> Bestand byte-identisch als Praefix, Reihenfolge exakt;
        Backup byte-gleich dem Rohbestand; Readback mit vorangestellten
        Header-Kommentarzeilen (cronie/SUSE-Simulation) -> Erfolg."""
        existing_raw = b"# fremde Zeile\n0 1 * * * /bin/true\n"
        self.write_cron_file(existing_raw)
        self.write_stub(
            install_body=(
                'if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then\n'
                "    printf 'bad install args\\n' >&2\n"
                "    exit 97\n"
                "fi\n"
                "{\n"
                "    printf '# cronie header 1\\n'\n"
                "    printf '# cronie header 2\\n'\n"
                '    cat "$1"\n'
                '} > "$FAKE_CRONTAB_FILE.new"\n'
                'mv "$FAKE_CRONTAB_FILE.new" "$FAKE_CRONTAB_FILE"\n'
                "exit 0\n"
            )
        )
        snapshot = existing_raw.rstrip(b"\n")  # wie bash $()
        proc = self.run_helper(
            self.append_args([LINE_A, LINE_B]), stdin=snapshot
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"")

        expected = (
            b"# cronie header 1\n# cronie header 2\n"
            + existing_raw
            + (LINE_A + "\n" + LINE_B + "\n").encode()
        )
        self.assertEqual(self.read_cron_file(), expected)
        self.assert_backup(existing_raw)
        self.assert_cache_0700()
        self.assertEqual(self.temp_leftovers(), [])
        self.assertEqual(len(self.install_calls()), 1)

    def test_10_append_double_read_unstable_exit_11(self):
        """§7.1 Nr. 10: Doppel-Lesung instabil (Aufruf 1 und 2 liefern
        Unterschiedliches) -> Exit 11, kein Schreibaufruf, Original
        unveraendert, kein Backup, kein Temp-Rest."""
        self.write_cron_file(b"# original\n")
        counter = os.path.join(self.sandbox, "list-counter")
        list_body = (
            "n=0\n"
            'if [ -f "$FAKE_COUNTER" ]; then\n'
            '    n=$(cat "$FAKE_COUNTER")\n'
            "fi\n"
            "n=$((n + 1))\n"
            'printf \'%s\\n\' "$n" > "$FAKE_COUNTER"\n'
            'if [ "$n" -eq 1 ]; then\n'
            + _indent(_sh_printf(1, "# erster Stand\n"), 4)
            + "else\n"
            + _indent(_sh_printf(1, "# zweiter Stand\n"), 4)
            + "fi\n"
            "exit 0\n"
        )
        self.write_stub(list_body=list_body)
        proc = self.run_helper(
            self.append_args([LINE_A]),
            stdin=b"# erster Stand",
            env=self.env(FAKE_COUNTER=counter),
        )
        self.assertEqual(proc.returncode, 11)
        self.assert_single_diag(proc)
        self.assertEqual(self.install_calls(), [])
        self.assertEqual(self.read_cron_file(), b"# original\n")
        self.assertFalse(os.path.exists(self.backup_path()))
        self.assertEqual(self.temp_leftovers(), [])

    def test_11_append_cas_mismatch_exit_12(self):
        """§7.1 Nr. 11: Bestand weicht vom erwarteten stdin-Snapshot ab ->
        Exit 12, kein Schreibaufruf, kein Temp-Rest."""
        self.write_cron_file(b"# vorhandener Stand\n")
        proc = self.run_helper(
            self.append_args([LINE_A]),
            stdin=b"# anderer geplanter Stand",
        )
        self.assertEqual(proc.returncode, 12)
        self.assert_single_diag(proc)
        self.assertEqual(self.install_calls(), [])
        self.assertEqual(self.read_cron_file(), b"# vorhandener Stand\n")
        self.assertFalse(os.path.exists(self.backup_path()))
        self.assertEqual(self.temp_leftovers(), [])

    def test_12_append_live_read_error_exit_10(self):
        """§7.1 Nr. 12: Lesefehler beim Live-Lesen -> Exit 10, kein
        Schreibaufruf, keine Diagnose auf stderr."""
        self.write_cron_file(b"# original\n")
        self.write_stub(
            list_body=_sh_printf(2, "permission denied\n") + "exit 1\n"
        )
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 10)
        self.assert_single_diag(proc, "permission denied")
        self.assertEqual(self.install_calls(), [])
        self.assertEqual(self.read_cron_file(), b"# original\n")
        self.assertFalse(os.path.exists(self.backup_path()))
        self.assertEqual(self.temp_leftovers(), [])

    def test_13_append_install_rejected_exit_14(self):
        """§7.1 Nr. 13: crontab <Datei> rc 1 mit Stderr `errors in crontab
        file, can't install` -> Exit 14, Detail enthaelt Stderr, Original
        unveraendert, Temp weg, Backup vorhanden."""
        original = b"# bestehend\n"
        self.write_cron_file(original)
        self.write_stub(
            install_body=(
                "printf \"errors in crontab file, can't install\\n\" >&2\n"
                "exit 1\n"
            )
        )
        proc = self.run_helper(
            self.append_args([LINE_A]), stdin=original.rstrip(b"\n")
        )
        self.assertEqual(proc.returncode, 14)
        self.assert_single_diag(proc, "errors in crontab file, can't install")
        self.assertEqual(self.read_cron_file(), original)
        self.assert_backup(original)
        self.assertEqual(self.temp_leftovers(), [])
        self.assertEqual(len(self.install_calls()), 1)

    def test_14_append_readback_missing_appended_line_exit_15(self):
        """§7.1 Nr. 14: Readback ohne eine angehaengte Zeile -> Exit 15,
        Detail enthaelt Backup-Pfad und Restore-Befehl, KEIN Auto-Restore
        (Live-Stand bleibt wie vom Fake hinterlassen)."""
        original = b"# bestehend\n"
        self.write_cron_file(original)
        dropped_line = "# midea-ieco-managed DROP_THIS_LINE"
        self.write_stub(
            install_body=(
                'if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then\n'
                "    printf 'bad install args\\n' >&2\n"
                "    exit 97\n"
                "fi\n"
                "grep -v 'DROP_THIS_LINE' \"$1\" > \"$FAKE_CRONTAB_FILE\"\n"
                "exit 0\n"
            )
        )
        proc = self.run_helper(
            self.append_args([LINE_A, dropped_line, LINE_B]),
            stdin=original.rstrip(b"\n"),
        )
        self.assertEqual(proc.returncode, 15)
        backup = self.backup_path()
        text = self.assert_single_diag(proc, backup)
        self.assertIn("crontab " + shlex.quote(backup), text)
        self.assert_backup(original)
        # Kein Auto-Restore: Datei bleibt so, wie der Fake sie hinterliess.
        self.assertEqual(
            self.read_cron_file(),
            original + (LINE_A + "\n" + LINE_B + "\n").encode(),
        )
        # Nur der eine Schreibversuch - kein zweiter Restore-Aufruf.
        self.assertEqual(len(self.install_calls()), 1)
        self.assertEqual(self.temp_leftovers(), [])

    def test_15_append_readback_missing_original_line_exit_15(self):
        """§7.1 Nr. 15: Readback ohne eine urspruengliche Bestandszeile
        (Verlust) -> Exit 15, kein Auto-Restore."""
        original = b"# original keep me\n"
        self.write_cron_file(original)
        self.write_stub(
            install_body=(
                'if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then\n'
                "    printf 'bad install args\\n' >&2\n"
                "    exit 97\n"
                "fi\n"
                "grep -v 'original keep me' \"$1\" > \"$FAKE_CRONTAB_FILE\"\n"
                "exit 0\n"
            )
        )
        proc = self.run_helper(
            self.append_args([LINE_A]), stdin=original.rstrip(b"\n")
        )
        self.assertEqual(proc.returncode, 15)
        backup = self.backup_path()
        text = self.assert_single_diag(proc, backup)
        self.assertIn("crontab " + shlex.quote(backup), text)
        self.assert_backup(original)
        self.assertEqual(self.read_cron_file(), (LINE_A + "\n").encode())
        self.assertEqual(len(self.install_calls()), 1)
        self.assertEqual(self.temp_leftovers(), [])

    def test_16_guard_rejects_bad_lines_via_cli_exit_13(self):
        """§7.1 Nr. 16 (CLI): angehaengte Zeile mit \\n oder \\r, Zeile ohne
        Marker, null --line-Argumente -> Exit 13, kein Schreibaufruf, kein
        Backup/Temp."""
        cases = (
            ("newline", self.append_args(["# midea-ieco-managed a\nb"])),
            ("carriage return", self.append_args(["# midea-ieco-managed a\r"])),
            ("missing marker", self.append_args(["0 * * * * /bin/true"])),
            ("zero lines", ["append", "--marker", MARKER_ARG]),
        )
        for label, args in cases:
            with self.subTest(label=label):
                calls = os.path.join(self.sandbox, f"calls-16-{label.replace(' ', '-')}.log")
                proc = self.run_helper(args, stdin=b"", env=self.env(FAKE_CALLS=calls))
                self.assertEqual(proc.returncode, 13)
                self.assert_single_diag(proc)
                # Kein crontab-Schreibaufruf.
                install_lines = [
                    line for line in self.calls_for(calls)
                    if line.startswith("install ") or line.startswith("dash ")
                ]
                self.assertEqual(install_lines, [])
                self.assertFalse(os.path.exists(self.backup_path()))
                self.assertEqual(self.temp_leftovers(), [])

    def test_16_guard_rejects_nul_in_process(self):
        """§7.1 Nr. 16 (NUL): NUL in einer angehaengten Zeile wird von der
        reinen Kandidatenpruefung abgelehnt (argv kann kein NUL
        transportieren; POSIX-execve verbietet es)."""
        with self.assertRaises(mc.GuardError) as ctx:
            mc.build_candidate(
                b"", ["# midea-ieco-managed \x00".encode()], MARKER
            )
        self.assertIn("NUL", str(ctx.exception))
        # Positiv-Gegenprobe derselben reinen Funktion.
        self.assertEqual(
            mc.build_candidate(b"", [LINE_A.encode()], MARKER),
            (LINE_A + "\n").encode(),
        )
        self.assertEqual(
            mc.build_candidate(b"alt\n", [LINE_A.encode()], MARKER),
            ("alt\n" + LINE_A + "\n").encode(),
        )
        # Die reine Funktion loest keinen crontab-Aufruf aus.
        self.assertEqual(self.calls(), [])

    def calls_for(self, path: str) -> list[str]:
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8", errors="replace") as f:
            return [line.rstrip("\n") for line in f]

    def test_17_lock_busy_exit_16_then_success_after_release(self):
        """§7.1 Nr. 17: Lock belegt -> Exit 16, kein Schreibaufruf; nach
        Freigabe laeuft derselbe Aufruf durch. Nach Prozessende blockiert die
        Lock-Datei nicht (Kernel-flock)."""
        os.makedirs(self.cache_dir, mode=0o700)
        os.chmod(self.cache_dir, 0o700)
        lock_path = os.path.join(self.cache_dir, "cron.lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
            self.assertEqual(proc.returncode, 16)
            self.assert_single_diag(proc)
            self.assertEqual(self.install_calls(), [])
            self.assertEqual(self.temp_leftovers(), [])
            self.assertFalse(os.path.exists(self.backup_path()))
            self.assertFalse(os.path.exists(self.cron_file))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # Nach Freigabe desselben Prozesses: Erfolg.
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read_cron_file(), (LINE_A + "\n").encode())

        # Nach Prozessende (ohne explizite Freigabe im Test) laeuft ein neuer
        # Prozess ebenfalls durch - kein Stale-Lock.
        proc = self.run_helper(
            self.append_args([LINE_B]), stdin=LINE_A.encode()
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            self.read_cron_file(), (LINE_A + "\n" + LINE_B + "\n").encode()
        )
        self.assertEqual(len(self.install_calls()), 2)

    def test_18_stale_temp_removed_after_lock(self):
        """§7.1 Nr. 18: Liegengebliebene cron.*.tmp im Cache werden nach dem
        Lock-Erwerb entfernt."""
        os.makedirs(self.cache_dir, mode=0o700)
        os.chmod(self.cache_dir, 0o700)
        stale = os.path.join(self.cache_dir, "cron.abc.tmp")
        with open(stale, "wb") as f:
            f.write(b"stale")
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(stale))
        self.assertEqual(self.temp_leftovers(), [])
        self.assert_backup(b"")

    def test_19_backup_failure_exit_13_leaves_no_temp(self):
        """§7.1 Nr. 19: Backup-Ziel crontab.bak ist ein Verzeichnis ->
        os.replace scheitert in Schritt 6 -> Exit 13, Detail nennt den
        Backup-Schritt/crontab.bak, kein Schreibaufruf, kein Temp-Rest."""
        os.makedirs(self.cache_dir, mode=0o700)
        os.chmod(self.cache_dir, 0o700)
        lock_path = os.path.join(self.cache_dir, "cron.lock")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(lock_fd, 0o600)
        os.close(lock_fd)
        backup = self.backup_path()
        os.mkdir(backup, 0o700)

        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "crontab.bak")
        self.assertEqual(self.install_calls(), [])
        self.assertEqual(self.temp_leftovers(), [])
        self.assertTrue(os.path.isdir(backup))
        self.assertEqual(
            sorted(os.listdir(self.cache_dir)),
            sorted(["cron.lock", "crontab.bak"]),
        )
        self.assertFalse(os.path.exists(self.cron_file))

    def test_20a_cache_resolution_xdg_wins(self):
        """§7.1 Nr. 20: XDG_CACHE_HOME gesetzt -> Backup/Lock dort."""
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assert_backup(b"", self.cache_dir)
        self.assertEqual(self.temp_leftovers(), [])
        self.assertFalse(
            os.path.exists(os.path.join(self.home, ".cache", "midea-ieco"))
        )

    def test_20b_cache_resolution_home_fallback(self):
        """§7.1 Nr. 20: nur HOME gesetzt (kein XDG_CACHE_HOME) ->
        Backup/Lock unter HOME/.cache/midea-ieco."""
        env = self.env()
        env.pop("XDG_CACHE_HOME")
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        home_cache = os.path.join(self.home, ".cache", "midea-ieco")
        self.assert_backup(b"", home_cache)
        self.assertTrue(
            os.path.isfile(os.path.join(home_cache, "cron.lock"))
        )
        self.assertEqual(self.temp_leftovers(home_cache), [])
        self.assertFalse(os.path.exists(self.cache_dir))

    def test_20c_relative_xdg_cache_home_is_ignored(self):
        """§7.1 Nr. 20 / Plan §10: leerer oder relativer XDG_CACHE_HOME wird
        wie 'nicht gesetzt' behandelt (HOME-Fallback)."""
        for value in ("", "relative/cache"):
            with self.subTest(value=value):
                env = self.env(XDG_CACHE_HOME=value)
                calls = os.path.join(self.sandbox, f"calls-20c-{len(value)}.log")
                env["FAKE_CALLS"] = calls
                cron_file = os.path.join(self.sandbox, f"cron-20c-{len(value)}.txt")
                env["FAKE_CRONTAB_FILE"] = cron_file
                proc = self.run_helper(
                    self.append_args([LINE_A]), stdin=b"", env=env
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                home_cache = os.path.join(self.home, ".cache", "midea-ieco")
                self.assert_backup(b"", home_cache)
                self.assertFalse(
                    os.path.exists(os.path.join(self.sandbox, "relative"))
                )

    def test_21a_existing_cache_dir_0755_becomes_0700(self):
        """§7.1 Nr. 21a: vorhandenes midea-ieco als 0755-Verzeichnis des
        eigenen Benutzers -> Modus wird auf 0700 gesetzt, Lauf erfolgreich."""
        os.makedirs(self.cache_dir, mode=0o755)
        os.chmod(self.cache_dir, 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(self.cache_dir).st_mode), 0o755)
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assert_cache_0700()
        self.assert_backup(b"")
        self.assertEqual(self.temp_leftovers(), [])
        self.assertEqual(len(self.install_calls()), 1)

    def test_21b_existing_cache_dir_symlink_exit_13(self):
        """§7.1 Nr. 21b: midea-ieco ist ein Symlink -> Exit 13, kein
        crontab-Aufruf, Ziel unveraendert."""
        target = os.path.join(self.sandbox, "symlink-target")
        os.makedirs(target, mode=0o700)
        os.chmod(target, 0o700)
        os.symlink(target, self.cache_dir)
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "symlink")
        self.assertEqual(self.calls(), [])
        self.assertEqual(os.listdir(target), [])
        self.assertTrue(os.path.islink(self.cache_dir))
        self.assertFalse(os.path.exists(self.cron_file))

    def test_21c_owner_check_in_process(self):
        """§7.1 Nr. 21b (Eigentuemerpruefung): st_uid != euid wird in-process
        per injiziertem euid geprueft (Testlauf kann keinen fremden Besitzer
        anlegen)."""
        owned = os.path.join(self.sandbox, "owned-cache")
        os.makedirs(owned, mode=0o700)
        os.chmod(owned, 0o700)
        with self.assertRaises(mc.GuardError) as ctx:
            mc.prepare_cache_dir(owned, euid=os.geteuid() + 1)
        self.assertIn("owned by uid", str(ctx.exception))
        # Gegenprobe mit echtem euid.
        mc.prepare_cache_dir(owned)
        self.assertEqual(self.calls(), [])

    def test_append_reads_stdin_before_lock_acquire(self):
        """K3: append liest stdin vollstaendig VOR dem Lock-Erwerb - bei
        fruehem Abbruch (Exit 16 Lock belegt, Exit 13 ohne --line) bekommt der
        Produzent kein SIGPIPE (endet 0, kein BrokenPipeError)."""
        size = 512 * 1024
        big = os.path.join(self.sandbox, "producer.bin")
        with open(big, "wb") as f:
            f.write(b"x" * size)

        def run_with_producer(tag, args):
            status = os.path.join(self.sandbox, f"producer-{tag}.status")
            script = (
                f"cat {shlex.quote(big)}\n"
                f"printf '%s' \"$?\" > {shlex.quote(status)}\n"
            )
            env = self.env()
            proc = subprocess.Popen(
                [sys.executable, mc.__file__, *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=self.sandbox,
            )
            self.assertIsNotNone(proc.stdin)
            writer = subprocess.Popen(
                ["/bin/sh", "-c", script],
                stdin=subprocess.DEVNULL,
                stdout=proc.stdin,
                stderr=subprocess.PIPE,
                env=env,
                cwd=self.sandbox,
            )
            proc.stdin.close()
            # Python 3.11/3.12 flushen in communicate() ein geschlossenes
            # stdin und werfen ValueError ("flush of closed file"); 3.13+
            # faengt das ab. None verhindert den Zugriff auf allen Versionen.
            proc.stdin = None
            writer.communicate(timeout=30)
            out, err = proc.communicate(timeout=30)
            with open(status, encoding="utf-8") as f:
                producer_status = f.read()
            return proc.returncode, out, err, producer_status

        # Fall 1: Lock belegt -> Exit 16, Produzent endet 0.
        os.makedirs(self.cache_dir, mode=0o700)
        os.chmod(self.cache_dir, 0o700)
        lock_path = os.path.join(self.cache_dir, "cron.lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc, out, err, producer_status = run_with_producer(
                "lock", self.append_args([LINE_A])
            )
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(rc, 16)
        self.assertEqual(producer_status, "0")
        self.assertEqual(err, b"")
        self.assertTrue(out.strip())

        # Fall 2: Guard-Fehler ohne --line -> Exit 13, Produzent endet 0.
        # Der Bestand entspricht dem Snapshot, damit der Abbruch wirklich erst
        # im Guard (Schritt 5) und nicht schon am CAS (Schritt 4) erfolgt.
        self.write_cron_file(b"x" * size)
        rc, out, err, producer_status = run_with_producer(
            "guard", ["append", "--marker", MARKER_ARG]
        )
        self.assertEqual(rc, 13)
        self.assertEqual(producer_status, "0")
        self.assertEqual(err, b"")
        self.assertTrue(out.strip())


if __name__ == "__main__":
    unittest.main()
