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

import contextlib
import errno
import fcntl
import io
import os
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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
# Zusaetzlich den absoluten Host-XDG_CACHE_HOME-Cache ueberwachen (kann vom
# HOME-Cache abweichen); leere/relative Werte werden ignoriert.
_HOST_XDG = os.environ.get("XDG_CACHE_HOME", "")
_REAL_XDG_CACHE = (
    os.path.join(_HOST_XDG, "midea-ieco")
    if _HOST_XDG and os.path.isabs(_HOST_XDG)
    else None
)
_REAL_XDG_SNAPSHOT = None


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
    global _REAL_CACHE_SNAPSHOT, _REAL_XDG_SNAPSHOT
    _REAL_CACHE_SNAPSHOT = _snapshot_tree(_REAL_CACHE)
    if _REAL_XDG_CACHE is not None:
        _REAL_XDG_SNAPSHOT = _snapshot_tree(_REAL_XDG_CACHE)


def tearDownModule():
    now = _snapshot_tree(_REAL_CACHE)
    if now != _REAL_CACHE_SNAPSHOT:
        raise AssertionError(
            f"Ein Test hat das ECHTE Cache-Verzeichnis {_REAL_CACHE} veraendert "
            f"(vorher {_REAL_CACHE_SNAPSHOT}, nachher {now}) - HOME/"
            "XDG_CACHE_HOME sind nicht auf die Sandbox gepinnt."
        )
    if _REAL_XDG_CACHE is not None:
        now_xdg = _snapshot_tree(_REAL_XDG_CACHE)
        if now_xdg != _REAL_XDG_SNAPSHOT:
            raise AssertionError(
                f"Ein Test hat das ECHTE XDG-Cache-Verzeichnis "
                f"{_REAL_XDG_CACHE} veraendert (vorher {_REAL_XDG_SNAPSHOT}, "
                f"nachher {now_xdg}) - XDG_CACHE_HOME ist nicht auf die "
                "Sandbox gepinnt."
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

    def start_helper_with_stdin(self, args, stdin: bytes, env):
        """Startet den Helfer asynchron (stdin wird geschrieben und
        geschlossen); fuer FIFO-/Signal-synchronisierte Tests."""
        proc = subprocess.Popen(
            [sys.executable, mc.__file__, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=self.sandbox,
        )
        self.assertIsNotNone(proc.stdin)
        proc.stdin.write(stdin)
        proc.stdin.flush()
        proc.stdin.close()
        # Workaround fuer Python 3.11/3.12 (geschlossenes stdin in
        # communicate); siehe Kommentar beim stdin-before-lock-Test.
        proc.stdin = None
        return proc

    def wait_fifo_ready(self, path: str, timeout: float = 15.0) -> bytes:
        """Liest blockierend (mit Timeout) eine Ready-Meldung aus der FIFO;
        Timeout ist ein Testfehler, kein Haenger."""
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            ready, _, _ = select.select([fd], [], [], timeout)
            self.assertTrue(
                ready, f"FIFO {path} wurde nicht innerhalb von {timeout}s bereit"
            )
            data = os.read(fd, 4096)
            self.assertIn(b"ready", data, f"unerwartete FIFO-Nachricht: {data!r}")
            return data
        finally:
            os.close(fd)

    def pid_alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def read_pid_file(self, path: str) -> int:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip())

    def kill_quiet(self, pid: int) -> None:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    @contextlib.contextmanager
    def _signal_test_env(self):
        """Sichert Signalhandler/Dispositionen und die Thread-Signalmaske des
        Testprozesses und stellt beides im finally wieder her (jeder
        Signal-Subfall laeuft auf sauberem Zustand, nicht auf dem
        Once/SIG_IGN-Zustand eines vorherigen Subfalls).

        Reihenfolge beim Verlassen: zuerst SIGINT/SIGTERM/SIGQUIT auf SIG_IGN
        und alle drei entsperren, damit offene blockierte Signale verworfen
        werden; erst danach alte Maske und alte Handler wiederherstellen.
        Linux verwirft ein blockiertes Signal trotz SIG_IGN nicht
        (sig_ignored() liefert fuer blockierte Signale false) und haelt es
        pending; beim Entsperren nach Handler-Restore wuerde es sonst an den
        wiederhergestellten Default-Handler zugestellt (Prozess
        'Terminated')."""
        sigs = (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT)
        old_handlers = {sig: signal.getsignal(sig) for sig in sigs}
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
        try:
            yield
        finally:
            for sig in sigs:
                signal.signal(sig, signal.SIG_IGN)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, set(sigs))
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
            for sig in sigs:
                signal.signal(sig, old_handlers[sig])

    def _inprocess_cmd_append(self, argv, stdin: bytes = b""):
        """Ruft mc.cmd_append in-process mit gepinntem stdin/stdout/stderr
        auf und liefert (rc, stdout_bytes, stderr_bytes). SystemExit und
        andere Exceptions werden nicht gefangen."""
        stdin_obj = mock.Mock()
        stdin_obj.buffer = io.BytesIO(stdin)
        stdout_obj = mock.Mock()
        stdout_obj.buffer = io.BytesIO()
        stderr_obj = mock.Mock()
        stderr_obj.buffer = io.BytesIO()
        with mock.patch.object(sys, "stdin", stdin_obj), \
                mock.patch.object(sys, "stdout", stdout_obj), \
                mock.patch.object(sys, "stderr", stderr_obj):
            rc = mc.cmd_append(list(argv))
        return rc, stdout_obj.buffer.getvalue(), stderr_obj.buffer.getvalue()

    def assert_fd_gone(self, fd: int) -> None:
        with self.assertRaises(OSError) as ctx:
            os.fstat(fd)
        self.assertEqual(ctx.exception.errno, errno.EBADF)

    def assert_lock_free(self, cache_dir: str) -> None:
        """Probe: der Kernel-Lock auf cron.lock ist frei (LOCK_EX|LOCK_NB)."""
        lock_path = os.path.join(cache_dir, "cron.lock")
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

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
        Header-Kommentarzeilen -> Erfolg. Synthetische Header-Toleranz:
        Header werden nur von Implementierungen ausgegeben, die sie in `-l`
        zeigen (ungepatchtes Vixie, Debian mit CRONTAB_NOHEADER=N, roher
        Spool), nicht von Apple/macOS, Debian-Default oder openSUSE-cronie."""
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
        # Die reine Funktion loest keinen Prozessstart aus - weder ueber den
        # Popen-Wrapper noch ueber einen direkten subprocess.run-Aufruf.
        with mock.patch.object(
            mc.subprocess, "Popen",
            side_effect=AssertionError("unexpected subprocess"),
        ), mock.patch.object(
            mc.subprocess, "run",
            side_effect=AssertionError("unexpected subprocess"),
        ):
            self.assertEqual(
                mc.build_candidate(b"", [LINE_A.encode()], MARKER),
                (LINE_A + "\n").encode(),
            )
            with self.assertRaises(mc.GuardError):
                mc.build_candidate(
                    b"", ["# midea-ieco-managed \x00".encode()], MARKER
                )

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
        """§7.1 Nr. 21b (Eigentuemerpruefung, nicht vakuos): der Parent-Guard
        nutzt den echten euid (Elternpfad self.sandbox 0700); nur die
        Blatt-fstat-Pruefung wird per injiziertem euid (geteuid()+1) mit
        fremdem Besitzer konfrontiert. Meldung nennt Cache-Pfad, "owned by
        uid" und den erwarteten euid - nicht "parent directory". Erfolgsfall:
        Parent-fd ist bereits geschlossen, der zurueckgegebene Leaf-fd wird
        vom Test geschlossen (beide fds gepinnt). fchmod-Fehlerpfad und
        GuardError-Pfad mit werfendem os.close-Spy schliessen beide fds und
        erhalten die Original-Exception; kein Prozessstart (Popen+run-Mock-
        Guards)."""
        owned_parent = os.path.join(self.sandbox, "owned-parent")
        owned = os.path.join(owned_parent, "owned-cache")
        os.makedirs(owned, mode=0o700)
        os.chmod(owned_parent, 0o700)
        os.chmod(owned, 0o700)

        real_open = os.open
        real_close = os.close

        def trace_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            opened.append((path, fd))
            return fd

        def make_close_spy(closed):
            def spy(fd):
                closed.append(fd)
                return real_close(fd)
            return spy

        def assert_fd_closed(fd):
            with self.assertRaises(OSError) as fd_ctx:
                os.fstat(fd)
            self.assertEqual(fd_ctx.exception.errno, errno.EBADF)

        # 1) Erfolgsfall + Gegenprobe mit echtem euid: Parent-fd zu, Leaf-fd
        #    zurueckgegeben und vom Test geschlossen.
        opened = []
        closed = []
        with mock.patch.object(
            mc.subprocess, "Popen",
            side_effect=AssertionError("unexpected subprocess"),
        ), mock.patch.object(
            mc.subprocess, "run",
            side_effect=AssertionError("unexpected subprocess"),
        ), mock.patch.object(mc.os, "open", side_effect=trace_open), \
                mock.patch.object(
                    mc.os, "close", side_effect=make_close_spy(closed)
                ):
            leaf_fd = mc.open_cache_dir(owned)
            real_close(leaf_fd)
        self.assertEqual(opened[-1], ("owned-cache", leaf_fd))
        self.assertIn(leaf_fd, closed)
        for _path, parent_fd in opened[:-1]:
            self.assertIn(parent_fd, closed)
            assert_fd_closed(parent_fd)
        assert_fd_closed(leaf_fd)
        self.assertEqual(self.calls(), [])

        # 2) Fremder Besitzer per injiziertem euid: GuardError nennt den
        #    Cache-Pfad (nicht "parent directory"), "owned by uid" und den
        #    erwarteten euid; Parent- und Leaf-fd werden geschlossen.
        opened = []
        closed = []
        with mock.patch.object(mc.os, "open", side_effect=trace_open), \
                mock.patch.object(
                    mc.os, "close", side_effect=make_close_spy(closed)
                ):
            with self.assertRaises(mc.GuardError) as ctx:
                mc.open_cache_dir(owned, euid=os.geteuid() + 1)
        msg = str(ctx.exception)
        self.assertIn("owned-cache", msg)
        self.assertNotIn("parent directory", msg)
        self.assertIn("owned by uid", msg)
        self.assertIn(str(os.geteuid() + 1), msg)
        opened_fds = [fd for _path, fd in opened]
        self.assertGreaterEqual(len(opened_fds), 2)
        for fd in opened_fds:
            self.assertIn(fd, closed)
            assert_fd_closed(fd)

        # 3) fchmod-Fehler via Mock: GuardError, Parent- und Leaf-fd zu.
        opened = []
        closed = []
        with mock.patch.object(mc.os, "open", side_effect=trace_open), \
                mock.patch.object(
                    mc.os, "close", side_effect=make_close_spy(closed)
                ), mock.patch.object(
                    mc.os, "fchmod",
                    side_effect=PermissionError(1, "fchmod denied"),
                ):
            with self.assertRaises(mc.GuardError) as ctx:
                mc.open_cache_dir(owned)
        self.assertIn("0700", str(ctx.exception))
        opened_fds = [fd for _path, fd in opened]
        self.assertGreaterEqual(len(opened_fds), 2)
        for fd in opened_fds:
            self.assertIn(fd, closed)
            assert_fd_closed(fd)

        # 4) Werfender os.close-Spy (PermissionError) auf dem GuardError-Pfad:
        #    Original-GuardError/Diagnose bleibt erhalten, kein Traceback.
        opened = []
        opened_fds = []

        def trace_open_flat(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            opened_fds.append(fd)
            return fd

        def boom_close(fd):
            raise PermissionError(1, "close denied")

        with mock.patch.object(mc.os, "open", side_effect=trace_open_flat), \
                mock.patch.object(mc.os, "close", side_effect=boom_close):
            with self.assertRaises(mc.GuardError) as ctx:
                mc.open_cache_dir(owned, euid=os.geteuid() + 1)
        self.assertIn("owned by uid", str(ctx.exception))
        self.assertIn("owned-cache", str(ctx.exception))
        # Aufraeumen mit echtem close (der Spy hat sie nicht geschlossen).
        for fd in opened_fds:
            try:
                real_close(fd)
            except OSError:
                pass

    # -- Neue Tests 22-39 (Plan §7.1) ---------------------------------------

    def test_22_build_candidate_preserves_raw_existing_bytes(self):
        """§7.1 Nr. 22 (Rohbyte-Erhalt, rein in-process): b"job1\\n\\n\\n"
        bleibt erhalten + Zeile; b"job1" bekommt genau einen finalen Newline;
        b"\\n\\n" bleibt erhalten; b"" erzeugt keine fuehrende Leerzeile;
        Marker-/NUL-Guards; leerer Marker -> GuardError "marker must not be
        empty". Kein Prozessstart."""
        added = LINE_A.encode() + b"\n"
        cases = (
            (b"job1\n\n\n", b"job1\n\n\n" + added),
            (b"job1", b"job1\n" + added),
            (b"\n\n", b"\n\n" + added),
            (b"", added),
            (b"job1\n", b"job1\n" + added),
        )
        for existing, expected in cases:
            with self.subTest(existing=existing):
                self.assertEqual(
                    mc.build_candidate(existing, [LINE_A.encode()], MARKER),
                    expected,
                )
        with mock.patch.object(
            mc.subprocess, "Popen",
            side_effect=AssertionError("unexpected subprocess"),
        ), mock.patch.object(
            mc.subprocess, "run",
            side_effect=AssertionError("unexpected subprocess"),
        ):
            with self.assertRaises(mc.GuardError) as ctx:
                mc.build_candidate(b"", [LINE_A.encode()], b"")
            self.assertEqual(str(ctx.exception), "marker must not be empty")
            with self.assertRaises(mc.GuardError) as ctx:
                mc.build_candidate(
                    b"", ["# midea-ieco-managed \x00".encode()], MARKER
                )
            self.assertIn("NUL", str(ctx.exception))
            with self.assertRaises(mc.GuardError) as ctx:
                mc.build_candidate(b"", [b"ohne marker"], MARKER)
            self.assertIn("missing the marker", str(ctx.exception))
            with self.assertRaises(mc.GuardError) as ctx:
                mc.build_candidate(b"", [], MARKER)
            self.assertIn("no --line", str(ctx.exception))
            with self.assertRaises(mc.GuardError) as ctx:
                mc.build_candidate(b"", [LINE_A.encode()], b"bad\nmarker")
            self.assertIn("forbidden control character", str(ctx.exception))

    def test_23_append_raw_existing_and_backup(self):
        """§7.1 Nr. 23: Fall A (Default-Fake kopiert roh): Bestand
        b"job1\\n\\n\\n", Snapshot b"job1" (wie bash $()) -> Exit 0, CRON_FILE
        = Rohbytes + Zeile, Backup roh 0600, Readback enthaelt Leerzeilen,
        genau ein Install-Aufruf; b"job1" -> b"job1\\n" + Zeile. Fall B
        (Readback gefiltert, Install roh): -l Aufruf 3 liefert Inhalt ohne
        Leerzeilen (grep -v '^$') -> Exit 0 beweist das Ignorieren leerer
        Zeilen in count_missing_lines; CRON_FILE bleibt roh + Zeile."""
        # Fall A1: abschliessende Leerzeilen erhalten.
        raw = b"job1\n\n\n"
        self.write_cron_file(raw)
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"job1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(
            self.read_cron_file(), raw + (LINE_A + "\n").encode()
        )
        self.assert_backup(raw)
        self.assertEqual(len(self.install_calls()), 1)
        self.assertEqual(self.temp_leftovers(), [])
        # Readback enthielt die Leerzeilen (Fake kopierte roh).
        self.assert_cache_0700()

        # Fall A2: fehlender finaler Newline wird genau einmal ergaenzt.
        old = os.path.join(self.sandbox, f"calls-23a2-{os.getpid()}.log")
        cron2 = os.path.join(self.sandbox, "cron-23a2.txt")
        with open(cron2, "wb") as f:
            f.write(b"job1")
        proc = self.run_helper(
            self.append_args([LINE_A]),
            stdin=b"job1",
            env=self.env(
                FAKE_CALLS=old,
                FAKE_CRONTAB_FILE=cron2,
                XDG_CACHE_HOME=os.path.join(self.sandbox, "xdg-23a2"),
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        with open(cron2, "rb") as f:
            self.assertEqual(f.read(), b"job1\n" + (LINE_A + "\n").encode())
        self.assert_backup(b"job1", os.path.join(self.sandbox, "xdg-23a2", "midea-ieco"))
        self.assertEqual(self.temp_leftovers(os.path.join(self.sandbox, "xdg-23a2", "midea-ieco")), [])

        # Fall B: Readback (Aufruf 3) filtert Leerzeilen; Install roh.
        counter = os.path.join(self.sandbox, "counter-23b")
        list_body = (
            "n=0\n"
            'if [ -f "$FAKE_COUNTER" ]; then n=$(cat "$FAKE_COUNTER"); fi\n'
            "n=$((n + 1))\n"
            'printf \'%s\\n\' "$n" > "$FAKE_COUNTER"\n'
            'if [ "$n" -le 2 ]; then\n'
            '    cat "$FAKE_CRONTAB_FILE"\n'
            "else\n"
            '    grep -v \'^$\' "$FAKE_CRONTAB_FILE"\n'
            "fi\n"
            "exit 0\n"
        )
        self.write_stub(list_body=list_body)
        raw_b = b"job1\n\n\n"
        cron_b = os.path.join(self.sandbox, "cron-23b.txt")
        xdg_b = os.path.join(self.sandbox, "xdg-23b")
        calls_b = os.path.join(self.sandbox, "calls-23b.log")
        with open(cron_b, "wb") as f:
            f.write(raw_b)
        proc = self.run_helper(
            self.append_args([LINE_A]),
            stdin=b"job1",
            env=self.env(
                FAKE_COUNTER=counter,
                FAKE_CRONTAB_FILE=cron_b,
                XDG_CACHE_HOME=xdg_b,
                FAKE_CALLS=calls_b,
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, b"")
        with open(cron_b, "rb") as f:
            self.assertEqual(f.read(), raw_b + (LINE_A + "\n").encode())
        cache_b = os.path.join(xdg_b, "midea-ieco")
        self.assert_backup(raw_b, cache_b)
        installs = [
            line for line in self.calls_for(calls_b)
            if line.startswith("install ")
        ]
        self.assertEqual(len(installs), 1)
        self.assertEqual(self.temp_leftovers(cache_b), [])

    def test_24_sigterm_sigint_sigquit_during_install_clean_exit(self):
        """§7.1 Nr. 24: Synchronisiert ueber PID-Datei + FIFO (Writer schliesst
        vor dem Sleep); Fake-Install schlaeft gebunden (exec sleep). Je ein
        Signal (SIGTERM/SIGINT/SIGQUIT) -> Exit 143/130/131, stderr leer,
        CRON_FILE unveraendert, keine cron.*.tmp, Backup roh, Fake-PID nach
        Prozessende weg (kill/ wait im Popen-Wrapper), Lock frei (flock-Probe
        + frischer append). Cleanup killt PID/FIFO auch bei Fehlern."""
        original = b"# original\n"
        for sig, expected_rc in (
            (signal.SIGTERM, 143),
            (signal.SIGINT, 130),
            (signal.SIGQUIT, 131),
        ):
            sig_name = signal.Signals(sig).name
            with self.subTest(signal=sig_name):
                tag = sig_name.lower()
                xdg = os.path.join(self.sandbox, f"xdg-24-{tag}")
                cache = os.path.join(xdg, "midea-ieco")
                cron_file = os.path.join(self.sandbox, f"cron-24-{tag}.txt")
                calls = os.path.join(self.sandbox, f"calls-24-{tag}.log")
                fifo = os.path.join(self.sandbox, f"fifo-24-{tag}")
                pidfile = os.path.join(self.sandbox, f"pid-24-{tag}")
                with open(cron_file, "wb") as f:
                    f.write(original)
                os.mkfifo(fifo, 0o600)
                self.write_stub(
                    install_body=(
                        'printf \'%s\\n\' "$$" > "$FAKE_PIDFILE"\n'
                        'printf \'ready\\n\' > "$FAKE_FIFO"\n'
                        "exec /bin/sleep 30\n"
                    )
                )
                env = self.env(
                    XDG_CACHE_HOME=xdg,
                    FAKE_CRONTAB_FILE=cron_file,
                    FAKE_CALLS=calls,
                    FAKE_FIFO=fifo,
                    FAKE_PIDFILE=pidfile,
                )
                proc = self.start_helper_with_stdin(
                    self.append_args([LINE_A]),
                    original.rstrip(b"\n"),
                    env,
                )
                fake_pid = None
                try:
                    self.wait_fifo_ready(fifo)
                    fake_pid = self.read_pid_file(pidfile)
                    self.assertTrue(self.pid_alive(fake_pid))
                    os.kill(proc.pid, sig)
                    out, err = proc.communicate(timeout=30)
                    self.assertEqual(
                        proc.returncode, expected_rc,
                        f"stdout={out!r} stderr={err!r}",
                    )
                    self.assertEqual(out, b"")
                    self.assertEqual(err, b"")
                    with open(cron_file, "rb") as f:
                        self.assertEqual(f.read(), original)
                    self.assertEqual(self.temp_leftovers(cache), [])
                    backup = os.path.join(cache, "crontab.bak")
                    self.assertTrue(os.path.isfile(backup))
                    self.assertEqual(
                        stat.S_IMODE(os.stat(backup).st_mode), 0o600
                    )
                    with open(backup, "rb") as f:
                        self.assertEqual(f.read(), original)
                    self.assertFalse(
                        self.pid_alive(fake_pid),
                        f"Fake-Kind {fake_pid} lebt noch (nicht gekillt/geerntet)",
                    )
                    self.assert_lock_free(cache)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            pass
                    if fake_pid is not None:
                        self.kill_quiet(fake_pid)
                    for path in (fifo, pidfile):
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                # Frischer append mit zurueckgesetztem Stub: Lock frei, kein
                # Rest-Zustand.
                self.write_stub()
                calls2 = os.path.join(self.sandbox, f"calls-24-{tag}-2.log")
                env2 = self.env(
                    XDG_CACHE_HOME=xdg,
                    FAKE_CRONTAB_FILE=cron_file,
                    FAKE_CALLS=calls2,
                )
                proc2 = self.run_helper(
                    self.append_args([LINE_A]), stdin=original.rstrip(b"\n"),
                    env=env2,
                )
                self.assertEqual(
                    proc2.returncode, 0, proc2.stdout + proc2.stderr
                )
                with open(cron_file, "rb") as f:
                    self.assertEqual(
                        f.read(), original + (LINE_A + "\n").encode()
                    )
                self.assertEqual(self.temp_leftovers(cache), [])

    def test_25_signal_during_readback_exit_clean(self):
        """§7.1 Nr. 25: -l Aufrufe 1/2 = Bestand, Aufruf 3 (Readback)
        synchronisiert per FIFO (Writer schliesst) + PID-Datei und schlaeft
        gebunden; SIGTERM -> Exit 143, stderr leer, CRON_FILE enthaelt die
        neue Zeile (Installation bereits erfolgt), keine Temp; danach Fake-PID
        weg (Reap/ESRCH) und Lock-Freiheit nach dem Reap explizit geprueft
        (flock-Probe + frischer append mit zurueckgesetztem Stub und
        Snapshot). Cleanup killt PID/FIFO auch bei Fehlschlag."""
        original = b"# original keep\n"
        xdg = os.path.join(self.sandbox, "xdg-25")
        cache = os.path.join(xdg, "midea-ieco")
        cron_file = os.path.join(self.sandbox, "cron-25.txt")
        calls = os.path.join(self.sandbox, "calls-25.log")
        counter = os.path.join(self.sandbox, "counter-25")
        fifo = os.path.join(self.sandbox, "fifo-25")
        pidfile = os.path.join(self.sandbox, "pid-25")
        with open(cron_file, "wb") as f:
            f.write(original)
        os.mkfifo(fifo, 0o600)
        list_body = (
            "n=0\n"
            'if [ -f "$FAKE_COUNTER" ]; then n=$(cat "$FAKE_COUNTER"); fi\n'
            "n=$((n + 1))\n"
            'printf \'%s\\n\' "$n" > "$FAKE_COUNTER"\n'
            'if [ "$n" -le 2 ]; then\n'
            '    cat "$FAKE_CRONTAB_FILE"\n'
            "    exit 0\n"
            "fi\n"
            'printf \'%s\\n\' "$$" > "$FAKE_PIDFILE"\n'
            'printf \'ready\\n\' > "$FAKE_FIFO"\n'
            "exec /bin/sleep 30\n"
        )
        self.write_stub(list_body=list_body)
        env = self.env(
            XDG_CACHE_HOME=xdg,
            FAKE_CRONTAB_FILE=cron_file,
            FAKE_CALLS=calls,
            FAKE_COUNTER=counter,
            FAKE_FIFO=fifo,
            FAKE_PIDFILE=pidfile,
        )
        proc = self.start_helper_with_stdin(
            self.append_args([LINE_A]), original.rstrip(b"\n"), env
        )
        fake_pid = None
        try:
            self.wait_fifo_ready(fifo)
            fake_pid = self.read_pid_file(pidfile)
            os.kill(proc.pid, signal.SIGTERM)
            out, err = proc.communicate(timeout=30)
            self.assertEqual(
                proc.returncode, 143, f"stdout={out!r} stderr={err!r}"
            )
            self.assertEqual(out, b"")
            self.assertEqual(err, b"")
            with open(cron_file, "rb") as f:
                self.assertEqual(
                    f.read(), original + (LINE_A + "\n").encode()
                )
            self.assertEqual(self.temp_leftovers(cache), [])
            backup = os.path.join(cache, "crontab.bak")
            with open(backup, "rb") as f:
                self.assertEqual(f.read(), original)
            self.assertEqual(
                stat.S_IMODE(os.stat(backup).st_mode), 0o600
            )
            self.assertFalse(
                self.pid_alive(fake_pid),
                f"Fake-Kind {fake_pid} lebt noch (nicht gekillt/geerntet)",
            )
            self.assert_lock_free(cache)
        finally:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            if fake_pid is not None:
                self.kill_quiet(fake_pid)
            for path in (fifo, pidfile, counter):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        # Frischer append mit zurueckgesetztem Stub und normalisiertem
        # Snapshot -> Exit 0.
        self.write_stub()
        calls2 = os.path.join(self.sandbox, "calls-25-2.log")
        env2 = self.env(
            XDG_CACHE_HOME=xdg,
            FAKE_CRONTAB_FILE=cron_file,
            FAKE_CALLS=calls2,
        )
        with open(cron_file, "rb") as f:
            snapshot = f.read().rstrip(b"\n")
        proc2 = self.run_helper(
            self.append_args([LINE_B]), stdin=snapshot, env=env2
        )
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(self.temp_leftovers(cache), [])

    def test_26_readback_read_error_exit_17(self):
        """§7.1 Nr. 26: -l Aufruf 1/2 = Bestand, Aufruf 3 = Stderr
        "permission denied" + rc 1 -> Exit 17, eine Diagnosezeile mit
        "readback failed", Backup-Pfad und "crontab <quoted backup>", Backup
        roh 0600, kein Auto-Restore, genau ein Installationsaufruf, keine
        Temp."""
        original = b"# bestehend\n"
        counter = os.path.join(self.sandbox, "counter-26")
        list_body = (
            "n=0\n"
            'if [ -f "$FAKE_COUNTER" ]; then n=$(cat "$FAKE_COUNTER"); fi\n'
            "n=$((n + 1))\n"
            'printf \'%s\\n\' "$n" > "$FAKE_COUNTER"\n'
            'if [ "$n" -le 2 ]; then\n'
            '    cat "$FAKE_CRONTAB_FILE"\n'
            "    exit 0\n"
            "fi\n"
            "printf 'permission denied\\n' >&2\n"
            "exit 1\n"
        )
        self.write_stub(list_body=list_body)
        self.write_cron_file(original)
        proc = self.run_helper(
            self.append_args([LINE_A]),
            stdin=original.rstrip(b"\n"),
            env=self.env(FAKE_COUNTER=counter),
        )
        self.assertEqual(proc.returncode, 17)
        backup = self.backup_path()
        text = self.assert_single_diag(proc, "readback failed")
        self.assertIn(backup, text)
        self.assertIn("crontab " + shlex.quote(backup), text)
        self.assertIn("permission denied", text)
        self.assert_backup(original)
        # Kein Auto-Restore: die Installation bleibt stehen.
        self.assertEqual(
            self.read_cron_file(), original + (LINE_A + "\n").encode()
        )
        self.assertEqual(len(self.install_calls()), 1)
        self.assertEqual(self.temp_leftovers(), [])

    def test_27_install_exec_oserror_exit_14(self):
        """§7.1 Nr. 27 (hermetisch): PATH nur Sandbox-bin (kein /bin, kein
        /usr/bin); Fake mit absolutem Shebang und absoluten Befehlen loescht
        sich beim zweiten -l selbst; danach findet der Helfer beim
        Installationsaufruf kein crontab mehr -> FileNotFoundError -> Exit
        14, Diagnose "crontab could not be executed", Backup vorhanden, keine
        Temp, Original unveraendert, 0 Installationsaufrufe."""
        original = b"# hermetisch\n"
        self.write_cron_file(original)
        counter = os.path.join(self.sandbox, "counter-27")
        calls = os.path.join(self.sandbox, "calls-27.log")
        stub = os.path.join(self.bin_dir, "crontab")
        script = (
            "#!/bin/sh\n"
            'if [ "${1-}" = "-l" ]; then\n'
            "    n=0\n"
            '    if [ -f "$FAKE_COUNTER" ]; then n=$(/bin/cat "$FAKE_COUNTER"); fi\n'
            "    n=$((n + 1))\n"
            '    printf \'%s\\n\' "$n" > "$FAKE_COUNTER"\n'
            '    printf \'list LC_ALL=%s\\n\' "${LC_ALL-}" >> "$FAKE_CALLS"\n'
            '    if [ -f "$FAKE_CRONTAB_FILE" ]; then /bin/cat "$FAKE_CRONTAB_FILE"; fi\n'
            '    if [ "$n" -eq 2 ]; then /bin/rm -f "$0"; fi\n'
            "    exit 0\n"
            "fi\n"
            "printf 'install %s\\n' \"${1-}\" >> \"$FAKE_CALLS\"\n"
            "exit 0\n"
        )
        with open(stub, "w", encoding="utf-8") as f:
            f.write(script)
        os.chmod(stub, 0o755)
        env = self.env(
            PATH=self.bin_dir,
            FAKE_COUNTER=counter,
            FAKE_CALLS=calls,
        )
        proc = self.run_helper(
            self.append_args([LINE_A]),
            stdin=original.rstrip(b"\n"),
            env=env,
        )
        self.assertEqual(proc.returncode, 14)
        self.assert_single_diag(proc, "crontab could not be executed")
        self.assertFalse(
            os.path.exists(stub), "Fake haette sich selbst loeschen muessen"
        )
        self.assert_backup(original)
        self.assertEqual(self.read_cron_file(), original)
        self.assertEqual(self.temp_leftovers(), [])
        install_lines = [
            line for line in self.calls_for(calls)
            if line.startswith("install ")
        ]
        self.assertEqual(install_lines, [])

    def test_28_cli_argument_errors(self):
        """§7.1 Nr. 28: [] / bogus / read x -> rc 2 stderr usage; append mit
        fehlenden/doppelten/unbekannten Args -> rc 13, eine Diagnosezeile,
        0 crontab-Aufrufe, kein Cache/Lock/Backup/Temp; --marker "" wird
        bereits in parse_append_args abgelehnt -> rc 13, eine Diagnosezeile
        "marker must not be empty", 0 crontab-Aufrufe, KEIN Cache-/Lock-
        Verzeichnis, kein Backup/Temp, CRON_FILE unveraendert."""
        original = b"# bleibt\n"
        self.write_cron_file(original)
        usage_cases = ([], ["bogus"], ["read", "x"])
        for index, args in enumerate(usage_cases):
            with self.subTest(args=args):
                calls = os.path.join(self.sandbox, f"calls-28-usage-{index}.log")
                proc = self.run_helper(
                    list(args), stdin=b"", env=self.env(FAKE_CALLS=calls)
                )
                self.assertEqual(proc.returncode, 2)
                self.assertTrue(proc.stderr.strip())
                self.assertEqual(proc.stdout, b"")
                self.assertEqual(self.calls_for(calls), [])
        guard_cases = (
            ["append"],
            ["append", "--line", "x"],
            ["append", "--marker"],
            ["append", "--marker", "m", "--marker", "m"],
            ["append", "--marker", "m", "--line"],
            ["append", "--marker", "m", "--bogus"],
        )
        for index, args in enumerate(guard_cases):
            with self.subTest(args=args):
                calls = os.path.join(self.sandbox, f"calls-28-guard-{index}.log")
                proc = self.run_helper(
                    args, stdin=b"", env=self.env(FAKE_CALLS=calls)
                )
                self.assertEqual(proc.returncode, 13)
                self.assert_single_diag(proc)
                self.assertEqual(self.calls_for(calls), [])
                self.assertFalse(os.path.exists(self.cache_dir))
                self.assertFalse(os.path.exists(self.backup_path()))
                self.assertEqual(self.temp_leftovers(), [])
        # Leerer Marker: vor Cache-/Lock-Anlage abgelehnt.
        calls = os.path.join(self.sandbox, "calls-28-marker.log")
        proc = self.run_helper(
            ["append", "--marker", ""],
            stdin=b"",
            env=self.env(FAKE_CALLS=calls),
        )
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "marker must not be empty")
        self.assertEqual(self.calls_for(calls), [])
        self.assertFalse(
            os.path.exists(self.cache_dir),
            "Cache-/Lock-Verzeichnis darf bei leerem Marker nicht entstehen",
        )
        self.assertFalse(os.path.exists(self.backup_path()))
        self.assertEqual(self.temp_leftovers(), [])
        self.assertEqual(self.read_cron_file(), original)

    def test_29_lock_symlink_exit_13(self):
        """§7.1 Nr. 29: cron.lock als Symlink auf ein Ziel -> Exit 13,
        Diagnose nennt cron.lock, Ziel bytegleich, 0 crontab-Aufrufe, keine
        Temp; Gegenprobe ohne Symlink Erfolg."""
        os.makedirs(self.cache_dir, mode=0o700)
        os.chmod(self.cache_dir, 0o700)
        target = os.path.join(self.sandbox, "lock-target")
        with open(target, "wb") as f:
            f.write(b"LOCK-ZIEL")
        os.symlink(target, os.path.join(self.cache_dir, "cron.lock"))
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "cron.lock")
        self.assertEqual(self.calls(), [])
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"LOCK-ZIEL")
        self.assertEqual(self.temp_leftovers(), [])
        self.assertEqual(os.listdir(target) if os.path.isdir(target) else [], [])
        # Gegenprobe ohne Symlink.
        os.unlink(os.path.join(self.cache_dir, "cron.lock"))
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read_cron_file(), (LINE_A + "\n").encode())
        self.assertEqual(self.temp_leftovers(), [])

    def _write_umask_stub(self):
        """Deterministischer Fake fuer restriktive umask-Tests: protokolliert
        die geerbte umask, setzt dann im eigenen Prozess umask 022, loggt bei
        -l wie der Default-Stub und protokolliert beim Install die Rechte der
        Kandidatendatei (per absolutem Python)."""
        script = (
            "#!/bin/sh\n"
            "u=$(umask)\n"
            'printf \'umask=%s\\n\' "$u" >> "$FAKE_MODES"\n'
            "umask 022\n"
            'if [ "${1-}" = "-l" ]; then\n'
            '    printf \'list LC_ALL=%s\\n\' "${LC_ALL-}" >> "$FAKE_CALLS"\n'
            '    if [ -f "$FAKE_CRONTAB_FILE" ]; then\n'
            '        /bin/cat "$FAKE_CRONTAB_FILE"\n'
            "        exit 0\n"
            "    fi\n"
            "    printf 'no crontab for tester\\n' >&2\n"
            "    exit 1\n"
            "fi\n"
            "printf 'install arg=<%s> count=%s LC_ALL=%s\\n' \"${1-}\" "
            "\"$#\" \"${LC_ALL-}\" >> \"$FAKE_CALLS\"\n"
            '"$FAKE_PYTHON" -c \'import os, stat, sys; '
            'print("mode=%04o" % stat.S_IMODE(os.stat(sys.argv[1]).st_mode))\' '
            '"$1" >> "$FAKE_MODES"\n'
            '/bin/cp "$1" "$FAKE_CRONTAB_FILE"\n'
            "exit 0\n"
        )
        path = os.path.join(self.bin_dir, "crontab")
        with open(path, "w", encoding="utf-8") as f:
            f.write(script)
        os.chmod(path, 0o755)

    def _run_helper_umask(self, args, umask_octal: str, env):
        return subprocess.run(
            [
                "/bin/sh", "-c", f"umask {umask_octal}; exec \"$@\"",
                "sh", sys.executable, mc.__file__, *args,
            ],
            input=b"",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=self.sandbox,
            check=False,
        )

    def test_30_restrictive_umask_still_0600(self):
        """§7.1 Nr. 30: Helfer unter umask 0200 (nicht 0177: 0600 & ~0177
        bleibt 0600), beide Verzeichnisse vorab explizit 0700, deterministischer
        Fake (protokolliert die geerbte umask 0200 und setzt dann im eigenen
        Prozess umask 022; FAKE_CALLS/FAKE_MODES vorab 0600). Erwartung: Exit
        0, cron.lock 0600, crontab.bak 0600, Kandidat 0600, Cache 0700.
        Zusatzfall: ohne vorab angelegtes midea-ieco (Blattanlage) bzw.
        verschachtelt fehlendes XDG_CACHE_HOME unter umask 0200 -> per
        dir_fd/fchmod 0700 angelegt, Exit 0, Verzeichnisse 0700. Mutation:
        fchmod in _create_temp entfernen -> Backup 0400 -> rot."""
        self._write_umask_stub()
        # Fall 1: Cache-/Elternverzeichnis vorab 0700.
        os.makedirs(self.cache_dir, mode=0o700)
        os.chmod(self.xdg, 0o700)
        os.chmod(self.cache_dir, 0o700)
        modes_path = os.path.join(self.sandbox, "modes-30.log")
        fd = os.open(
            self.calls_log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        os.close(fd)
        fd = os.open(
            modes_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        os.close(fd)
        env = self.env(FAKE_MODES=modes_path, FAKE_PYTHON=sys.executable)
        proc = self._run_helper_umask(
            self.append_args([LINE_A]), "0200", env
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"")
        with open(modes_path, encoding="utf-8") as f:
            mode_lines = [line.strip() for line in f if line.strip()]
        umasks = [
            int(line.split("=", 1)[1], 8)
            for line in mode_lines if line.startswith("umask=")
        ]
        self.assertTrue(umasks, f"keine umask protokolliert: {mode_lines}")
        self.assertTrue(
            all(u == 0o200 for u in umasks),
            f"Helfer lief nicht unter umask 0200: {mode_lines}",
        )
        candidate_modes = [
            line.split("=", 1)[1]
            for line in mode_lines if line.startswith("mode=")
        ]
        self.assertEqual(candidate_modes, ["0600"])
        lock = os.path.join(self.cache_dir, "cron.lock")
        self.assertEqual(stat.S_IMODE(os.stat(lock).st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE(os.stat(self.backup_path()).st_mode), 0o600
        )
        self.assert_cache_0700()
        self.assertEqual(self.temp_leftovers(), [])

        # Fall 2a: XDG_CACHE_HOME existiert (0700), midea-ieco fehlt.
        xdg_leaf = os.path.join(self.sandbox, "umask30-leaf")
        os.mkdir(xdg_leaf, 0o700)
        os.chmod(xdg_leaf, 0o700)
        calls_a = os.path.join(self.sandbox, "calls-30a.log")
        modes_a = os.path.join(self.sandbox, "modes-30a.log")
        cron_a = os.path.join(self.sandbox, "cron-30a.txt")
        for path in (calls_a, modes_a):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.close(fd)
        env_a = self.env(
            XDG_CACHE_HOME=xdg_leaf,
            FAKE_CALLS=calls_a,
            FAKE_MODES=modes_a,
            FAKE_CRONTAB_FILE=cron_a,
            FAKE_PYTHON=sys.executable,
        )
        proc = self._run_helper_umask(
            self.append_args([LINE_A]), "0200", env_a
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        cache_a = os.path.join(xdg_leaf, "midea-ieco")
        self.assertEqual(
            stat.S_IMODE(os.stat(cache_a).st_mode), 0o700
        )
        self.assertEqual(
            stat.S_IMODE(os.stat(os.path.join(cache_a, "crontab.bak")).st_mode),
            0o600,
        )

        # Fall 2b: verschachtelt fehlendes XDG_CACHE_HOME unter umask 0200:
        # _ensure_cache_parent/open_cache_dir legen schrittweise per dir_fd
        # an und fchmodden auf 0700.
        xdg_nested = os.path.join(self.sandbox, "umask30b", "nested", "xdg")
        calls_b = os.path.join(self.sandbox, "calls-30b.log")
        modes_b = os.path.join(self.sandbox, "modes-30b.log")
        cron_b = os.path.join(self.sandbox, "cron-30b.txt")
        for path in (calls_b, modes_b):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.close(fd)
        env_b = self.env(
            XDG_CACHE_HOME=xdg_nested,
            FAKE_CALLS=calls_b,
            FAKE_MODES=modes_b,
            FAKE_CRONTAB_FILE=cron_b,
            FAKE_PYTHON=sys.executable,
        )
        proc = self._run_helper_umask(
            self.append_args([LINE_A]), "0200", env_b
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for path in (
            os.path.join(self.sandbox, "umask30b"),
            os.path.join(self.sandbox, "umask30b", "nested"),
            xdg_nested,
            os.path.join(xdg_nested, "midea-ieco"),
        ):
            self.assertEqual(
                stat.S_IMODE(os.stat(path).st_mode), 0o700, path
            )

    def test_31_pwd_fallback_relative_rejection_keyerror_euid(self):
        """§7.1 Nr. 31 (in-process, Env gepinnt): pwd-Fallback nutzt
        getpwuid(geteuid()): /home/tester -> absolut; "" und "relative/home"
        -> GuardError "home directory ... is not absolute"; nicht-normalisierte
        pwd-Ergebnisse ("..", ".", "//") -> GuardError "not normalized" ohne
        Verzeichnisanlage; Trailing-Slash der Basis wird durch os.path.join
        normalisiert; KeyError und OSError (NSS) -> GuardError "could not be
        determined via pwd"; getuid wird nicht verwendet; im cwd entsteht kein
        Verzeichnis."""
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            base_env = {"PATH": self.bin_dir}
            with mock.patch.dict(os.environ, base_env, clear=True), \
                    mock.patch.object(
                        mc.pwd, "getpwuid",
                        return_value=mock.Mock(pw_dir="/home/tester"),
                    ) as getpwuid:
                self.assertEqual(
                    mc.resolve_cache_dir(),
                    "/home/tester/.cache/midea-ieco",
                )
                getpwuid.assert_called_once_with(os.geteuid())
            with mock.patch.dict(os.environ, base_env, clear=True), \
                    mock.patch.object(
                        mc.pwd, "getpwuid",
                        return_value=mock.Mock(pw_dir="/home/tester/"),
                    ):
                self.assertEqual(
                    mc.resolve_cache_dir(),
                    "/home/tester/.cache/midea-ieco",
                )
            for pw_dir in ("", "relative/home"):
                with self.subTest(pw_dir=pw_dir):
                    with mock.patch.dict(os.environ, base_env, clear=True), \
                            mock.patch.object(
                                mc.pwd, "getpwuid",
                                return_value=mock.Mock(pw_dir=pw_dir),
                            ):
                        with self.assertRaises(mc.GuardError) as ctx:
                            mc.resolve_cache_dir()
                    self.assertIn("home directory", str(ctx.exception))
                    self.assertIn("is not absolute", str(ctx.exception))
            for pw_dir in (
                "/home/tester/..", "/home/./tester", "//home/tester"
            ):
                with self.subTest(pw_dir=pw_dir):
                    with mock.patch.dict(os.environ, base_env, clear=True), \
                            mock.patch.object(
                                mc.pwd, "getpwuid",
                                return_value=mock.Mock(pw_dir=pw_dir),
                            ):
                        with self.assertRaises(mc.GuardError) as ctx:
                            mc.resolve_cache_dir()
                    self.assertIn("not normalized", str(ctx.exception))
            for exc in (KeyError("nouser"), OSError(2, "nss failure")):
                with self.subTest(exc=type(exc).__name__):
                    with mock.patch.dict(os.environ, base_env, clear=True), \
                            mock.patch.object(
                                mc.pwd, "getpwuid", side_effect=exc
                            ):
                        with self.assertRaises(mc.GuardError) as ctx:
                            mc.resolve_cache_dir()
                    self.assertIn(
                        "could not be determined via pwd",
                        str(ctx.exception),
                    )
            # geteuid() statt getuid(): getuid darf nie aufgerufen werden.
            with mock.patch.dict(os.environ, base_env, clear=True), \
                    mock.patch.object(
                        mc.pwd, "getpwuid",
                        return_value=mock.Mock(pw_dir="/home/tester"),
                    ) as getpwuid, \
                    mock.patch.object(mc.os, "geteuid", return_value=4242), \
                    mock.patch.object(
                        mc.os, "getuid",
                        side_effect=AssertionError("getuid must not be used"),
                    ):
                self.assertEqual(
                    mc.resolve_cache_dir(),
                    "/home/tester/.cache/midea-ieco",
                )
                getpwuid.assert_called_once_with(4242)
            # Kein Verzeichnis im cwd angelegt.
            self.assertEqual(os.listdir(self.tmpdir), [])
        finally:
            os.chdir(old_cwd)

    def test_32_cache_parent_permissions_and_chain(self):
        """§7.1 Nr. 32: A) reine Policy-/Traversierungstabelle (konservativ
        mode & 0o011); B) Allow-Integration (group_traversable=False:
        user-eigenes privates 0775 unter 0700-Sandbox); C) Reject-Integration
        in der realen /tmp-Kette (group_traversable=True -> Exit 13 mit chmod
        go-w, Vorbedingungs-Skip); D) 0777/1777/0700/0755, Symlink-/dangling-
        Parent, Symlink-Kettenglied, dangling Leaf, verschachtelte Anlage
        unter umask 002/0200; E) Pfad-Normalisierung (., .., //, Trailing-
        Slash, HOME; kein Zwischenverzeichnis; Gegenprobe normalisiert)."""
        # ---- A) reine Policy- und Traversierungstabelle --------------
        step = mc._group_traversable_step
        self.assertFalse(step(True, 0o700))
        self.assertFalse(step(False, 0o755))
        for mode in (0o755, 0o750, 0o701, 0o711, 0o710, 0o1777):
            with self.subTest(traversable_mode=oct(mode)):
                self.assertTrue(step(True, mode))
        allows = mc._parent_guard_allows
        euid, egid = 1000, 1000
        self.assertFalse(allows(0o777, euid, egid, euid, egid, False))
        self.assertTrue(allows(0o1777, euid, egid, euid, egid, True))
        self.assertTrue(allows(0o755, euid, egid, euid, egid, True))
        self.assertTrue(allows(0o700, euid, egid, euid, egid, True))
        self.assertTrue(allows(0o775, euid, egid, euid, egid, False))
        self.assertFalse(allows(0o775, euid, egid, euid, egid, True))
        # gid != egid (private Gruppe trifft nicht zu) -> abgelehnt.
        self.assertFalse(allows(0o775, euid, 2000, euid, egid, False))
        # root-owned gruppenbeschreibbar nicht sticky -> abgelehnt.
        self.assertFalse(allows(0o775, 0, egid, euid, egid, False))
        self.assertTrue(allows(0o1775, 0, 2000, euid, egid, True))
        # fremder Eigentuemer -> abgelehnt.
        self.assertFalse(allows(0o755, 999, egid, euid, egid, False))
        # root:root 0701/0711 ueber Other-Execute traversierbar -> 0775
        # user-eigen mit group_traversable=True abgelehnt.
        for mode in (0o701, 0o711):
            with self.subTest(root_traversable=oct(mode)):
                self.assertTrue(step(True, mode))
                self.assertFalse(allows(0o775, euid, egid, euid, egid, True))
        self.assertFalse(step(False, 0o711))

        def try_append(tag, xdg, env_extra=None):
            calls = os.path.join(self.sandbox, f"calls-32-{tag}.log")
            cron = os.path.join(self.sandbox, f"cron-32-{tag}.txt")
            overrides = {
                "XDG_CACHE_HOME": xdg,
                "FAKE_CALLS": calls,
                "FAKE_CRONTAB_FILE": cron,
            }
            if env_extra:
                overrides.update(env_extra)
            proc = self.run_helper(
                self.append_args([LINE_A]), stdin=b"",
                env=self.env(**overrides),
            )
            return proc, self.calls_for(calls), cron

        # ---- B) Allow-Integration (group_traversable=False) ----------
        os.chmod(self.sandbox, 0o700)
        self.write_stub()
        b1 = os.path.join(self.sandbox, "b1")
        os.mkdir(b1, 0o700)
        os.chmod(b1, 0o775)
        self.assertEqual(os.stat(b1).st_gid, os.getegid())
        proc, calls, _cron = try_append("b1", b1)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        cache = os.path.join(b1, "midea-ieco")
        self.assertEqual(stat.S_IMODE(os.stat(cache).st_mode), 0o700)
        self.assertEqual(
            stat.S_IMODE(os.stat(os.path.join(cache, "cron.lock")).st_mode),
            0o600,
        )
        self.assertEqual(
            stat.S_IMODE(os.stat(os.path.join(cache, "crontab.bak")).st_mode),
            0o600,
        )
        b2 = os.path.join(self.sandbox, "b2")
        parent2 = os.path.join(b2, "parent")
        os.mkdir(b2, 0o700)
        os.chmod(b2, 0o755)
        os.mkdir(parent2, 0o700)
        os.chmod(parent2, 0o775)
        self.assertEqual(os.stat(parent2).st_gid, os.getegid())
        proc, calls, _cron = try_append("b2", parent2)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            stat.S_IMODE(
                os.stat(os.path.join(parent2, "midea-ieco")).st_mode
            ),
            0o700,
        )

        # ---- C) Reject-Integration (group_traversable=True) ----------
        tmp_base = os.path.realpath("/tmp")
        fixture = tempfile.mkdtemp(dir=tmp_base, prefix="midea-pwd-traversable-")
        try:
            os.chmod(fixture, 0o755)
            parent_c = os.path.join(fixture, "parent")
            os.mkdir(parent_c, 0o700)
            os.chmod(parent_c, 0o775)
            # Eigene primäre Gruppe setzen (macOS vererbt in /tmp gid 0);
            # der Benutzer darf die Gruppe eigener Dateien auf egid aendern.
            os.chown(parent_c, -1, os.getegid())
            # Vorbedingung: alle Vorfahren oberhalb parent sind gruppen-/other-
            # executabel (mode & 0o011 != 0).
            chain = []
            p = fixture
            while True:
                chain.append(p)
                if p == "/":
                    break
                p = os.path.dirname(p)
            blocked = [
                (p, oct(stat.S_IMODE(os.stat(p).st_mode)))
                for p in chain
                if stat.S_IMODE(os.stat(p).st_mode) & 0o011 == 0
            ]
            if blocked:
                self.skipTest(
                    "Vorbedingung /tmp-Kette nicht durchgehend gruppen-/"
                    f"other-executabel: {blocked}"
                )
            self.assertEqual(os.stat(parent_c).st_gid, os.getegid())
            proc, calls, _cron = try_append("c-reject", parent_c)
            self.assertEqual(proc.returncode, 13, proc.stdout + proc.stderr)
            text = self.assert_single_diag(proc, "chmod go-w")
            self.assertIn("0775", text)
            self.assertEqual(calls, [])
            self.assertFalse(
                os.path.exists(os.path.join(parent_c, "midea-ieco"))
            )
        finally:
            shutil.rmtree(fixture, ignore_errors=True)

        # ---- D) Weitere Faelle ----------------------------------------
        self.write_stub()
        for label, mode, rc in (
            ("0777", 0o777, 13),
            ("1777", 0o1777, 0),
            ("0700", 0o700, 0),
            ("0755", 0o755, 0),
        ):
            with self.subTest(mode=label):
                d = os.path.join(self.sandbox, f"d32-{label}")
                os.mkdir(d, 0o700)
                os.chmod(d, mode)
                proc, calls, _cron = try_append(f"d-{label}", d)
                self.assertEqual(
                    proc.returncode, rc, proc.stdout + proc.stderr
                )
                if rc == 0:
                    self.assertEqual(
                        stat.S_IMODE(
                            os.stat(os.path.join(d, "midea-ieco")).st_mode
                        ),
                        0o700,
                    )
                else:
                    self.assert_single_diag(proc, "chmod go-w")
                    self.assertEqual(calls, [])
                    self.assertFalse(
                        os.path.exists(os.path.join(d, "midea-ieco"))
                    )

        # Symlink-Parent (gueltiges Ziel): Exit 13 mit "symlink", Ziel leer.
        target = os.path.join(self.sandbox, "d32-sym-target")
        os.mkdir(target, 0o700)
        os.chmod(target, 0o700)
        sym_parent = os.path.join(self.sandbox, "d32-sym-parent")
        os.symlink(target, sym_parent)
        proc, calls, _cron = try_append("d-sym-parent", sym_parent)
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "symlink")
        self.assertEqual(calls, [])
        self.assertEqual(os.listdir(target), [])
        self.assertFalse(
            os.path.exists(os.path.join(sym_parent, "midea-ieco"))
        )

        # Dangling Symlink als Parent.
        dangling = os.path.join(self.sandbox, "d32-dangle-parent")
        missing_target = os.path.join(self.sandbox, "d32-dangle-target")
        os.symlink(missing_target, dangling)
        proc, calls, _cron = try_append("d-dangle-parent", dangling)
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "symlink")
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(missing_target))

        # Symlink als frueheres Kettenglied (linkcomp/real).
        linkcomp = os.path.join(self.sandbox, "d32-linkcomp")
        os.symlink(target, linkcomp)
        proc, calls, _cron = try_append(
            "d-linkcomp", os.path.join(linkcomp, "real")
        )
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "symlink")
        self.assertEqual(calls, [])
        self.assertEqual(os.listdir(target), [])

        # Dangling Symlink als Leaf midea-ieco.
        leaf_xdg = os.path.join(self.sandbox, "d32-leaf-xdg")
        os.mkdir(leaf_xdg, 0o700)
        os.chmod(leaf_xdg, 0o700)
        leaf_target = os.path.join(self.sandbox, "d32-leaf-target")
        os.symlink(leaf_target, os.path.join(leaf_xdg, "midea-ieco"))
        proc, calls, _cron = try_append("d-leaf", leaf_xdg)
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "symlink")
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(leaf_target))
        self.assertTrue(os.path.islink(os.path.join(leaf_xdg, "midea-ieco")))

        # Verschachtelte Anlage unter umask 002: a, b, midea-ieco 0700.
        xdg_u002 = os.path.join(self.sandbox, "u002", "a", "b")
        calls_u002 = os.path.join(self.sandbox, "calls-32-u002.log")
        cron_u002 = os.path.join(self.sandbox, "cron-32-u002.txt")
        env_u002 = self.env(
            XDG_CACHE_HOME=xdg_u002,
            FAKE_CALLS=calls_u002,
            FAKE_CRONTAB_FILE=cron_u002,
        )
        proc = self._run_helper_umask(
            self.append_args([LINE_A]), "002", env_u002
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for path in (
            os.path.join(self.sandbox, "u002"),
            os.path.join(self.sandbox, "u002", "a"),
            xdg_u002,
            os.path.join(xdg_u002, "midea-ieco"),
        ):
            self.assertEqual(
                stat.S_IMODE(os.stat(path).st_mode), 0o700, path
            )

        # Verschachtelte Anlage unter umask 0200 (fake-frei in-process).
        xdg_u0200 = os.path.join(self.sandbox, "u0200", "a", "b")
        old_umask = os.umask(0o200)
        try:
            with mock.patch.dict(os.environ, self.env(), clear=True):
                fd = mc.open_cache_dir(os.path.join(xdg_u0200, "midea-ieco"))
                os.close(fd)
        finally:
            os.umask(old_umask)
        for path in (
            os.path.join(self.sandbox, "u0200"),
            os.path.join(self.sandbox, "u0200", "a"),
            xdg_u0200,
            os.path.join(xdg_u0200, "midea-ieco"),
        ):
            self.assertEqual(
                stat.S_IMODE(os.stat(path).st_mode), 0o700, path
            )

        # ---- E) Pfad-Normalisierung (F-0004) --------------------------
        self.write_stub()
        bad_cases = (
            ("dotdot", f"{self.sandbox}/missing/../cache"),
            ("doubleslash", f"{self.sandbox}//cache"),
            ("dot", f"{self.sandbox}/./cache"),
        )
        for tag, bad_xdg in bad_cases:
            with self.subTest(bad_xdg=bad_xdg):
                proc, calls, _cron = try_append(f"e-{tag}", bad_xdg)
                self.assertEqual(proc.returncode, 13)
                self.assert_single_diag(proc, "not normalized")
                self.assertEqual(calls, [])
                self.assertFalse(
                    os.path.exists(os.path.join(self.sandbox, "missing"))
                )
                self.assertFalse(
                    os.path.exists(os.path.join(self.sandbox, "cache"))
                )

        # HOME mit .. (ohne XDG_CACHE_HOME) -> Exit 13, nichts angelegt.
        calls_h = os.path.join(self.sandbox, "calls-32-home.log")
        cron_h = os.path.join(self.sandbox, "cron-32-home.txt")
        env_h = self.env(
            HOME=f"{self.sandbox}/missing/../home2",
            FAKE_CALLS=calls_h,
            FAKE_CRONTAB_FILE=cron_h,
        )
        env_h.pop("XDG_CACHE_HOME", None)
        proc = self.run_helper(self.append_args([LINE_A]), stdin=b"", env=env_h)
        self.assertEqual(proc.returncode, 13)
        self.assert_single_diag(proc, "not normalized")
        self.assertEqual(self.calls_for(calls_h), [])
        self.assertFalse(
            os.path.exists(os.path.join(self.sandbox, "missing"))
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.sandbox, "home2"))
        )

        # Direkte In-Process-Aufrufe open_cache_dir: GuardError ohne Anlage.
        for bad in (
            f"{self.sandbox}/missing/../cache",
            f"{self.sandbox}/cache/",
        ):
            with self.subTest(direct=bad):
                with mock.patch.dict(os.environ, self.env(), clear=True):
                    with self.assertRaises(mc.GuardError) as ctx:
                        mc.open_cache_dir(bad)
                self.assertIn("not normalized", str(ctx.exception))
                self.assertFalse(
                    os.path.exists(os.path.join(self.sandbox, "missing"))
                )
                self.assertFalse(
                    os.path.exists(os.path.join(self.sandbox, "cache"))
                )

        # Gegenprobe: normalisiertes <sandbox>/a/b wird schrittweise 0700
        # angelegt, Exit 0.
        xdg_ok = os.path.join(self.sandbox, "a", "b")
        proc, calls, _cron = try_append("e-ok", xdg_ok)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for path in (
            os.path.join(self.sandbox, "a"),
            xdg_ok,
            os.path.join(xdg_ok, "midea-ieco"),
        ):
            self.assertEqual(
                stat.S_IMODE(os.stat(path).st_mode), 0o700, path
            )

    def test_33_nul_in_existing_exit_12(self):
        """§7.1 Nr. 33: CRON_FILE mit NUL, Snapshot wie bash ohne NUL ->
        Exit 12 (CAS), Diagnose CAS, Datei unveraendert (behaelt NUL), kein
        Backup/Temp, kein Installationsaufruf."""
        original = b"0 5 * * * /bin/true\n# nul\x00hier\n"
        self.write_cron_file(original)
        snapshot = b"0 5 * * * /bin/true\n# nulhier"
        proc = self.run_helper(
            self.append_args([LINE_A]), stdin=snapshot
        )
        self.assertEqual(proc.returncode, 12)
        self.assert_single_diag(proc, "crontab changed")
        self.assertEqual(self.read_cron_file(), original)
        self.assertEqual(self.install_calls(), [])
        self.assertFalse(os.path.exists(self.backup_path()))
        self.assertEqual(self.temp_leftovers(), [])

    def test_34_dirfd_divergence_not_path_based(self):
        """§7.1 Nr. 34 (in-process, F-0017/38): Verzeichnis A oeffnen, dann
        den Pfad auf B umbiegen (A umbenennen, B an A-Pfad). Alle Operationen
        ueber dir_fd landen in A (jetzt moved), nicht in B: cleanup_stale_temps
        entfernt cron.stale.tmp in A, _create_temp legt in A an, _unlink_at
        loescht in A, atomic_write_file schreibt crontab.bak in A,
        acquire_lock legt cron.lock in A an (Dir-FD-Haelfte des Lock-Opens);
        B bleibt leer."""
        base = os.path.join(self.sandbox, "d34")
        os.mkdir(base, 0o700)
        os.chmod(base, 0o700)
        dir_a = os.path.join(base, "cacheA")
        dir_b = os.path.join(base, "cacheB")
        moved = os.path.join(base, "movedA")
        os.mkdir(dir_a, 0o700)
        os.chmod(dir_a, 0o700)
        os.mkdir(dir_b, 0o700)
        os.chmod(dir_b, 0o700)
        with open(os.path.join(dir_a, "cron.stale.tmp"), "wb") as f:
            f.write(b"stale")
        dir_fd = os.open(
            dir_a,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            # Pfad umbiegen: A -> movedA, B -> cacheA (Pfad zeigt auf B).
            os.rename(dir_a, moved)
            os.rename(dir_b, dir_a)
            cache_dir_path = dir_a  # zeigt jetzt auf B
            # cleanup_stale_temps entfernt in A, nicht in B.
            mc.cleanup_stale_temps(dir_fd, cache_dir_path)
            self.assertFalse(
                os.path.exists(os.path.join(moved, "cron.stale.tmp"))
            )
            self.assertEqual(os.listdir(dir_a), [])
            # _create_temp legt in A an, nicht in B.
            name = mc._create_temp(dir_fd, b"temp-data")
            self.assertTrue(os.path.isfile(os.path.join(moved, name)))
            self.assertFalse(os.path.exists(os.path.join(dir_a, name)))
            with open(os.path.join(moved, name), "rb") as f:
                self.assertEqual(f.read(), b"temp-data")
            self.assertEqual(
                stat.S_IMODE(os.stat(os.path.join(moved, name)).st_mode),
                0o600,
            )
            # _unlink_at loescht in A.
            mc._unlink_at(dir_fd, name)
            self.assertFalse(os.path.exists(os.path.join(moved, name)))
            self.assertEqual(os.listdir(dir_a), [])
            # atomic_write_file schreibt Backup in A, B bleibt leer.
            mc.atomic_write_file(dir_fd, "crontab.bak", b"bak-data")
            self.assertEqual(os.listdir(dir_a), [])
            bak = os.path.join(moved, "crontab.bak")
            self.assertTrue(os.path.isfile(bak))
            with open(bak, "rb") as f:
                self.assertEqual(f.read(), b"bak-data")
            self.assertEqual(
                stat.S_IMODE(os.stat(bak).st_mode), 0o600
            )
            # acquire_lock legt cron.lock in A an (und flockt dort).
            lock_fd = mc.acquire_lock(dir_fd, cache_dir_path)
            try:
                self.assertEqual(os.listdir(dir_a), [])
                moved_lock = os.path.join(moved, "cron.lock")
                self.assertTrue(os.path.isfile(moved_lock))
                self.assertEqual(
                    stat.S_IMODE(os.stat(moved_lock).st_mode), 0o600
                )
                # Gegenprobe: ein zweiter flock auf A scheitert (LOCK_NB).
                probe_fd = os.open(
                    os.path.join(moved, "cron.lock"), os.O_RDWR
                )
                try:
                    with self.assertRaises(OSError):
                        fcntl.flock(
                            probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB
                        )
                finally:
                    os.close(probe_fd)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            self.assertEqual(os.listdir(dir_a), [])
        finally:
            os.close(dir_fd)

    def _record_os_io(self, opened, closed):
        """Patches fuer mc.os.open/os.close, die fds vor dem echten Aufruf
        protokollieren."""
        real_open = os.open
        real_close = os.close

        def open_spy(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            opened.append((path, fd))
            return fd

        def close_spy(fd):
            closed.append(fd)
            return real_close(fd)

        return (
            real_close,
            mock.patch.object(mc.os, "open", side_effect=open_spy),
            mock.patch.object(mc.os, "close", side_effect=close_spy),
        )

    def _cleanup_fds(self, opened, real_close):
        for _path, fd in opened:
            try:
                real_close(fd)
            except OSError:
                pass

    def test_35_fd_lifecycle_lockbusy_guaderror(self):
        """§7.1 Nr. 35 (in-process, Env gepinnt, F-0010/F-0018/F-0044):
        cmd_append mit gemocktem stdin: acquire_lock wirft LockBusy bzw.
        GuardError -> Rueckgabe 16 bzw. 13, eine Diagnosezeile, und der
        Dir-FD wird per os.close geschlossen (kein Leck, kein NameError aus
        lock_fd-Init). Erfolgsfall schliesst Lock- und Dir-FD;
        acquire_lock-Fehler schliesst seinen eigenen Lock-fd. Fehlerpfad mit
        werfendem os.close-Spy (PermissionError) auf Dir-/Lock-fd: Rueckgabe
        16 bzw. 13 und Diagnose bleiben erhalten, kein Traceback/Exit 1."""
        self.write_stub()
        argv = self.append_args([LINE_A])[1:]

        # 1) LockBusy / GuardError aus acquire_lock: Dir-FD wird geschlossen.
        for tag, exc, expected_rc, needle in (
            ("lockbusy", mc.LockBusy(), 16, "crontab lock is busy"),
            ("guaderror", mc.GuardError("lock guard boom"), 13, "lock guard boom"),
        ):
            with self.subTest(case=tag):
                xdg = os.path.join(self.sandbox, f"xdg-35-{tag}")
                cron_file = os.path.join(self.sandbox, f"cron-35-{tag}.txt")
                calls = os.path.join(self.sandbox, f"calls-35-{tag}.log")
                opened = []
                closed = []
                real_close, open_ctx, close_ctx = self._record_os_io(
                    opened, closed
                )
                real_ocd = mc.open_cache_dir
                dir_fds = []

                def ocd_spy(*args, **kwargs):
                    fd = real_ocd(*args, **kwargs)
                    dir_fds.append(fd)
                    return fd

                env = self.env(
                    XDG_CACHE_HOME=xdg,
                    FAKE_CRONTAB_FILE=cron_file,
                    FAKE_CALLS=calls,
                )
                with mock.patch.dict(os.environ, env, clear=True), \
                        open_ctx, close_ctx, \
                        mock.patch.object(
                            mc, "open_cache_dir", side_effect=ocd_spy
                        ), mock.patch.object(
                            mc, "acquire_lock", side_effect=exc
                        ):
                    rc, out, err = self._inprocess_cmd_append(argv, b"")
                self.assertEqual(rc, expected_rc)
                self.assertEqual(err, b"")
                self.assertEqual(out.count(b"\n"), 1, out)
                self.assertIn(needle.encode(), out)
                self.assertEqual(len(dir_fds), 1)
                self.assertIn(dir_fds[0], closed)
                self.assert_fd_gone(dir_fds[0])
                self.assertEqual(self.calls_for(calls), [])
                cache = os.path.join(xdg, "midea-ieco")
                self.assertEqual(self.temp_leftovers(cache), [])
                self.assertFalse(
                    os.path.exists(os.path.join(cache, "crontab.bak"))
                )

        # 2) Erfolgsfall: Lock- und Dir-FD werden geschlossen.
        xdg = os.path.join(self.sandbox, "xdg-35-ok")
        cron_file = os.path.join(self.sandbox, "cron-35-ok.txt")
        calls = os.path.join(self.sandbox, "calls-35-ok.log")
        opened = []
        closed = []
        real_close, open_ctx, close_ctx = self._record_os_io(opened, closed)
        real_ocd = mc.open_cache_dir
        real_al = mc.acquire_lock
        dir_fds = []
        lock_fds = []

        def ocd_spy(*args, **kwargs):
            fd = real_ocd(*args, **kwargs)
            dir_fds.append(fd)
            return fd

        def al_spy(*args, **kwargs):
            fd = real_al(*args, **kwargs)
            lock_fds.append(fd)
            return fd

        env = self.env(
            XDG_CACHE_HOME=xdg,
            FAKE_CRONTAB_FILE=cron_file,
            FAKE_CALLS=calls,
        )
        with mock.patch.dict(os.environ, env, clear=True), \
                open_ctx, close_ctx, \
                mock.patch.object(mc, "open_cache_dir", side_effect=ocd_spy), \
                mock.patch.object(mc, "acquire_lock", side_effect=al_spy):
            rc, out, err = self._inprocess_cmd_append(argv, b"")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out, b"")
        self.assertEqual(err, b"")
        self.assertEqual(len(dir_fds), 1)
        self.assertEqual(len(lock_fds), 1)
        for fd in (dir_fds[0], lock_fds[0]):
            self.assertIn(fd, closed)
            self.assert_fd_gone(fd)
        with open(cron_file, "rb") as f:
            self.assertEqual(f.read(), (LINE_A + "\n").encode())
        cache = os.path.join(xdg, "midea-ieco")
        self.assertEqual(self.temp_leftovers(cache), [])

        # 3) acquire_lock-Fehler schliesst seinen eigenen Lock-fd (FIFO).
        cache3 = os.path.join(self.sandbox, "c3-cache")
        os.mkdir(cache3, 0o700)
        os.chmod(cache3, 0o700)
        os.mkfifo(os.path.join(cache3, "cron.lock"), 0o600)
        dir_fd = os.open(
            cache3,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = []
        closed = []
        real_close, open_ctx, close_ctx = self._record_os_io(opened, closed)
        try:
            with mock.patch.dict(os.environ, self.env(), clear=True), \
                    open_ctx, close_ctx:
                with self.assertRaises(mc.GuardError) as ctx:
                    mc.acquire_lock(dir_fd, cache3)
                lock_fds3 = [
                    fd for path, fd in opened
                    if path == "cron.lock"
                ]
            self.assertIn("cron.lock", str(ctx.exception))
            self.assertEqual(len(lock_fds3), 1)
            self.assertIn(lock_fds3[0], closed)
            self.assert_fd_gone(lock_fds3[0])
            self.assertTrue(
                stat.S_ISFIFO(os.stat(os.path.join(cache3, "cron.lock")).st_mode)
            )
        finally:
            os.close(dir_fd)

        # 4) Werfender os.close-Spy (PermissionError) auf Dir-/Lock-fd:
        #    Rueckgabe/Diagnose und Exit-Code bleiben erhalten.
        for tag, mode in (("dir-close", "dir"), ("lock-close", "lock")):
            with self.subTest(case=tag):
                xdg = os.path.join(self.sandbox, f"xdg-35-{tag}")
                cron_file = os.path.join(self.sandbox, f"cron-35-{tag}.txt")
                calls = os.path.join(self.sandbox, f"calls-35-{tag}.log")
                opened = []
                closed = []
                real_close, open_ctx, close_ctx = self._record_os_io(
                    opened, closed
                )

                def boom_close(fd):
                    raise PermissionError(1, "close denied")

                env = self.env(
                    XDG_CACHE_HOME=xdg,
                    FAKE_CRONTAB_FILE=cron_file,
                    FAKE_CALLS=calls,
                )
                patches = [open_ctx]
                if mode == "dir":
                    patches.append(mock.patch.object(
                        mc, "acquire_lock", side_effect=mc.LockBusy()
                    ))
                else:
                    patches.append(mock.patch.object(
                        mc, "cleanup_stale_temps",
                        side_effect=mc.GuardError("stale guard boom"),
                    ))
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.dict(
                        os.environ, env, clear=True
                    ))
                    for p in patches:
                        stack.enter_context(p)
                    stack.enter_context(mock.patch.object(
                        mc.os, "close", side_effect=boom_close
                    ))
                    rc, out, err = self._inprocess_cmd_append(argv, b"")
                # Aufraeumen: die durch den werfenden Spy offen gebliebenen
                # fds mit echtem close schliessen.
                self._cleanup_fds(opened, real_close)
                if mode == "dir":
                    self.assertEqual(rc, 16)
                    self.assertIn(b"crontab lock is busy", out)
                else:
                    self.assertEqual(rc, 13)
                    self.assertIn(b"stale guard boom", out)
                self.assertEqual(err, b"")
                self.assertEqual(out.count(b"\n"), 1, out)

    def test_36_lock_fstat_and_dirfsync(self):
        """§7.1 Nr. 36 (in-process, Env gepinnt): cron.lock als FIFO bzw.
        fremder Eigentuemer -> Exit 13, Diagnose nennt cron.lock, kein
        crontab-Aufruf, keine Temp, Lock-fd geschlossen. Backup: os.fsync-Spy
        sieht Datei-fd und Dir-FD nach dem Rename (mind. 2 Aufrufe); fsync-
        Fehlerpfad (Dir-FD EIO) -> atomic_write_file wirft GuardError
        (Temp bereits crontab.bak, kein _unlink_at), cmd_append liefert Exit
        13 mit "backup to ... failed" und EIO, 0 Install-Aufrufe, CRON_FILE
        unveraendert, keine Temp, Backup vorhanden. Kandidaten-GuardError:
        zweiter Temp-open wirft EACCES -> Exit 13, Diagnose "candidate file
        could not be written", 0 Install-Aufrufe, Backup roh 0600, keine Temp,
        fds zu, Lock frei. Cleanup-Best-Effort (N-21): werfender os.close-
        bzw. _unlink_at-Spy (PermissionError) erhaelt Exit 13/Diagnose; Temp-
        Rest nach fehlgeschlagenem Unlink raeumt der naechste Lauf weg."""
        self.write_stub()
        argv = self.append_args([LINE_A])[1:]

        # 1) cron.lock als FIFO -> Exit 13, FIFO unberuehrt, fd zu.
        xdg1 = os.path.join(self.sandbox, "xdg-36-fifo")
        cron1 = os.path.join(self.sandbox, "cron-36-fifo.txt")
        calls1 = os.path.join(self.sandbox, "calls-36-fifo.log")
        cache1 = os.path.join(xdg1, "midea-ieco")
        os.makedirs(cache1, mode=0o700)
        os.chmod(xdg1, 0o700)
        os.chmod(cache1, 0o700)
        fifo = os.path.join(cache1, "cron.lock")
        os.mkfifo(fifo, 0o600)
        opened = []
        closed = []
        real_close, open_ctx, close_ctx = self._record_os_io(opened, closed)
        env = self.env(
            XDG_CACHE_HOME=xdg1,
            FAKE_CRONTAB_FILE=cron1,
            FAKE_CALLS=calls1,
        )
        with mock.patch.dict(os.environ, env, clear=True), \
                open_ctx, close_ctx:
            rc, out, err = self._inprocess_cmd_append(argv, b"")
        self.assertEqual(rc, 13)
        self.assertEqual(out.count(b"\n"), 1, out)
        self.assertIn(b"cron.lock", out)
        self.assertIn(b"not a regular file", out)
        self.assertEqual(err, b"")
        self.assertEqual(self.calls_for(calls1), [])
        self.assertTrue(stat.S_ISFIFO(os.stat(fifo).st_mode))
        self.assertEqual(self.temp_leftovers(cache1), [])
        for _path, fd in opened:
            self.assertIn(fd, closed)
            self.assert_fd_gone(fd)

        # 2) cron.lock mit fremdem Eigentuemer (os.fstat-Mock) -> Exit 13.
        xdg2 = os.path.join(self.sandbox, "xdg-36-owner")
        cron2 = os.path.join(self.sandbox, "cron-36-owner.txt")
        calls2 = os.path.join(self.sandbox, "calls-36-owner.log")
        cache2 = os.path.join(xdg2, "midea-ieco")
        os.makedirs(cache2, mode=0o700)
        os.chmod(xdg2, 0o700)
        os.chmod(cache2, 0o700)
        real_fstat = os.fstat
        opened = []
        closed = []
        real_close, open_ctx, close_ctx = self._record_os_io(opened, closed)

        def fstat_spy(fd):
            st = real_fstat(fd)
            if any(path == "cron.lock" and ofd == fd for path, ofd in opened):
                fake_uid = os.geteuid() + 1
                values = list(st)
                # st_uid Position in os.stat_result variiert; NamedTuple-Ersatz
                # ueber stat_result-Attribute:
                fake = mock.Mock(wraps=st)
                fake.st_mode = st.st_mode
                fake.st_uid = fake_uid
                fake.st_gid = st.st_gid
                return fake
            return st

        env = self.env(
            XDG_CACHE_HOME=xdg2,
            FAKE_CRONTAB_FILE=cron2,
            FAKE_CALLS=calls2,
        )
        with mock.patch.dict(os.environ, env, clear=True), \
                open_ctx, close_ctx, \
                mock.patch.object(mc.os, "fstat", side_effect=fstat_spy):
            rc, out, err = self._inprocess_cmd_append(argv, b"")
        self.assertEqual(rc, 13)
        self.assertEqual(out.count(b"\n"), 1, out)
        self.assertIn(b"cron.lock", out)
        self.assertIn(b"owned by uid", out)
        self.assertEqual(self.calls_for(calls2), [])
        self.assertEqual(self.temp_leftovers(cache2), [])
        for _path, fd in opened:
            self.assertIn(fd, closed)
            self.assert_fd_gone(fd)

        # 3) fsync-Spy auf atomic_write_file: Datei-fd + Dir-FD nach Rename.
        base3 = os.path.join(self.sandbox, "dir-36")
        os.mkdir(base3, 0o700)
        os.chmod(base3, 0o700)
        dir_fd = os.open(
            base3,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        real_fsync = os.fsync
        fsync_calls = []

        def fsync_spy(fd):
            fsync_calls.append(fd)
            return real_fsync(fd)

        try:
            with mock.patch.dict(os.environ, self.env(), clear=True), \
                    mock.patch.object(mc.os, "fsync", side_effect=fsync_spy):
                mc.atomic_write_file(dir_fd, "crontab.bak", b"backup-data")
        finally:
            os.close(dir_fd)
        self.assertGreaterEqual(len(fsync_calls), 2)
        self.assertEqual(fsync_calls[-1], dir_fd)
        self.assertTrue(any(fd != dir_fd for fd in fsync_calls))
        bak = os.path.join(base3, "crontab.bak")
        with open(bak, "rb") as f:
            self.assertEqual(f.read(), b"backup-data")
        self.assertEqual(stat.S_IMODE(os.stat(bak).st_mode), 0o600)
        self.assertEqual(self.temp_leftovers(base3), [])

        # 4) fsync-Fehlerpfad: direkt atomic_write_file -> GuardError,
        #    Backup umbenannt, kein _unlink_at (tmp ist None).
        real_fsync = os.fsync
        calls_count = []

        def failing_fsync(fd):
            calls_count.append(fd)
            if len(calls_count) == 2:
                raise OSError(errno.EIO, "simulated EIO on dir fd")
            return real_fsync(fd)

        base4 = os.path.join(self.sandbox, "dir-36-fail")
        os.mkdir(base4, 0o700)
        os.chmod(base4, 0o700)
        dir_fd = os.open(
            base4,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            with mock.patch.dict(os.environ, self.env(), clear=True), \
                    mock.patch.object(mc.os, "fsync", side_effect=failing_fsync), \
                    mock.patch.object(
                        mc, "_unlink_at",
                        side_effect=AssertionError("_unlink_at must not run"),
                    ):
                with self.assertRaises(mc.GuardError) as ctx:
                    mc.atomic_write_file(dir_fd, "crontab.bak", b"alt-data")
        finally:
            os.close(dir_fd)
        self.assertIn("EIO", str(ctx.exception))
        bak = os.path.join(base4, "crontab.bak")
        with open(bak, "rb") as f:
            self.assertEqual(f.read(), b"alt-data")
        self.assertEqual(self.temp_leftovers(base4), [])

        # 5) cmd_append-Backup-Schritt mit fsync-Fehler: Exit 13, Diagnose,
        #    0 Install-Aufrufe, CRON_FILE unveraendert, keine Temp, Backup da.
        xdg5 = os.path.join(self.sandbox, "xdg-36-backupfail")
        cron5 = os.path.join(self.sandbox, "cron-36-backupfail.txt")
        calls5 = os.path.join(self.sandbox, "calls-36-backupfail.log")
        cache5 = os.path.join(xdg5, "midea-ieco")
        original5 = b"# original 36\n"
        with open(cron5, "wb") as f:
            f.write(original5)
        fsync_count5 = []

        def failing_fsync5(fd):
            fsync_count5.append(fd)
            if len(fsync_count5) == 2:
                raise OSError(errno.EIO, "simulated EIO on dir fd")
            return real_fsync(fd)

        opened = []
        closed = []
        real_close, open_ctx, close_ctx = self._record_os_io(opened, closed)
        env = self.env(
            XDG_CACHE_HOME=xdg5,
            FAKE_CRONTAB_FILE=cron5,
            FAKE_CALLS=calls5,
        )
        with mock.patch.dict(os.environ, env, clear=True), \
                open_ctx, close_ctx, \
                mock.patch.object(
                    mc.os, "fsync", side_effect=failing_fsync5
                ):
            rc, out, err = self._inprocess_cmd_append(
                argv, original5.rstrip(b"\n")
            )
        self.assertEqual(rc, 13)
        self.assertEqual(out.count(b"\n"), 1, out)
        backup5 = os.path.join(cache5, "crontab.bak")
        self.assertIn(f"backup to {backup5} failed".encode(), out)
        self.assertIn(b"EIO", out)
        self.assertEqual(err, b"")
        installs = [
            line for line in self.calls_for(calls5)
            if line.startswith("install ")
        ]
        self.assertEqual(installs, [])
        with open(cron5, "rb") as f:
            self.assertEqual(f.read(), original5)
        self.assertEqual(self.temp_leftovers(cache5), [])
        with open(backup5, "rb") as f:
            self.assertEqual(f.read(), original5)
        self.assertEqual(stat.S_IMODE(os.stat(backup5).st_mode), 0o600)
        for _path, fd in opened:
            self.assertIn(fd, closed)
            self.assert_fd_gone(fd)
        self.assert_lock_free(cache5)

        # 6) Kandidaten-GuardError-Pfad: zweiter Temp-open (Kandidat) wirft
        #    EACCES -> Exit 13, Diagnose, 0 Install-Aufrufe, Backup roh 0600,
        #    keine Temp, fds zu, Lock frei.
        xdg6 = os.path.join(self.sandbox, "xdg-36-candfail")
        cron6 = os.path.join(self.sandbox, "cron-36-candfail.txt")
        calls6 = os.path.join(self.sandbox, "calls-36-candfail.log")
        cache6 = os.path.join(xdg6, "midea-ieco")
        original6 = b"# original cand\n"
        with open(cron6, "wb") as f:
            f.write(original6)
        real_open6 = os.open
        temp_opens = []

        opened = []
        closed = []
        env = self.env(
            XDG_CACHE_HOME=xdg6,
            FAKE_CRONTAB_FILE=cron6,
            FAKE_CALLS=calls6,
        )
        real_close = os.close

        def open_spy6(path, flags, *args, **kwargs):
            name = str(path)
            if name.startswith("cron.") and name.endswith(".tmp"):
                temp_opens.append(name)
                if len(temp_opens) == 2:
                    raise OSError(errno.EACCES, "candidate denied")
            fd = real_open6(path, flags, *args, **kwargs)
            opened.append((path, fd))
            return fd

        def close_spy6(fd):
            closed.append(fd)
            return real_close(fd)

        temp_opens = []
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mc.os, "open", side_effect=open_spy6), \
                mock.patch.object(mc.os, "close", side_effect=close_spy6):
            rc, out, err = self._inprocess_cmd_append(
                argv, original6.rstrip(b"\n")
            )
        self.assertEqual(rc, 13)
        self.assertEqual(out.count(b"\n"), 1, out)
        self.assertIn(b"candidate file could not be written", out)
        self.assertEqual(err, b"")
        self.assertEqual(len(temp_opens), 2)
        installs = [
            line for line in self.calls_for(calls6)
            if line.startswith("install ")
        ]
        self.assertEqual(installs, [])
        with open(cron6, "rb") as f:
            self.assertEqual(f.read(), original6)
        backup6 = os.path.join(cache6, "crontab.bak")
        with open(backup6, "rb") as f:
            self.assertEqual(f.read(), original6)
        self.assertEqual(stat.S_IMODE(os.stat(backup6).st_mode), 0o600)
        self.assertEqual(self.temp_leftovers(cache6), [])
        for _path, fd in opened:
            self.assertIn(fd, closed)
            self.assert_fd_gone(fd)
        self.assert_lock_free(cache6)

        # 7) Cleanup-Best-Effort (N-21): Backup-Fehlerpfad mit werfendem
        #    os.close-Spy (PermissionError) -> Exit 13/Diagnose bleiben.
        xdg7 = os.path.join(self.sandbox, "xdg-36-closefail")
        cron7 = os.path.join(self.sandbox, "cron-36-closefail.txt")
        calls7 = os.path.join(self.sandbox, "calls-36-closefail.log")
        cache7 = os.path.join(xdg7, "midea-ieco")
        original7 = b"# original close\n"
        with open(cron7, "wb") as f:
            f.write(original7)
        fsync_count7 = []

        def failing_fsync7(fd):
            fsync_count7.append(fd)
            if len(fsync_count7) == 2:
                raise OSError(errno.EIO, "simulated EIO on dir fd")
            return real_fsync(fd)

        opened = []
        real_open7 = os.open
        real_close7 = os.close
        held_fds7 = []

        def open_spy7(path, flags, *args, **kwargs):
            fd = real_open7(path, flags, *args, **kwargs)
            opened.append((path, fd))
            return fd

        def boom_close7(fd):
            # Nur unsere Lock-/Dir-fds scheitern lassen; die Pipe-fds des
            # crontab-Unterprozesses schliessen normal.
            if fd in held_fds7:
                raise PermissionError(1, "close denied")
            return real_close7(fd)

        real_ocd7 = mc.open_cache_dir
        real_al7 = mc.acquire_lock

        def ocd_spy7(*args, **kwargs):
            fd = real_ocd7(*args, **kwargs)
            held_fds7.append(fd)
            return fd

        def al_spy7(*args, **kwargs):
            fd = real_al7(*args, **kwargs)
            held_fds7.append(fd)
            return fd

        env = self.env(
            XDG_CACHE_HOME=xdg7,
            FAKE_CRONTAB_FILE=cron7,
            FAKE_CALLS=calls7,
        )
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mc.os, "open", side_effect=open_spy7), \
                mock.patch.object(mc.os, "close", side_effect=boom_close7), \
                mock.patch.object(mc.os, "fsync", side_effect=failing_fsync7), \
                mock.patch.object(mc, "open_cache_dir", side_effect=ocd_spy7), \
                mock.patch.object(mc, "acquire_lock", side_effect=al_spy7):
            rc, out, err = self._inprocess_cmd_append(
                argv, original7.rstrip(b"\n")
            )
        self._cleanup_fds(opened, real_close)
        self.assertEqual(rc, 13)
        self.assertEqual(out.count(b"\n"), 1, out)
        self.assertIn(
            f"backup to {os.path.join(cache7, 'crontab.bak')} failed".encode(),
            out,
        )
        self.assertEqual(err, b"")
        self.assertEqual(self.temp_leftovers(cache7), [])

        # 8) Cleanup-Best-Effort (N-21): Kandidaten-Fehlerpfad mit werfendem
        #    _unlink_at-Spy (PermissionError): Exit 13/Diagnose bleiben, der
        #    Temp-Rest wird vom naechsten Lauf unter Lock entfernt.
        xdg8 = os.path.join(self.sandbox, "xdg-36-unlinkfail")
        cron8 = os.path.join(self.sandbox, "cron-36-unlinkfail.txt")
        calls8 = os.path.join(self.sandbox, "calls-36-unlinkfail.log")
        cache8 = os.path.join(xdg8, "midea-ieco")
        original8 = b"# original unlink\n"
        with open(cron8, "wb") as f:
            f.write(original8)
        real_open8 = os.open
        real_write8 = os.write
        write_calls8 = []

        def write_spy8(fd, data):
            write_calls8.append(fd)
            if len(write_calls8) == 2:
                raise OSError(errno.EIO, "simulated disk full")
            return real_write8(fd, data)

        env = self.env(
            XDG_CACHE_HOME=xdg8,
            FAKE_CRONTAB_FILE=cron8,
            FAKE_CALLS=calls8,
        )
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mc.os, "write", side_effect=write_spy8), \
                mock.patch.object(
                    mc, "_unlink_at",
                    side_effect=PermissionError(1, "unlink denied"),
                ):
            rc, out, err = self._inprocess_cmd_append(
                argv, original8.rstrip(b"\n")
            )
        self.assertEqual(rc, 13)
        self.assertEqual(out.count(b"\n"), 1, out)
        self.assertIn(b"candidate file could not be written", out)
        self.assertEqual(err, b"")
        leftovers = self.temp_leftovers(cache8)
        self.assertEqual(len(leftovers), 1, leftovers)
        self.assertEqual(len(write_calls8), 2)
        with open(cron8, "rb") as f:
            self.assertEqual(f.read(), original8)
        # Naechster Lauf unter Lock raeumt den Temp-Rest weg -> Exit 0.
        calls8b = os.path.join(self.sandbox, "calls-36-unlinkfail-2.log")
        env8b = self.env(
            XDG_CACHE_HOME=xdg8,
            FAKE_CRONTAB_FILE=cron8,
            FAKE_CALLS=calls8b,
        )
        proc = self.run_helper(
            self.append_args([LINE_A]),
            stdin=original8.rstrip(b"\n"),
            env=env8b,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.temp_leftovers(cache8), [])

    def test_37_signal_temp_window_cleanup(self):
        """§7.1 Nr. 37 (F-0002/F-0026/F-0009, Env gepinnt): deterministisches
        Temp-Fenster (Wrapper um _create_temp sendet SIGTERM nach der
        Original-Erzeugung; Handler aus _install_signal_handlers): atomic_
        write_file und cmd_append-Kandidat (gefiltert) hinterlassen keine
        cron.*.tmp. Subfall A: wiederholtes Signal nach Once-Abbruch (SIG_IGN)
        aendert Exit 143 nicht und bricht Cleanup nicht ab (inkl. _unlink_at-
        und proc.wait-Variante, werfender _unlink_at-Spy). Subfall B: erstes
        Signal waehrend Cleanup ohne Vorsignal (a _unlink_at, b os.close der
        Lock-/Dir-fd, c proc.wait vor Original-wait) wird erst nach
        vollstaendigem Abbau zugestellt (SystemExit 143/130/131). Subfall C:
        erstes Signal je Funktion (C1 open_cache_dir Leaf-/Parent-fd, C2
        _ensure_cache_parent Ketten-fd, C3 acquire_lock Lock-fd, C4
        _create_temp Temp-fd) je Signal, nur post-Zuweisungs-Hooks (kein
        os.open-Signal-Hook), fds/Temp best-effort aufgeraeumt, SystemExit
        unveraendert (kein GuardError/Exit 13); Cleanup-Best-Effort-Varianten
        mit werfendem os.close-/unlink-Spy (PermissionError)."""
        self.write_stub()
        argv = self.append_args([LINE_A])[1:]
        sigs = (signal.SIGTERM, signal.SIGINT, signal.SIGQUIT)
        original = b"# original 37\n"
        dir_flags = (
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )

        def make_state(tag):
            xdg = os.path.join(self.sandbox, f"xdg-37-{tag}")
            cache = os.path.join(xdg, "midea-ieco")
            cron_file = os.path.join(self.sandbox, f"cron-37-{tag}.txt")
            calls = os.path.join(self.sandbox, f"calls-37-{tag}.log")
            with open(cron_file, "wb") as f:
                f.write(original)
            env = self.env(
                XDG_CACHE_HOME=xdg,
                FAKE_CRONTAB_FILE=cron_file,
                FAKE_CALLS=calls,
            )
            return xdg, cache, cron_file, calls, env

        candidate = mc.build_candidate(original, [LINE_A.encode()], MARKER)

        # ---- Fenster: atomic_write_file direkt ------------------------
        dir_path = os.path.join(self.sandbox, "dir-37-win")
        os.mkdir(dir_path, 0o700)
        os.chmod(dir_path, 0o700)
        dir_fd = os.open(dir_path, dir_flags)
        real_create = mc._create_temp

        def window_create(d, data):
            name = real_create(d, data)
            os.kill(os.getpid(), signal.SIGTERM)
            return name

        try:
            with mock.patch.dict(
                os.environ, self.env(), clear=True
            ), self._signal_test_env():
                mc._install_signal_handlers()
                with mock.patch.object(
                    mc, "_create_temp", side_effect=window_create
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        mc.atomic_write_file(dir_fd, "crontab.bak", b"alt-w")
                self.assertEqual(ctx.exception.code, 143)
        finally:
            os.close(dir_fd)
        self.assertEqual(self.temp_leftovers(dir_path), [])
        with open(os.path.join(dir_path, "crontab.bak"), "rb") as f:
            self.assertEqual(f.read(), b"alt-w")

        # ---- Fenster: cmd_append-Kandidat (gefilterter Wrapper) --------
        _xdg, cache, cron_file, _calls, env = make_state("win-cand")
        seen_data = []

        def cand_window_create(d, data):
            name = real_create(d, data)
            seen_data.append(data)
            if data == candidate:
                os.kill(os.getpid(), signal.SIGTERM)
            return name

        with mock.patch.dict(os.environ, env, clear=True), \
                self._signal_test_env():
            mc._install_signal_handlers()
            with mock.patch.object(
                mc, "_create_temp", side_effect=cand_window_create
            ):
                with self.assertRaises(SystemExit) as ctx:
                    self._inprocess_cmd_append(
                        argv, original.rstrip(b"\n")
                    )
            self.assertEqual(ctx.exception.code, 143)
        self.assertEqual(seen_data, [original, candidate])
        self.assertEqual(self.temp_leftovers(cache), [])
        with open(cron_file, "rb") as f:
            self.assertEqual(f.read(), original)
        backup = os.path.join(cache, "crontab.bak")
        with open(backup, "rb") as f:
            self.assertEqual(f.read(), original)
        self.assert_lock_free(cache)

        # ---- Subfall A: wiederholtes Signal nach Once-Abbruch ---------
        for second_sig in sigs:
            with self.subTest(case="A-unlink", second=second_sig.name):
                tag = f"a-{second_sig.name.lower()}"
                _xdg, cache, cron_file, _calls, env = make_state(tag)
                opened = []
                closed = []
                real_close_a, open_ctx_a, close_ctx_a = self._record_os_io(
                    opened, closed
                )
                real_unlink = mc._unlink_at
                second_sent = []

                def create_a(d, data):
                    name = real_create(d, data)
                    if data == candidate:
                        os.kill(os.getpid(), signal.SIGTERM)
                    return name

                def unlink_a(d, name):
                    second_sent.append(name)
                    os.kill(os.getpid(), second_sig)
                    return real_unlink(d, name)

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), open_ctx_a, close_ctx_a:
                    mc._install_signal_handlers()
                    with mock.patch.object(
                        mc, "_create_temp", side_effect=create_a
                    ), mock.patch.object(
                        mc, "_unlink_at", side_effect=unlink_a
                    ):
                        with self.assertRaises(SystemExit) as ctx:
                            self._inprocess_cmd_append(
                                argv, original.rstrip(b"\n")
                            )
                    self.assertEqual(ctx.exception.code, 143)
                self.assertEqual(len(second_sent), 1)
                self.assertEqual(self.temp_leftovers(cache), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(f.read(), original)
                for _p, fd in opened:
                    self.assertIn(fd, closed)
                    self.assert_fd_gone(fd)
                self.assert_lock_free(cache)

        # A-wait: erstes Signal per Handler in communicate()-Wrapper
        # (Install-Kind laeuft/schlaeft), zweites Signal im proc.wait-Wrapper.
        with self.subTest(case="A-wait"):
            self.write_stub(
                install_body=(
                    'printf \'%s\\n\' "$$" > "$FAKE_PIDFILE"\n'
                    'printf \'ready\\n\' > "$FAKE_FIFO"\n'
                    "exec /bin/sleep 30\n"
                )
            )
            fifo = os.path.join(self.sandbox, "fifo-37-await")
            pidfile = os.path.join(self.sandbox, "pid-37-await")
            cand = os.path.join(self.sandbox, "cand-37-await.tmp")
            with open(cand, "wb") as f:
                f.write((LINE_A + "\n").encode())
            os.mkfifo(fifo, 0o600)
            env = self.env(FAKE_FIFO=fifo, FAKE_PIDFILE=pidfile)
            real_popen_a = subprocess.Popen
            real_comm = real_popen_a.communicate
            real_wait = real_popen_a.wait
            created_a = []
            wait_sent = []

            def popen_a(*args, **kwargs):
                p = real_popen_a(*args, **kwargs)
                created_a.append(p)
                return p

            def comm_a(proc_self, *args, **kwargs):
                if proc_self.args and proc_self.args[0] == "crontab":
                    self.wait_fifo_ready(fifo)
                    os.kill(os.getpid(), signal.SIGTERM)
                return real_comm(proc_self, *args, **kwargs)

            def wait_a(proc_self, *args, **kwargs):
                wait_sent.append(proc_self.pid)
                os.kill(os.getpid(), signal.SIGINT)
                return real_wait(proc_self, *args, **kwargs)

            fake_pid = None
            try:
                with mock.patch.dict(
                    os.environ, env, clear=True
                ), self._signal_test_env():
                    mc._install_signal_handlers()
                    with mock.patch.object(
                        mc.subprocess, "Popen", side_effect=popen_a
                    ), mock.patch.object(
                        real_popen_a, "communicate", comm_a
                    ), mock.patch.object(
                        real_popen_a, "wait", wait_a
                    ):
                        with self.assertRaises(SystemExit) as ctx:
                            mc.crontab_install(cand)
                    self.assertEqual(ctx.exception.code, 143)
                fake_pid = self.read_pid_file(pidfile)
                self.assertEqual(len(wait_sent), 1)
                self.assertFalse(self.pid_alive(fake_pid))
            finally:
                for p in created_a:
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
                if fake_pid is not None:
                    self.kill_quiet(fake_pid)
                for path in (fifo, pidfile, cand):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                # Default-Stub wiederherstellen - auch wenn der Subfall
                # fehlschlaegt (sonst wuerden Folgesubtests den Sleep-Stub
                # erben).
                self.write_stub()

        # A-unlink mit werfendem _unlink_at-Spy (PermissionError): Original-
        # SystemExit(143) bleibt erhalten, Temp-Rest zulaessig.
        with self.subTest(case="A-unlink-raises"):
            _xdg, cache, cron_file, _calls, env = make_state("a-raise")
            sent_a2 = []

            def create_a2(d, data):
                name = real_create(d, data)
                if data == candidate:
                    os.kill(os.getpid(), signal.SIGTERM)
                return name

            def bad_unlink_a(d, name):
                sent_a2.append(name)
                raise PermissionError(1, "unlink denied")

            with mock.patch.dict(os.environ, env, clear=True), \
                    self._signal_test_env():
                mc._install_signal_handlers()
                with mock.patch.object(
                    mc, "_create_temp", side_effect=create_a2
                ), mock.patch.object(
                    mc, "_unlink_at", side_effect=bad_unlink_a
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                self.assertEqual(ctx.exception.code, 143)
            self.assertEqual(len(sent_a2), 1)
            self.assertEqual(len(self.temp_leftovers(cache)), 1)
            with open(cron_file, "rb") as f:
                self.assertEqual(f.read(), original)

        # ---- Subfall B: erstes Signal waehrend Cleanup -----------------
        # B(a): im _unlink_at-Wrapper (normaler Erfolgs-Cleanup).
        for sig in sigs:
            with self.subTest(case="B-a-unlink", signal=sig.name):
                tag = f"ba-{sig.name.lower()}"
                _xdg, cache, cron_file, _calls, env = make_state(tag)
                opened = []
                closed = []
                real_close_b, open_ctx_b, close_ctx_b = self._record_os_io(
                    opened, closed
                )
                sent_b = []

                def unlink_b(d, name):
                    sent_b.append(name)
                    os.kill(os.getpid(), sig)
                    return real_unlink(d, name)

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), open_ctx_b, close_ctx_b:
                    mc._install_signal_handlers()
                    with mock.patch.object(
                        mc, "_unlink_at", side_effect=unlink_b
                    ):
                        with self.assertRaises(SystemExit) as ctx:
                            self._inprocess_cmd_append(
                                argv, original.rstrip(b"\n")
                            )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(sent_b), 1)
                self.assertEqual(self.temp_leftovers(cache), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(
                        f.read(), original + (LINE_A + "\n").encode()
                    )
                for _p, fd in opened:
                    self.assertIn(fd, closed)
                    self.assert_fd_gone(fd)
                self.assert_lock_free(cache)

        # B(a) mit werfendem _unlink_at-Spy (PermissionError): Original-
        # SystemExit bleibt erhalten, uebrige Cleanup-Schritte laufen.
        with self.subTest(case="B-a-unlink-raises"):
            _xdg, cache, cron_file, _calls, env = make_state("ba-raise")
            opened = []
            closed = []
            real_close_b2, open_ctx_b2, close_ctx_b2 = self._record_os_io(
                opened, closed
            )

            def bad_unlink_b(d, name):
                os.kill(os.getpid(), signal.SIGTERM)
                raise PermissionError(1, "unlink denied")

            with mock.patch.dict(os.environ, env, clear=True), \
                    self._signal_test_env(), open_ctx_b2, close_ctx_b2:
                mc._install_signal_handlers()
                with mock.patch.object(
                    mc, "_unlink_at", side_effect=bad_unlink_b
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                self.assertEqual(ctx.exception.code, 143)
            self.assertEqual(len(self.temp_leftovers(cache)), 1)
            for _p, fd in opened:
                self.assertIn(fd, closed)
                self.assert_fd_gone(fd)
            self.assert_lock_free(cache)

        # B(b): im os.close-Spy fuer Lock-/Dir-fd.
        for sig in sigs:
            with self.subTest(case="B-b-close", signal=sig.name):
                tag = f"bb-{sig.name.lower()}"
                _xdg, cache, cron_file, _calls, env = make_state(tag)
                real_open_b = os.open
                real_close_b = os.close
                real_ocd_b = mc.open_cache_dir
                real_al_b = mc.acquire_lock
                opened_b = []
                closed_b = []
                held_b = []
                sent_b = []

                def open_spy_b(path, flags, *args, **kwargs):
                    fd = real_open_b(path, flags, *args, **kwargs)
                    opened_b.append((path, fd))
                    return fd

                def close_spy_b(fd):
                    if fd in held_b and not sent_b:
                        sent_b.append(fd)
                        os.kill(os.getpid(), sig)
                    closed_b.append(fd)
                    return real_close_b(fd)

                def ocd_spy_b(*args, **kwargs):
                    fd = real_ocd_b(*args, **kwargs)
                    held_b.append(fd)
                    return fd

                def al_spy_b(*args, **kwargs):
                    fd = real_al_b(*args, **kwargs)
                    held_b.append(fd)
                    return fd

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), \
                        mock.patch.object(
                            mc.os, "open", side_effect=open_spy_b
                        ), mock.patch.object(
                            mc.os, "close", side_effect=close_spy_b
                        ), mock.patch.object(
                            mc, "open_cache_dir", side_effect=ocd_spy_b
                        ), mock.patch.object(
                            mc, "acquire_lock", side_effect=al_spy_b
                        ):
                    mc._install_signal_handlers()
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(sent_b), 1)
                self.assertEqual(len(held_b), 2)
                for fd in held_b:
                    self.assertIn(fd, closed_b)
                    self.assert_fd_gone(fd)
                self.assertEqual(self.temp_leftovers(cache), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(
                        f.read(), original + (LINE_A + "\n").encode()
                    )
                self.assert_lock_free(cache)

        # B(b) mit werfendem os.close-Spy (PermissionError): Original-
        # SystemExit bleibt erhalten, kein Traceback/Exit 1.
        with self.subTest(case="B-b-close-raises"):
            _xdg, cache, cron_file, _calls, env = make_state("bb-raise")
            real_open_b2 = os.open
            real_close_b2 = os.close
            real_ocd_b2 = mc.open_cache_dir
            real_al_b2 = mc.acquire_lock
            opened_b2 = []
            held_b2 = []
            sent_b2 = []

            def open_spy_b2(path, flags, *args, **kwargs):
                fd = real_open_b2(path, flags, *args, **kwargs)
                opened_b2.append((path, fd))
                return fd

            def boom_close_b2(fd):
                if fd in held_b2:
                    if not sent_b2:
                        sent_b2.append(fd)
                        os.kill(os.getpid(), signal.SIGTERM)
                    raise PermissionError(1, "close denied")
                return real_close_b2(fd)

            def ocd_spy_b2(*args, **kwargs):
                fd = real_ocd_b2(*args, **kwargs)
                held_b2.append(fd)
                return fd

            def al_spy_b2(*args, **kwargs):
                fd = real_al_b2(*args, **kwargs)
                held_b2.append(fd)
                return fd

            with mock.patch.dict(os.environ, env, clear=True), \
                    self._signal_test_env(), \
                    mock.patch.object(
                        mc.os, "open", side_effect=open_spy_b2
                    ), mock.patch.object(
                        mc.os, "close", side_effect=boom_close_b2
                    ), mock.patch.object(
                        mc, "open_cache_dir", side_effect=ocd_spy_b2
                    ), mock.patch.object(
                        mc, "acquire_lock", side_effect=al_spy_b2
                    ):
                mc._install_signal_handlers()
                with self.assertRaises(SystemExit) as ctx:
                    self._inprocess_cmd_append(
                        argv, original.rstrip(b"\n")
                    )
                self.assertEqual(ctx.exception.code, 143)
            self.assertEqual(len(sent_b2), 1)
            self._cleanup_fds(opened_b2, real_close_b2)
            self.assertEqual(self.temp_leftovers(cache), [])
            with open(cron_file, "rb") as f:
                self.assertEqual(
                    f.read(), original + (LINE_A + "\n").encode()
                )
            self.assert_lock_free(cache)

        # B(c): im proc.wait-Wrapper des Popen-Wrappers (Kill/Reap-Pfad,
        # ausgeloest durch Exception in communicate); Signal VOR Original-wait.
        for sig in sigs:
            with self.subTest(case="B-c-wait", signal=sig.name):
                tag = f"bc-{sig.name.lower()}"
                _xdg, cache, cron_file, _calls, env = make_state(tag)
                created = []
                real_popen = subprocess.Popen
                real_comm = subprocess.Popen.communicate
                real_wait = subprocess.Popen.wait
                sent_c = []

                def popen_spy_c(*args, **kwargs):
                    p = real_popen(*args, **kwargs)
                    created.append(p)
                    return p

                def comm_c(proc_self, *args, **kwargs):
                    if (
                        proc_self.args
                        and proc_self.args[0] == "crontab"
                        and proc_self.args[1] != "-l"
                    ):
                        raise subprocess.SubprocessError(
                            "simulated communicate failure"
                        )
                    return real_comm(proc_self, *args, **kwargs)

                def wait_c(proc_self, *args, **kwargs):
                    if (
                        proc_self.args
                        and proc_self.args[0] == "crontab"
                        and proc_self.args[1] != "-l"
                    ):
                        sent_c.append(proc_self.pid)
                        os.kill(os.getpid(), sig)
                    return real_wait(proc_self, *args, **kwargs)

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), \
                        mock.patch.object(
                            mc.subprocess, "Popen", side_effect=popen_spy_c
                        ), mock.patch.object(
                            real_popen, "communicate", comm_c
                        ), mock.patch.object(
                            real_popen, "wait", wait_c
                        ):
                    mc._install_signal_handlers()
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(sent_c), 1)
                install_procs = [
                    p for p in created
                    if p.args and p.args[1] != "-l"
                ]
                self.assertEqual(len(install_procs), 1)
                self.assertIsNotNone(install_procs[0].returncode)
                self.assertFalse(self.pid_alive(install_procs[0].pid))
                for p in created:
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
                self.assertEqual(self.temp_leftovers(cache), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(f.read(), original)
                self.assert_lock_free(cache)

        # ---- Subfall C: erstes Signal je Funktion, je Signal -----------
        # C1: open_cache_dir (Leaf-fd, Parent-fd); nur post-Zuweisungs-Hooks
        #     (os.fstat des Leaf-fds), kein os.open-Signal-Hook.
        for sig in sigs:
            with self.subTest(case="C1", signal=sig.name):
                tag = f"c1-{sig.name.lower()}"
                _xdg, cache_unused, cron_file, calls, env = make_state(tag)
                xdg = os.path.join(self.sandbox, f"xdg-37-{tag}")
                cache = os.path.join(xdg, "midea-ieco")
                real_open_c1 = os.open
                real_close_c1 = os.close
                real_fstat_c1 = os.fstat
                opened_c1 = []
                closed_c1 = []
                info_c1 = {}
                fired_c1 = []

                def open_spy_c1(path, flags, *args, **kwargs):
                    fd = real_open_c1(path, flags, *args, **kwargs)
                    opened_c1.append((path, fd))
                    if path == "midea-ieco":
                        info_c1["leaf"] = fd
                        info_c1["parent"] = kwargs.get("dir_fd")
                    return fd

                def close_spy_c1(fd):
                    closed_c1.append(fd)
                    return real_close_c1(fd)

                def fstat_spy_c1(fd):
                    st = real_fstat_c1(fd)
                    if fd == info_c1.get("leaf") and not fired_c1:
                        fired_c1.append(fd)
                        self.assertIn(info_c1.get("parent"), closed_c1)
                        os.kill(os.getpid(), sig)
                    return st

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), \
                        mock.patch.object(
                            mc.os, "open", side_effect=open_spy_c1
                        ), mock.patch.object(
                            mc.os, "close", side_effect=close_spy_c1
                        ), mock.patch.object(
                            mc.os, "fstat", side_effect=fstat_spy_c1
                        ):
                    mc._install_signal_handlers()
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(fired_c1), 1)
                self.assertIn("parent", info_c1)
                for _p, fd in opened_c1:
                    self.assertIn(fd, closed_c1)
                    self.assert_fd_gone(fd)
                self.assertFalse(os.path.exists(os.path.join(cache, "cron.lock")))
                self.assertFalse(os.path.exists(os.path.join(cache, "crontab.bak")))
                self.assertEqual(self.temp_leftovers(cache), [])
                self.assertEqual(self.calls_for(calls), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(f.read(), original)

        # C1 Cleanup-Best-Effort: werfender os.close-Spy (PermissionError).
        for sig in sigs:
            with self.subTest(case="C1-close-raises", signal=sig.name):
                tag = f"c1r-{sig.name.lower()}"
                _xdg, _c, cron_file, calls, env = make_state(tag)
                xdg = os.path.join(self.sandbox, f"xdg-37-{tag}")
                real_open_c1r = os.open
                real_close_c1r = os.close
                real_fstat_c1r = os.fstat
                opened_c1r = []
                info_c1r = {}
                fired_c1r = []

                def open_spy_c1r(path, flags, *args, **kwargs):
                    fd = real_open_c1r(path, flags, *args, **kwargs)
                    opened_c1r.append((path, fd))
                    if path == "midea-ieco":
                        info_c1r["leaf"] = fd
                    return fd

                def boom_close_c1r(fd):
                    raise PermissionError(1, "close denied")

                def fstat_spy_c1r(fd):
                    st = real_fstat_c1r(fd)
                    if fd == info_c1r.get("leaf") and not fired_c1r:
                        fired_c1r.append(fd)
                        os.kill(os.getpid(), sig)
                    return st

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), \
                        mock.patch.object(
                            mc.os, "open", side_effect=open_spy_c1r
                        ), mock.patch.object(
                            mc.os, "close", side_effect=boom_close_c1r
                        ), mock.patch.object(
                            mc.os, "fstat", side_effect=fstat_spy_c1r
                        ):
                    mc._install_signal_handlers()
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(fired_c1r), 1)
                self._cleanup_fds(opened_c1r, real_close_c1r)
                self.assertEqual(self.calls_for(calls), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(f.read(), original)

        # C2: _ensure_cache_parent (Vorfahren-fd); Wrapper hookt nur
        #     post-Zuweisungs-os.fstat der Zielkomponente (kein os.open-Hook).
        for sig in sigs:
            with self.subTest(case="C2", signal=sig.name):
                tag = f"c2-{sig.name.lower()}"
                target = os.path.join(self.sandbox, f"missing-cache-{tag}")
                cache = os.path.join(target, "midea-ieco")
                cron_file = os.path.join(self.sandbox, f"cron-37-{tag}.txt")
                calls = os.path.join(self.sandbox, f"calls-37-{tag}.log")
                with open(cron_file, "wb") as f:
                    f.write(original)
                env = self.env(
                    XDG_CACHE_HOME=target,
                    FAKE_CRONTAB_FILE=cron_file,
                    FAKE_CALLS=calls,
                )
                real_open_c2 = os.open
                real_close_c2 = os.close
                real_fstat_c2 = os.fstat
                opened_c2 = []
                closed_c2 = []
                target_box = {}
                fired_c2 = []

                def open_spy_c2(path, flags, *args, **kwargs):
                    fd = real_open_c2(path, flags, *args, **kwargs)
                    opened_c2.append((path, fd))
                    if path == os.path.basename(target):
                        target_box["fd"] = fd
                    return fd

                def close_spy_c2(fd):
                    closed_c2.append(fd)
                    return real_close_c2(fd)

                def fstat_spy_c2(fd):
                    st = real_fstat_c2(fd)
                    if fd == target_box.get("fd") and not fired_c2:
                        fired_c2.append(fd)
                        os.kill(os.getpid(), sig)
                    return st

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), \
                        mock.patch.object(
                            mc.os, "open", side_effect=open_spy_c2
                        ), mock.patch.object(
                            mc.os, "close", side_effect=close_spy_c2
                        ), mock.patch.object(
                            mc.os, "fstat", side_effect=fstat_spy_c2
                        ):
                    mc._install_signal_handlers()
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(fired_c2), 1)
                for _p, fd in opened_c2:
                    self.assertIn(fd, closed_c2)
                    self.assert_fd_gone(fd)
                self.assertTrue(os.path.isdir(target))
                self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o700)
                self.assertFalse(os.path.exists(cache))
                self.assertEqual(self.calls_for(calls), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(f.read(), original)

        # C2 Cleanup-Best-Effort: werfender os.close-Spy.
        for sig in sigs:
            with self.subTest(case="C2-close-raises", signal=sig.name):
                tag = f"c2r-{sig.name.lower()}"
                target = os.path.join(self.sandbox, f"missing-cache-{tag}")
                cron_file = os.path.join(self.sandbox, f"cron-37-{tag}.txt")
                calls = os.path.join(self.sandbox, f"calls-37-{tag}.log")
                with open(cron_file, "wb") as f:
                    f.write(original)
                env = self.env(
                    XDG_CACHE_HOME=target,
                    FAKE_CRONTAB_FILE=cron_file,
                    FAKE_CALLS=calls,
                )
                real_open_c2r = os.open
                real_close_c2r = os.close
                real_fstat_c2r = os.fstat
                opened_c2r = []
                target_box_r = {}
                fired_c2r = []

                def open_spy_c2r(path, flags, *args, **kwargs):
                    fd = real_open_c2r(path, flags, *args, **kwargs)
                    opened_c2r.append((path, fd))
                    if path == os.path.basename(target):
                        target_box_r["fd"] = fd
                    return fd

                def boom_close_c2r(fd):
                    raise PermissionError(1, "close denied")

                def fstat_spy_c2r(fd):
                    st = real_fstat_c2r(fd)
                    if fd == target_box_r.get("fd") and not fired_c2r:
                        fired_c2r.append(fd)
                        os.kill(os.getpid(), sig)
                    return st

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), \
                        mock.patch.object(
                            mc.os, "open", side_effect=open_spy_c2r
                        ), mock.patch.object(
                            mc.os, "close", side_effect=boom_close_c2r
                        ), mock.patch.object(
                            mc.os, "fstat", side_effect=fstat_spy_c2r
                        ):
                    mc._install_signal_handlers()
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(fired_c2r), 1)
                self._cleanup_fds(opened_c2r, real_close_c2r)
                self.assertEqual(self.calls_for(calls), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(f.read(), original)

        # C3: acquire_lock (Lock-fd), direkter Aufruf; Wrapper um fcntl.flock
        #     sendet Signal nach Original-flock.
        for sig in sigs:
            with self.subTest(case="C3", signal=sig.name):
                tag = f"c3-{sig.name.lower()}"
                cache3 = os.path.join(self.sandbox, f"c3-cache-{tag}")
                os.mkdir(cache3, 0o700)
                os.chmod(cache3, 0o700)
                dir_fd = os.open(cache3, dir_flags)
                real_open_c3 = os.open
                real_close_c3 = os.close
                real_flock_c3 = fcntl.flock
                opened_c3 = []
                closed_c3 = []
                lock_box = {}
                fired_c3 = []

                def open_spy_c3(path, flags, *args, **kwargs):
                    fd = real_open_c3(path, flags, *args, **kwargs)
                    opened_c3.append((path, fd))
                    if path == "cron.lock":
                        lock_box["fd"] = fd
                    return fd

                def close_spy_c3(fd):
                    closed_c3.append(fd)
                    return real_close_c3(fd)

                def flock_spy_c3(fd, op):
                    res = real_flock_c3(fd, op)
                    if fd == lock_box.get("fd") and not fired_c3:
                        fired_c3.append(fd)
                        os.kill(os.getpid(), sig)
                    return res

                try:
                    with mock.patch.dict(os.environ, self.env(), clear=True), \
                            self._signal_test_env(), \
                            mock.patch.object(
                                mc.os, "open", side_effect=open_spy_c3
                            ), mock.patch.object(
                                mc.os, "close", side_effect=close_spy_c3
                            ), mock.patch.object(
                                fcntl, "flock", side_effect=flock_spy_c3
                            ):
                        mc._install_signal_handlers()
                        with self.assertRaises(SystemExit) as ctx:
                            mc.acquire_lock(dir_fd, cache3)
                        self.assertEqual(ctx.exception.code, 128 + sig)
                    self.assertEqual(len(fired_c3), 1)
                    lock_fd = lock_box["fd"]
                    self.assertIn(lock_fd, closed_c3)
                    self.assert_fd_gone(lock_fd)
                    probe = os.open(
                        os.path.join(cache3, "cron.lock"), os.O_RDWR
                    )
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(probe, fcntl.LOCK_UN)
                    finally:
                        os.close(probe)
                    self.assertEqual(self.temp_leftovers(cache3), [])
                finally:
                    os.close(dir_fd)

        # C3 im cmd_append-Pfad: aeusseres finally schliesst zusaetzlich dir_fd.
        for sig in sigs:
            with self.subTest(case="C3-cmd_append", signal=sig.name):
                tag = f"c3c-{sig.name.lower()}"
                _xdg, cache_c3c, cron_file, calls, env = make_state(tag)
                real_open_c3c = os.open
                real_close_c3c = os.close
                real_flock_c3c = fcntl.flock
                opened_c3c = []
                closed_c3c = []
                lock_box_c3c = {}
                fired_c3c = []

                def open_spy_c3c(path, flags, *args, **kwargs):
                    fd = real_open_c3c(path, flags, *args, **kwargs)
                    opened_c3c.append((path, fd))
                    if path == "cron.lock":
                        lock_box_c3c["fd"] = fd
                    return fd

                def close_spy_c3c(fd):
                    closed_c3c.append(fd)
                    return real_close_c3c(fd)

                def flock_spy_c3c(fd, op):
                    res = real_flock_c3c(fd, op)
                    if fd == lock_box_c3c.get("fd") and not fired_c3c:
                        fired_c3c.append(fd)
                        os.kill(os.getpid(), sig)
                    return res

                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env(), \
                        mock.patch.object(
                            mc.os, "open", side_effect=open_spy_c3c
                        ), mock.patch.object(
                            mc.os, "close", side_effect=close_spy_c3c
                        ), mock.patch.object(
                            fcntl, "flock", side_effect=flock_spy_c3c
                        ):
                    mc._install_signal_handlers()
                    with self.assertRaises(SystemExit) as ctx:
                        self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                    self.assertEqual(ctx.exception.code, 128 + sig)
                self.assertEqual(len(fired_c3c), 1)
                for _p, fd in opened_c3c:
                    self.assertIn(fd, closed_c3c)
                    self.assert_fd_gone(fd)
                self.assertEqual(self.calls_for(calls), [])
                self.assertEqual(self.temp_leftovers(cache_c3c), [])
                with open(cron_file, "rb") as f:
                    self.assertEqual(f.read(), original)

        # C3 Cleanup-Best-Effort: werfender os.close-Spy.
        for sig in sigs:
            with self.subTest(case="C3-close-raises", signal=sig.name):
                tag = f"c3r-{sig.name.lower()}"
                cache3r = os.path.join(self.sandbox, f"c3-cache-{tag}")
                os.mkdir(cache3r, 0o700)
                os.chmod(cache3r, 0o700)
                dir_fd = os.open(cache3r, dir_flags)
                real_open_c3r = os.open
                real_close_c3r = os.close
                real_flock_c3r = fcntl.flock
                opened_c3r = []
                lock_box_r = {}
                fired_c3r = []

                def open_spy_c3r(path, flags, *args, **kwargs):
                    fd = real_open_c3r(path, flags, *args, **kwargs)
                    opened_c3r.append((path, fd))
                    if path == "cron.lock":
                        lock_box_r["fd"] = fd
                    return fd

                def boom_close_c3r(fd):
                    raise PermissionError(1, "close denied")

                def flock_spy_c3r(fd, op):
                    res = real_flock_c3r(fd, op)
                    if fd == lock_box_r.get("fd") and not fired_c3r:
                        fired_c3r.append(fd)
                        os.kill(os.getpid(), sig)
                    return res

                try:
                    with mock.patch.dict(os.environ, self.env(), clear=True), \
                            self._signal_test_env(), \
                            mock.patch.object(
                                mc.os, "open", side_effect=open_spy_c3r
                            ), mock.patch.object(
                                mc.os, "close", side_effect=boom_close_c3r
                            ), mock.patch.object(
                                fcntl, "flock", side_effect=flock_spy_c3r
                            ):
                        mc._install_signal_handlers()
                        with self.assertRaises(SystemExit) as ctx:
                            mc.acquire_lock(dir_fd, cache3r)
                        self.assertEqual(ctx.exception.code, 128 + sig)
                    self.assertEqual(len(fired_c3r), 1)
                    self._cleanup_fds(opened_c3r, real_close_c3r)
                finally:
                    os.close(dir_fd)

        # C4: _create_temp (Temp-fd), direkter Unit-Aufruf ausserhalb der
        #     Blockade; Wrapper um os.fchmod sendet Signal nach Original-op.
        for sig in sigs:
            with self.subTest(case="C4", signal=sig.name):
                tag = f"c4-{sig.name.lower()}"
                base = os.path.join(self.sandbox, f"c4-dir-{tag}")
                os.mkdir(base, 0o700)
                os.chmod(base, 0o700)
                dir_fd = os.open(base, dir_flags)
                real_open_c4 = os.open
                real_close_c4 = os.close
                real_fchmod_c4 = os.fchmod
                opened_c4 = []
                closed_c4 = []
                fired_c4 = []

                def open_spy_c4(path, flags, *args, **kwargs):
                    fd = real_open_c4(path, flags, *args, **kwargs)
                    opened_c4.append((path, fd))
                    return fd

                def close_spy_c4(fd):
                    closed_c4.append(fd)
                    return real_close_c4(fd)

                def fchmod_spy_c4(fd, mode):
                    res = real_fchmod_c4(fd, mode)
                    if not fired_c4:
                        fired_c4.append(fd)
                        os.kill(os.getpid(), sig)
                    return res

                try:
                    with mock.patch.dict(os.environ, self.env(), clear=True), \
                            self._signal_test_env(), \
                            mock.patch.object(
                                mc.os, "open", side_effect=open_spy_c4
                            ), mock.patch.object(
                                mc.os, "close", side_effect=close_spy_c4
                            ), mock.patch.object(
                                mc.os, "fchmod", side_effect=fchmod_spy_c4
                            ):
                        mc._install_signal_handlers()
                        with self.assertRaises(SystemExit) as ctx:
                            mc._create_temp(dir_fd, b"tempdata")
                        self.assertEqual(ctx.exception.code, 128 + sig)
                    self.assertEqual(len(fired_c4), 1)
                    self.assertEqual(self.temp_leftovers(base), [])
                    for _p, fd in opened_c4:
                        self.assertIn(fd, closed_c4)
                        self.assert_fd_gone(fd)
                finally:
                    os.close(dir_fd)

        # C4 Cleanup-Best-Effort: werfender os.close-Spy -> SystemExit bleibt,
        # Temp wird best-effort geloescht, kein Traceback/Exit 1.
        for sig in sigs:
            with self.subTest(case="C4-close-raises", signal=sig.name):
                tag = f"c4r-{sig.name.lower()}"
                base = os.path.join(self.sandbox, f"c4-dir-{tag}")
                os.mkdir(base, 0o700)
                os.chmod(base, 0o700)
                dir_fd = os.open(base, dir_flags)
                real_open_c4r = os.open
                real_close_c4r = os.close
                real_fchmod_c4r = os.fchmod
                opened_c4r = []
                fired_c4r = []

                def open_spy_c4r(path, flags, *args, **kwargs):
                    fd = real_open_c4r(path, flags, *args, **kwargs)
                    opened_c4r.append((path, fd))
                    return fd

                def boom_close_c4r(fd):
                    raise PermissionError(1, "close denied")

                def fchmod_spy_c4r(fd, mode):
                    res = real_fchmod_c4r(fd, mode)
                    if not fired_c4r:
                        fired_c4r.append(fd)
                        os.kill(os.getpid(), sig)
                    return res

                try:
                    with mock.patch.dict(os.environ, self.env(), clear=True), \
                            self._signal_test_env(), \
                            mock.patch.object(
                                mc.os, "open", side_effect=open_spy_c4r
                            ), mock.patch.object(
                                mc.os, "close", side_effect=boom_close_c4r
                            ), mock.patch.object(
                                mc.os, "fchmod", side_effect=fchmod_spy_c4r
                            ):
                        mc._install_signal_handlers()
                        with self.assertRaises(SystemExit) as ctx:
                            mc._create_temp(dir_fd, b"tempdata")
                        self.assertEqual(ctx.exception.code, 128 + sig)
                    self.assertEqual(len(fired_c4r), 1)
                    self.assertEqual(self.temp_leftovers(base), [])
                    self._cleanup_fds(opened_c4r, real_close_c4r)
                finally:
                    os.close(dir_fd)

        # C4 mit werfendem _unlink_at-Spy (PermissionError): SystemExit
        # bleibt erhalten, Temp-Rest zulaessig.
        for sig in sigs:
            with self.subTest(case="C4-unlink-raises", signal=sig.name):
                tag = f"c4u-{sig.name.lower()}"
                base = os.path.join(self.sandbox, f"c4-dir-{tag}")
                os.mkdir(base, 0o700)
                os.chmod(base, 0o700)
                dir_fd = os.open(base, dir_flags)
                real_fchmod_c4u = os.fchmod
                fired_c4u = []

                def fchmod_spy_c4u(fd, mode):
                    res = real_fchmod_c4u(fd, mode)
                    if not fired_c4u:
                        fired_c4u.append(fd)
                        os.kill(os.getpid(), sig)
                    return res

                try:
                    with mock.patch.dict(os.environ, self.env(), clear=True), \
                            self._signal_test_env(), \
                            mock.patch.object(
                                mc.os, "fchmod", side_effect=fchmod_spy_c4u
                            ), mock.patch.object(
                                mc, "_unlink_at",
                                side_effect=PermissionError(1, "unlink denied"),
                            ):
                        mc._install_signal_handlers()
                        with self.assertRaises(SystemExit) as ctx:
                            mc._create_temp(dir_fd, b"tempdata")
                        self.assertEqual(ctx.exception.code, 128 + sig)
                    self.assertEqual(len(fired_c4u), 1)
                    self.assertEqual(len(self.temp_leftovers(base)), 1)
                finally:
                    os.close(dir_fd)

    def test_38_inherited_sig_ign_respected(self):
        """§7.1 Nr. 38 (F-0015/F-0043/F-0007): Helfer-Subprozess mit
        preexec_fn, das SIGINT, SIGTERM UND SIGQUIT auf SIG_IGN setzt; je
        Signal einzeln: Fake-Install meldet ready per FIFO und wartet
        gebunden auf die Freigabe (go-FIFO); Test sendet das ignorierte
        Signal; der Helfer beendet sich nicht vorzeitig, sondern schliesst
        den Append regulaer mit Exit 0 ab (CRON_FILE enthaelt die neue
        Zeile), keine Temp. Gegenprobe mit normaler Disposition ist
        test_24. Mutation: unbedingtes signal.signal (SIG_IGN-Pruefung
        entfernt) -> Helfer beendet mit 130/143/131 statt Erfolg."""
        original = b"# original 38\n"
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):
            with self.subTest(signal=sig.name):
                tag = sig.name.lower()
                xdg = os.path.join(self.sandbox, f"xdg-38-{tag}")
                cache = os.path.join(xdg, "midea-ieco")
                cron_file = os.path.join(self.sandbox, f"cron-38-{tag}.txt")
                calls = os.path.join(self.sandbox, f"calls-38-{tag}.log")
                fifo = os.path.join(self.sandbox, f"fifo-38-{tag}")
                go_fifo = os.path.join(self.sandbox, f"go-38-{tag}")
                go_opened = os.path.join(self.sandbox, f"goopen-38-{tag}")
                pidfile = os.path.join(self.sandbox, f"pid-38-{tag}")
                with open(cron_file, "wb") as f:
                    f.write(original)
                os.mkfifo(fifo, 0o600)
                os.mkfifo(go_fifo, 0o600)
                os.mkfifo(go_opened, 0o600)
                self.write_stub(
                    install_body=(
                        'printf \'%s\\n\' "$$" > "$FAKE_PIDFILE"\n'
                        'printf \'ready\\n\' > "$FAKE_FIFO"\n'
                        'exec 3<"$FAKE_GO_FIFO"\n'
                        'printf \'ready-go\\n\' > "$FAKE_GO_OPENED_FIFO"\n'
                        "IFS= read -r _go_line <&3\n"
                        "exec 3<&-\n"
                        '/bin/cp "$1" "$FAKE_CRONTAB_FILE"\n'
                        "exit 0\n"
                    )
                )
                env = self.env(
                    XDG_CACHE_HOME=xdg,
                    FAKE_CRONTAB_FILE=cron_file,
                    FAKE_CALLS=calls,
                    FAKE_FIFO=fifo,
                    FAKE_GO_FIFO=go_fifo,
                    FAKE_GO_OPENED_FIFO=go_opened,
                    FAKE_PIDFILE=pidfile,
                )
                # Writer-Seite offen halten, damit der Fake die go-FIFO
                # deterministisch oeffnen und auf die Zeile warten kann.
                go_fd = os.open(go_fifo, os.O_RDWR)

                def ignore_three():
                    for s in (
                        signal.SIGINT, signal.SIGTERM, signal.SIGQUIT
                    ):
                        signal.signal(s, signal.SIG_IGN)

                proc = subprocess.Popen(
                    [sys.executable, mc.__file__, *self.append_args([LINE_A])],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                    cwd=self.sandbox,
                    preexec_fn=ignore_three,
                )
                self.assertIsNotNone(proc.stdin)
                proc.stdin.write(original.rstrip(b"\n"))
                proc.stdin.flush()
                proc.stdin.close()
                proc.stdin = None
                fake_pid = None
                try:
                    self.wait_fifo_ready(fifo)
                    fake_pid = self.read_pid_file(pidfile)
                    os.kill(proc.pid, sig)
                    self.wait_fifo_ready(go_opened)
                    os.write(go_fd, b"go\n")
                    os.close(go_fd)
                    go_fd = None
                    out, err = proc.communicate(timeout=30)
                    self.assertEqual(
                        proc.returncode, 0,
                        f"stdout={out!r} stderr={err!r}",
                    )
                    self.assertEqual(out, b"")
                    self.assertEqual(err, b"")
                    with open(cron_file, "rb") as f:
                        self.assertEqual(
                            f.read(), original + (LINE_A + "\n").encode()
                        )
                    self.assertEqual(self.temp_leftovers(cache), [])
                    backup = os.path.join(cache, "crontab.bak")
                    with open(backup, "rb") as f:
                        self.assertEqual(f.read(), original)
                    self.assertFalse(self.pid_alive(fake_pid))
                finally:
                    if go_fd is not None:
                        try:
                            os.close(go_fd)
                        except OSError:
                            pass
                    if proc.poll() is None:
                        proc.kill()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            pass
                    if fake_pid is not None:
                        self.kill_quiet(fake_pid)
                    for path in (fifo, go_fifo, go_opened, pidfile):
                        try:
                            os.unlink(path)
                        except OSError:
                            pass

    def _write_python_crontab_stub(self):
        """Fake-crontab als Python-Skript mit absolutem Shebang (PATH enthaelt
        nur die Sandbox-bin). -l verhaelt sich normal (Katalog/Fehler) oder
        synchronisiert per FAKE_LIST_SYNC=1 (Masken-Log, ready-FIFO, go-FIFO);
        der Install-Aufruf protokolliert Maske, meldet ready, wartet auf die
        go-FIFO und schreibt erst danach Marker + CRONTAB_FILE."""
        script = (
            f"#!{sys.executable}\n"
            "import os, signal, sys\n"
            "\n"
            "def log_mask():\n"
            "    blocked = sorted(\n"
            "        signal.pthread_sigmask(signal.SIG_BLOCK, set())\n"
            "    )\n"
            "    with open(os.environ['FAKE_MASKLOG'], 'a') as f:\n"
            "        f.write('pid=%d blocked=%s\\n' % (\n"
            "            os.getpid(), ','.join(str(s) for s in blocked)))\n"
            "\n"
            "def ready_and_wait():\n"
            "    log_mask()\n"
            "    with open(os.environ['FAKE_READY_FIFO'], 'w') as f:\n"
            "        f.write('ready\\n')\n"
            "    with open(os.environ['FAKE_GO_FIFO'], 'r') as f:\n"
            "        f.read()\n"
            "\n"
            "argv = sys.argv[1:]\n"
            "if argv and argv[0] == '-l':\n"
            "    with open(os.environ['FAKE_CALLS'], 'a') as f:\n"
            "        f.write('list LC_ALL=%s\\n' % os.environ.get('LC_ALL', ''))\n"
            "    if os.environ.get('FAKE_LIST_SYNC') == '1':\n"
            "        ready_and_wait()\n"
            "    path = os.environ.get('FAKE_CRONTAB_FILE', '')\n"
            "    if path and os.path.exists(path):\n"
            "        with open(path, 'rb') as f:\n"
            "            sys.stdout.buffer.write(f.read())\n"
            "        sys.stdout.buffer.flush()\n"
            "        sys.exit(0)\n"
            "    sys.stderr.write('no crontab for tester\\n')\n"
            "    sys.exit(1)\n"
            "ready_and_wait()\n"
            "with open(os.environ['FAKE_CALLS'], 'a') as f:\n"
            "    f.write('install arg=<%s> count=%d LC_ALL=%s\\n' % (\n"
            "        argv[0] if argv else '', len(argv),\n"
            "        os.environ.get('LC_ALL', '')))\n"
            "with open(os.environ['FAKE_MARKER'], 'w') as f:\n"
            "    f.write('installed\\n')\n"
            "with open(argv[0], 'rb') as f:\n"
            "    data = f.read()\n"
            "with open(os.environ['FAKE_CRONTAB_FILE'], 'wb') as f:\n"
            "    f.write(data)\n"
            "sys.exit(0)\n"
        )
        path = os.path.join(self.bin_dir, "crontab")
        with open(path, "w", encoding="utf-8") as f:
            f.write(script)
        os.chmod(path, 0o755)

    def test_39_signal_during_popen_startup_kills_child(self):
        """§7.1 Nr. 39 (F-0003/F-0006/F-0008, Env gepinnt PATH nur
        Sandbox-bin): Init-/Slow-Exec-Fenster. Normalstart: _execute_child-
        Hook (gefiltert auf Installationsaufruf) wartet ready-synchronisiert
        auf PID+Masken-Log/FIFO des Kinds und sendet erst dann SIGTERM an
        os.getpid(); erwartet SystemExit 143, kein Traceback, Kind-PID
        ESRCH/reaped, kein Marker/Install, keine Temp, Lock frei, Maske ohne
        blockierte INT/TERM/QUIT. Slow-Exec: echter Mid-Exec-Hook (slow_
        preexec blockiert vor dem Exec an einer go-FIFO; separater
        Helferprozess liest Preexec, sendet SIGTERM an den Testprozess und
        gibt frei; Reihenfolge-Log preexec vor signal). read_crontab-Analogie
        (Hook auf -l). Startfehler-Mapping: gefilterter subprocess.Popen-
        Patch (cmd = args[0] if args else kwargs['args']) -> cmd_append Exit
        14, read_crontab ReadError / cmd_read 10. Subfall kill-Fehler
        ueberspringt wait nicht (N-22/F-0005)."""
        self._write_python_crontab_stub()
        original = b"# original 39\n"
        argv = self.append_args([LINE_A])[1:]
        dir_flags = (
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )

        def make_env(tag, extra=None):
            xdg = os.path.join(self.sandbox, f"xdg-39-{tag}")
            cron_file = os.path.join(self.sandbox, f"cron-39-{tag}.txt")
            calls = os.path.join(self.sandbox, f"calls-39-{tag}.log")
            masklog = os.path.join(self.sandbox, f"mask-39-{tag}.log")
            ready_fifo = os.path.join(self.sandbox, f"ready-39-{tag}")
            go_fifo = os.path.join(self.sandbox, f"go-39-{tag}")
            marker = os.path.join(self.sandbox, f"marker-39-{tag}")
            os.mkfifo(ready_fifo, 0o600)
            os.mkfifo(go_fifo, 0o600)
            with open(cron_file, "wb") as f:
                f.write(original)
            env = self.env(
                PATH=self.bin_dir,
                XDG_CACHE_HOME=xdg,
                FAKE_CRONTAB_FILE=cron_file,
                FAKE_CALLS=calls,
                FAKE_MASKLOG=masklog,
                FAKE_READY_FIFO=ready_fifo,
                FAKE_GO_FIFO=go_fifo,
                FAKE_MARKER=marker,
            )
            if extra:
                env.update(extra)
            return {
                "xdg": xdg,
                "cache": os.path.join(xdg, "midea-ieco"),
                "cron_file": cron_file,
                "calls": calls,
                "masklog": masklog,
                "ready_fifo": ready_fifo,
                "go_fifo": go_fifo,
                "marker": marker,
                "env": env,
            }

        def parse_masklog(path):
            rows = []
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    parts = dict(
                        item.split("=", 1) for item in line.split(" ")
                    )
                    blocked = set(
                        int(x) for x in parts["blocked"].split(",") if x
                    )
                    rows.append((int(parts["pid"]), blocked))
            return rows

        def close_children(children):
            for p in children:
                for stream in (p.stdout, p.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass

        def cleanup_children(children):
            for p in children:
                if p.poll() is None:
                    try:
                        p.kill()
                        p.wait(timeout=10)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            close_children(children)

        def cleanup_state(state):
            for path in (
                state["ready_fifo"], state["go_fifo"],
            ):
                try:
                    os.unlink(path)
                except OSError:
                    pass

        # ---- 1) Normalstart: _execute_child-Hook, Install-Aufruf --------
        with self.subTest(case="normal-start"):
            state = make_env("normal")
            env = state["env"]
            children = []
            real_execute = subprocess.Popen._execute_child

            def execute_child_spy(popen_self, *args, **kwargs):
                real_execute(popen_self, *args, **kwargs)
                if (
                    popen_self.args
                    and popen_self.args[0] == "crontab"
                    and popen_self.args[1] != "-l"
                ):
                    children.append(popen_self)
                    self.wait_fifo_ready(state["ready_fifo"])
                    os.kill(os.getpid(), signal.SIGTERM)

            try:
                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env():
                    mc._install_signal_handlers()
                    with mock.patch.object(
                        subprocess.Popen, "_execute_child",
                        execute_child_spy,
                    ):
                        with self.assertRaises(SystemExit) as ctx:
                            self._inprocess_cmd_append(
                                argv, original.rstrip(b"\n")
                            )
                        self.assertEqual(ctx.exception.code, 143)
                self.assertEqual(len(children), 1)
                child = children[0]
                self.assertIsNotNone(child.returncode)
                self.assertFalse(self.pid_alive(child.pid))
                rows = parse_masklog(state["masklog"])
                self.assertEqual(len(rows), 1)
                pid, blocked = rows[0]
                self.assertEqual(pid, child.pid)
                for s in (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):
                    self.assertNotIn(
                        int(s), blocked,
                        f"{s.name} war im Kind blockiert: {blocked}",
                    )
                self.assertFalse(os.path.exists(state["marker"]))
                with open(state["cron_file"], "rb") as f:
                    self.assertEqual(f.read(), original)
                backup = os.path.join(state["cache"], "crontab.bak")
                with open(backup, "rb") as f:
                    self.assertEqual(f.read(), original)
                self.assertEqual(self.temp_leftovers(state["cache"]), [])
                self.assert_lock_free(state["cache"])
                install_lines = [
                    line for line in self.calls_for(state["calls"])
                    if line.startswith("install ")
                ]
                self.assertEqual(install_lines, [])
            finally:
                cleanup_children(children)
                cleanup_state(state)

        # ---- 2) read_crontab-Analogie (Hook auf -l) --------------------
        with self.subTest(case="read-crontab"):
            state = make_env("read", {"FAKE_LIST_SYNC": "1"})
            env = state["env"]
            children = []
            real_execute = subprocess.Popen._execute_child

            def execute_child_spy_list(popen_self, *args, **kwargs):
                real_execute(popen_self, *args, **kwargs)
                if (
                    popen_self.args
                    and popen_self.args[0] == "crontab"
                    and popen_self.args[1] == "-l"
                ):
                    children.append(popen_self)
                    self.wait_fifo_ready(state["ready_fifo"])
                    os.kill(os.getpid(), signal.SIGTERM)

            try:
                with mock.patch.dict(os.environ, env, clear=True), \
                        self._signal_test_env():
                    mc._install_signal_handlers()
                    with mock.patch.object(
                        subprocess.Popen, "_execute_child",
                        execute_child_spy_list,
                    ):
                        with self.assertRaises(SystemExit) as ctx:
                            mc.read_crontab()
                        self.assertEqual(ctx.exception.code, 143)
                self.assertEqual(len(children), 1)
                child = children[0]
                self.assertIsNotNone(child.returncode)
                self.assertFalse(self.pid_alive(child.pid))
                rows = parse_masklog(state["masklog"])
                self.assertEqual(len(rows), 1)
                pid, blocked = rows[0]
                self.assertEqual(pid, child.pid)
                for s in (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):
                    self.assertNotIn(int(s), blocked)
                self.assertFalse(os.path.exists(state["marker"]))
                with open(state["cron_file"], "rb") as f:
                    self.assertEqual(f.read(), original)
            finally:
                cleanup_children(children)
                cleanup_state(state)

        # ---- 3) Slow-Exec mit echtem Mid-Exec-Hook (Helferprozess) ------
        with self.subTest(case="slow-exec"):
            state = make_env("slow")
            env = state["env"]
            preexec_fifo = os.path.join(self.sandbox, "pre-39-slow")
            go_pre_fifo = os.path.join(self.sandbox, "gopre-39-slow")
            order_log = os.path.join(self.sandbox, "order-39-slow.log")
            os.mkfifo(preexec_fifo, 0o600)
            os.mkfifo(go_pre_fifo, 0o600)
            helper_script = os.path.join(self.sandbox, "helper-39-slow.py")
            with open(helper_script, "w", encoding="utf-8") as f:
                f.write(
                    "import os, select, signal, sys\n"
                    "test_pid = int(sys.argv[1])\n"
                    "pre_fifo, go_pre, order_log = sys.argv[2:5]\n"
                    "def log(line):\n"
                    "    fd = os.open(order_log, os.O_WRONLY | os.O_CREAT "
                    "| os.O_APPEND, 0o600)\n"
                    "    try:\n"
                    "        os.write(fd, (line + '\\n').encode())\n"
                    "    finally:\n"
                    "        os.close(fd)\n"
                    "fd = os.open(pre_fifo, os.O_RDONLY | os.O_NONBLOCK)\n"
                    "try:\n"
                    "    ready, _, _ = select.select([fd], [], [], 15.0)\n"
                    "    if not ready:\n"
                    "        sys.exit(2)\n"
                    "    data = os.read(fd, 4096)\n"
                    "finally:\n"
                    "    os.close(fd)\n"
                    "if b'pid' not in data:\n"
                    "    sys.exit(3)\n"
                    "log('signal')\n"
                    "os.kill(test_pid, signal.SIGTERM)\n"
                    "wfd = os.open(go_pre, os.O_WRONLY)\n"
                    "try:\n"
                    "    os.write(wfd, b'go\\n')\n"
                    "finally:\n"
                    "    os.close(wfd)\n"
                    "sys.exit(0)\n"
                )
            env_slow = dict(env)
            env_slow.update({
                "FAKE_MASKLOG": state["masklog"],
                "FAKE_ORDER_LOG": order_log,
                "FAKE_PREEXEC_FIFO": preexec_fifo,
                "FAKE_GO_PRE_FIFO": go_pre_fifo,
            })
            real_unblock = mc._child_unblock_termination_signals
            slow_state = {"slow": False}

            def slow_preexec():
                real_unblock()
                if not slow_state["slow"]:
                    return
                pid = os.getpid()
                blocked = sorted(
                    signal.pthread_sigmask(signal.SIG_BLOCK, set())
                )
                fd = os.open(
                    os.environ["FAKE_MASKLOG"],
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600,
                )
                try:
                    os.write(
                        fd,
                        (
                            "pid=%d blocked=%s\n" % (
                                pid, ",".join(str(s) for s in blocked)
                            )
                        ).encode(),
                    )
                finally:
                    os.close(fd)
                fd = os.open(
                    os.environ["FAKE_ORDER_LOG"],
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600,
                )
                try:
                    os.write(fd, b"preexec\n")
                finally:
                    os.close(fd)
                wfd = os.open(os.environ["FAKE_PREEXEC_FIFO"], os.O_WRONLY)
                try:
                    os.write(wfd, ("pid %d\n" % pid).encode())
                finally:
                    os.close(wfd)
                rfd = os.open(os.environ["FAKE_GO_PRE_FIFO"], os.O_RDONLY)
                try:
                    os.read(rfd, 4096)
                finally:
                    os.close(rfd)

            children = []
            real_popen_slow = subprocess.Popen

            def popen_spy_slow(*args, **kwargs):
                p = real_popen_slow(*args, **kwargs)
                children.append(p)
                return p

            real_crontab_install = mc.crontab_install

            def install_wrapper(path):
                slow_state["slow"] = True
                try:
                    return real_crontab_install(path)
                finally:
                    slow_state["slow"] = False

            helper = None
            try:
                with mock.patch.dict(os.environ, env_slow, clear=True), \
                        self._signal_test_env():
                    mc._install_signal_handlers()
                    with mock.patch.object(
                        mc, "_child_unblock_termination_signals",
                        new=slow_preexec,
                    ), mock.patch.object(
                        mc.subprocess, "Popen", side_effect=popen_spy_slow
                    ), mock.patch.object(
                        mc, "crontab_install", side_effect=install_wrapper
                    ):
                        helper = real_popen_slow(
                            [
                                sys.executable, helper_script,
                                str(os.getpid()), preexec_fifo,
                                go_pre_fifo, order_log,
                            ],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            env=env_slow,
                            cwd=self.sandbox,
                        )
                        with self.assertRaises(SystemExit) as ctx:
                            self._inprocess_cmd_append(
                                argv, original.rstrip(b"\n")
                            )
                        self.assertEqual(ctx.exception.code, 143)
                    helper_out, helper_err = helper.communicate(timeout=20)
                    self.assertEqual(
                        helper.returncode, 0,
                        f"helper stdout={helper_out!r} stderr={helper_err!r}",
                    )
                with open(order_log, encoding="utf-8") as f:
                    order = [line.strip() for line in f if line.strip()]
                self.assertEqual(order[:2], ["preexec", "signal"], order)
                rows = parse_masklog(state["masklog"])
                self.assertTrue(rows, "kein Masken-Log geschrieben")
                pid, blocked = rows[0]
                for s in (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):
                    self.assertNotIn(int(s), blocked)
                self.assertFalse(self.pid_alive(pid))
                install_procs = [
                    p for p in children
                    if p.args and p.args[1] != "-l"
                ]
                self.assertEqual(len(install_procs), 1)
                self.assertIsNotNone(install_procs[0].returncode)
                self.assertFalse(os.path.exists(state["marker"]))
                with open(state["cron_file"], "rb") as f:
                    self.assertEqual(f.read(), original)
                backup = os.path.join(state["cache"], "crontab.bak")
                with open(backup, "rb") as f:
                    self.assertEqual(f.read(), original)
                self.assertEqual(self.temp_leftovers(state["cache"]), [])
                self.assert_lock_free(state["cache"])
            finally:
                if helper is not None and helper.poll() is None:
                    helper.kill()
                    try:
                        helper.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                cleanup_children(children)
                cleanup_state(state)
                for path in (preexec_fifo, go_pre_fifo, order_log,
                             helper_script):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

        # ---- 4) Startfehler-Mapping via gefiltertem Popen-Patch ---------
        with self.subTest(case="start-error-cmd-append"):
            state = make_env("starterr")
            env = state["env"]
            real_popen = subprocess.Popen

            def filtered_start_error(*args, **kwargs):
                kwargs = dict(kwargs)
                cmd = list(args[0] if args else kwargs.pop("args"))
                if cmd[0] == "crontab" and cmd[1] == "-l":
                    return real_popen(cmd, **kwargs)
                if cmd[0] == "crontab" and cmd[1] != "-l":
                    raise subprocess.SubprocessError("preexec failed")
                return real_popen(cmd, **kwargs)

            try:
                with mock.patch.dict(os.environ, env, clear=True):
                    with mock.patch(
                        "subprocess.Popen", side_effect=filtered_start_error
                    ):
                        rc, out, err = self._inprocess_cmd_append(
                            argv, original.rstrip(b"\n")
                        )
                self.assertEqual(rc, 14)
                self.assertEqual(out.count(b"\n"), 1, out)
                self.assertIn(b"crontab could not be executed", out)
                self.assertIn(b"preexec failed", out)
                self.assertEqual(err, b"")
                with open(state["cron_file"], "rb") as f:
                    self.assertEqual(f.read(), original)
                self.assertEqual(self.temp_leftovers(state["cache"]), [])
                self.assert_lock_free(state["cache"])
                install_lines = [
                    line for line in self.calls_for(state["calls"])
                    if line.startswith("install ")
                ]
                self.assertEqual(install_lines, [])
            finally:
                cleanup_state(state)

        with self.subTest(case="start-error-read-crontab"):
            state = make_env("starterr-read")
            env = state["env"]
            real_popen = subprocess.Popen

            def filtered_start_error_list(*args, **kwargs):
                kwargs = dict(kwargs)
                cmd = list(args[0] if args else kwargs.pop("args"))
                if cmd[0] == "crontab" and cmd[1] == "-l":
                    raise subprocess.SubprocessError("preexec failed")
                return real_popen(cmd, **kwargs)

            try:
                with mock.patch.dict(os.environ, env, clear=True):
                    with mock.patch(
                        "subprocess.Popen",
                        side_effect=filtered_start_error_list,
                    ):
                        with self.assertRaises(mc.ReadError) as ctx:
                            mc.read_crontab()
                        self.assertIn("preexec failed", str(ctx.exception))
                        stdin_obj = mock.Mock()
                        stdin_obj.buffer = io.BytesIO(b"")
                        stdout_obj = mock.Mock()
                        stdout_obj.buffer = io.BytesIO()
                        stderr_obj = mock.Mock()
                        stderr_obj.buffer = io.BytesIO()
                        with mock.patch.object(sys, "stdin", stdin_obj), \
                                mock.patch.object(sys, "stdout", stdout_obj), \
                                mock.patch.object(sys, "stderr", stderr_obj):
                            rc = mc.cmd_read()
                        self.assertEqual(rc, 10)
                        out = stdout_obj.buffer.getvalue()
                        self.assertEqual(out.count(b"\n"), 1, out)
                        self.assertIn(b"preexec failed", out)
            finally:
                cleanup_state(state)

        # ---- 5) Subfall kill-Fehler ueberspringt wait nicht (N-22) ------
        with self.subTest(case="kill-error-waits"):
            class FakeProc:
                args = ["crontab", "-l"]
                returncode = None

                def __init__(self, comm_exc):
                    self.comm_exc = comm_exc
                    self.kill_calls = 0
                    self.wait_calls = 0

                def communicate(self):
                    raise self.comm_exc

                def kill(self):
                    self.kill_calls += 1
                    raise ProcessLookupError(3, "no such process")

                def wait(self):
                    self.wait_calls += 1
                    self.returncode = -9
                    return self.returncode

            fake1 = FakeProc(subprocess.SubprocessError("comm failed"))
            with mock.patch.dict(
                os.environ, self.env(), clear=True
            ), mock.patch.object(
                mc.subprocess, "Popen", return_value=fake1
            ):
                with self.assertRaises(OSError) as ctx:
                    mc._run_crontab_captured(["-l"])
            self.assertNotIsInstance(ctx.exception, subprocess.SubprocessError)
            self.assertIn("comm failed", str(ctx.exception))
            self.assertEqual(fake1.kill_calls, 1)
            self.assertEqual(fake1.wait_calls, 1)

            fake2 = FakeProc(SystemExit(143))
            with mock.patch.dict(
                os.environ, self.env(), clear=True
            ), mock.patch.object(
                mc.subprocess, "Popen", return_value=fake2
            ):
                with self.assertRaises(SystemExit) as ctx:
                    mc._run_crontab_captured(["-l"])
            self.assertEqual(ctx.exception.code, 143)
            self.assertEqual(fake2.kill_calls, 1)
            self.assertEqual(fake2.wait_calls, 1)

    def test_40_signal_test_env_restores_after_pending_signal(self):
        """A2 (Linux-CI 'Terminated' in test_37): _signal_test_env verwirft
        beim Verlassen zuerst alle noch blockierten pending Signale aus
        SIGINT/SIGTERM/SIGQUIT unter SIG_IGN und stellt erst danach alte
        Maske und alte Handler (inkl. default_int_handler) exakt wieder
        her. Linux verwirft ein blockiertes Signal trotz SIG_IGN nicht
        (sig_ignored() liefert fuer blockierte Signale false) und haelt es
        pending; beim Entsperren nach Handler-Restore wuerde es an den
        wiederhergestellten Default-Handler zugestellt (Prozess
        'Terminated'). Reihenfolge-Spy: vor dem Entsperren sind alle drei
        Dispositionen SIG_IGN, alte Handler werden erst danach gesetzt;
        normaler und Exception-Pfad, alter Zustand mit
        default_int_handler fuer SIGINT und nichtleerer Maske (SIGUSR1).
        Aufeinanderfolgende Subtests senden je Signal wiederholt ein
        blockiertes SIG_IGN-Signal (kein Zustandsleck). Kindprozess mit
        echtem SIG_DFL/default_int_handler: unter der alten Reihenfolge
        beendet das pending SIGTERM den Prozess auf Linux."""
        sigs = (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT)
        real_signal = signal.signal
        real_mask = signal.pthread_sigmask
        baseline_handlers = {sig: signal.getsignal(sig) for sig in sigs}
        baseline_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())

        def restore_baseline():
            for sig in sigs:
                real_signal(sig, baseline_handlers[sig])
            real_mask(signal.SIG_SETMASK, baseline_mask)

        def assert_teardown_contract(recorded, old_handlers, old_mask):
            """Erste drei Ereignisse: alle drei auf SIG_IGN; dann ein
            SIG_UNBLOCK aller drei; erst danach werden alte Handler gesetzt
            und die alte Maske exakt wiederhergestellt."""
            self.assertEqual(
                sorted(
                    evt[1] for evt in recorded[:3]
                    if evt[0] == "signal" and evt[2] is signal.SIG_IGN
                ),
                sorted(sigs),
                f"Teardown beginnt nicht mit SIG_IGN fuer alle drei: "
                f"{recorded!r}",
            )
            unblock_idx = next(
                (
                    idx for idx, evt in enumerate(recorded)
                    if evt[0] == "mask"
                    and evt[1] == signal.SIG_UNBLOCK
                    and set(evt[2]) >= set(sigs)
                ),
                None,
            )
            self.assertIsNotNone(
                unblock_idx,
                f"kein SIG_UNBLOCK fuer SIGINT/SIGTERM/SIGQUIT: "
                f"{recorded!r}",
            )
            self.assertTrue(
                all(
                    evt[0] == "signal" and evt[2] is signal.SIG_IGN
                    for evt in recorded[:unblock_idx]
                ),
                f"Handler/Maske vor dem Entsperren veraendert: "
                f"{recorded!r}",
            )
            after = recorded[unblock_idx + 1:]
            self.assertEqual(
                [evt for evt in after if evt[0] == "mask"],
                [("mask", signal.SIG_SETMASK, frozenset(old_mask))],
                f"alte Maske nicht exakt wiederhergestellt: {recorded!r}",
            )
            restored = {
                evt[1]: evt[2] for evt in after if evt[0] == "signal"
            }
            self.assertEqual(sorted(restored), sorted(sigs))
            for sig in sigs:
                self.assertIs(
                    restored[sig], old_handlers[sig],
                    f"Handler {sig.name} nicht exakt wiederhergestellt: "
                    f"{recorded!r}",
                )

        try:
            # ---- Reihenfolge-Spy: normaler Pfad und Exception-Pfad ----
            for case in ("normal", "exception"):
                with self.subTest(case=f"order-{case}"):
                    delivered = []

                    def old_term(signum, frame):
                        delivered.append(signum)

                    old_handlers = {
                        signal.SIGINT: signal.default_int_handler,
                        signal.SIGTERM: old_term,
                        signal.SIGQUIT: signal.SIG_DFL,
                    }
                    old_mask = {signal.SIGUSR1}
                    events = []

                    def signal_spy(sig, handler):
                        events.append(("signal", sig, handler))
                        return real_signal(sig, handler)

                    def mask_spy(how, mask):
                        events.append(("mask", how, frozenset(mask)))
                        return real_mask(how, mask)

                    try:
                        for sig, handler in old_handlers.items():
                            real_signal(sig, handler)
                        real_mask(signal.SIG_SETMASK, old_mask)
                        raised = False
                        with mock.patch.object(
                            signal, "signal", side_effect=signal_spy
                        ), mock.patch.object(
                            signal, "pthread_sigmask", side_effect=mask_spy
                        ):
                            try:
                                with self._signal_test_env():
                                    events.clear()
                                    for sig in sigs:
                                        real_signal(sig, signal.SIG_IGN)
                                    real_mask(signal.SIG_BLOCK, set(sigs))
                                    os.kill(os.getpid(), signal.SIGTERM)
                                    if case == "exception":
                                        raise ValueError(
                                            "simulierter Testfehler"
                                        )
                            except ValueError:
                                raised = True
                        recorded = list(events)
                        self.assertEqual(
                            raised, case == "exception",
                            "Exception-Pfad nicht durchlaufen/verschluckt",
                        )
                        self.assertEqual(delivered, [])
                        assert_teardown_contract(
                            recorded, old_handlers, old_mask
                        )
                        for sig, handler in old_handlers.items():
                            self.assertIs(signal.getsignal(sig), handler)
                        self.assertEqual(
                            signal.pthread_sigmask(signal.SIG_BLOCK, set()),
                            old_mask,
                        )
                    finally:
                        restore_baseline()

            # ---- Pending-Signale je Signal, wiederholt, sequenziell ----
            for sig in sigs:
                with self.subTest(case=f"pending-{sig.name}"):
                    for s in sigs:
                        self.assertIs(
                            signal.getsignal(s), baseline_handlers[s],
                            f"Zustand vor {sig.name} nicht sauber",
                        )
                    self.assertEqual(
                        signal.pthread_sigmask(signal.SIG_BLOCK, set()),
                        baseline_mask,
                    )
                    delivered = []

                    def make_sentinel(name, log):
                        def handler(signum, frame):
                            log.append(signum)
                        handler.__name__ = name
                        return handler

                    old_handlers = {
                        s: make_sentinel(f"old_{s.name}", delivered)
                        for s in sigs
                    }
                    events = []

                    def signal_spy(s, handler):
                        events.append(("signal", s, handler))
                        return real_signal(s, handler)

                    def mask_spy(how, mask):
                        events.append(("mask", how, frozenset(mask)))
                        return real_mask(how, mask)

                    try:
                        for s, handler in old_handlers.items():
                            real_signal(s, handler)
                        real_mask(signal.SIG_SETMASK, set())
                        with mock.patch.object(
                            signal, "signal", side_effect=signal_spy
                        ), mock.patch.object(
                            signal, "pthread_sigmask", side_effect=mask_spy
                        ):
                            with self._signal_test_env():
                                events.clear()
                                for s in sigs:
                                    real_signal(s, signal.SIG_IGN)
                                real_mask(signal.SIG_BLOCK, set(sigs))
                                os.kill(os.getpid(), sig)
                                os.kill(os.getpid(), sig)
                        recorded = list(events)
                        self.assertEqual(delivered, [])
                        assert_teardown_contract(
                            recorded, old_handlers, set()
                        )
                        for s, handler in old_handlers.items():
                            self.assertIs(signal.getsignal(s), handler)
                        self.assertEqual(
                            signal.pthread_sigmask(
                                signal.SIG_BLOCK, set()
                            ),
                            set(),
                        )
                    finally:
                        restore_baseline()

            # ---- Kindprozess mit echtem Default-Handler ----
            with self.subTest(case="child-default-handlers"):
                tests_dir = os.path.dirname(os.path.abspath(__file__))
                script = (
                    "import os, signal, sys\n"
                    "sys.path.insert(0, sys.argv[1])\n"
                    "import test_cron\n"
                    "tc = test_cron.CronTestCase()\n"
                    "signal.signal(signal.SIGINT, "
                    "signal.default_int_handler)\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
                    "signal.signal(signal.SIGQUIT, signal.SIG_DFL)\n"
                    "with tc._signal_test_env():\n"
                    "    for s in (signal.SIGINT, signal.SIGTERM, "
                    "signal.SIGQUIT):\n"
                    "        signal.signal(s, signal.SIG_IGN)\n"
                    "    signal.pthread_sigmask(signal.SIG_BLOCK, "
                    "{signal.SIGINT, signal.SIGTERM, signal.SIGQUIT})\n"
                    "    os.kill(os.getpid(), signal.SIGINT)\n"
                    "    os.kill(os.getpid(), signal.SIGTERM)\n"
                    "    os.kill(os.getpid(), signal.SIGTERM)\n"
                    "    os.kill(os.getpid(), signal.SIGQUIT)\n"
                    "assert signal.getsignal(signal.SIGINT) "
                    "is signal.default_int_handler\n"
                    "assert signal.getsignal(signal.SIGTERM) "
                    "is signal.SIG_DFL\n"
                    "assert signal.getsignal(signal.SIGQUIT) "
                    "is signal.SIG_DFL\n"
                    "assert signal.pthread_sigmask("
                    "signal.SIG_BLOCK, set()) == set()\n"
                    "sys.stdout.write('ok\\n')\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", script, tests_dir],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=self.env(),
                    cwd=self.sandbox,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode, 0,
                    f"stdout={proc.stdout!r} stderr={proc.stderr!r}",
                )
                self.assertEqual(proc.stdout, b"ok\n")
                self.assertEqual(proc.stderr, b"")
        finally:
            restore_baseline()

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
            # Python 3.11/3.12 und fruehe 3.13/3.14 (Fix erst 3.13.10+/3.14.1+)
            # flushen in communicate() ein geschlossenes stdin und werfen
            # ValueError ("flush of closed file"). None verhindert den Zugriff
            # auf allen Versionen.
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
