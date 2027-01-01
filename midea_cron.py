# SPDX-FileCopyrightText: 2026 Frank Seidel <frank@f-seidel.de>
# SPDX-License-Identifier: MIT
"""
midea_cron.py

Transaktionaler Schreibhelfer fuer die Benutzer-Crontab des Installers
(install.sh) - stdlib-only, Python 3.11+, POSIX (Linux/macOS).

Zweck
-----
Der Installer haengt seine verwalteten Cron-Zeilen nicht mehr per Pipe
(`{ ... } | crontab -`) an, sondern uebergibt das Schreiben an diesen Helfer.
Der Helfer kapselt die komplette Read-Modify-Write-Sequenz: klassifiziertes
Lesen mit LC_ALL=C, Lock, Doppel-Lesung, CAS gegen den vom Installer geplanten
Snapshot, Kandidatenbau mit Strukturpruefung, atomares Backup, Installation per
`crontab <Datei>` (nie `-`), Readback-Pruefung und Cleanup.

Subkommandos
------------
  read
      Liest die Crontab klassifiziert (`crontab -l`, LC_ALL=C). Bei Erfolg
      gehen die Rohbytes unveraendert auf stdout (auch leer); bei einem nicht
      klassifizierbaren Lesefehler eine einzeilige Diagnose auf stdout und
      Exit 10.
  append --marker <m> [--line <zeile>]...
      Liest den erwarteten Bestand als Rohbytes von stdin, prueft und schreibt
      die angehaengten Zeilen transaktional. stdout bleibt leer; nur bei
      Fehlschlag erscheint dort eine einzeilige Diagnose. Die Exit-Codes stehen
      unten.

Garantien
---------
  * Crontab-Inhalte werden nie textdecodiert - alles bleibt bytes; Pfade und
    Argumente laufen ueber os.fsencode/os.fsdecode.
  * "Keine Crontab" gilt nur bei rc != 0, leerem stdout UND bekannter
    Stderr-Signatur (Vixie/Debian/cronie/Apple `no crontab for ...`,
    systemd-cron gleicher Text auch mit rc 2, BusyBox-ENOENT-Wortlaut). Jeder
    andere Fehler bricht fail-closed ab (Exit 10), es wird nichts geschrieben.
  * Der neue Inhalt wird vor jedem crontab-Aufruf vollstaendig gebaut und
    geprueft (mindestens eine angehaengte Zeile, keine Zeilenumbrueche/CR/NUL
    in angehaengten Zeilen, Marker in jeder angehaengten Zeile, finaler
    Newline, keine fuehrende Leerzeile bei leerem Bestand) und als fertige
    Datei an `crontab <Datei>` uebergeben - nie als Stdin-Strom (`crontab -`).
  * Vor jedem Installationsversuch liegt ein atomar geschriebenes Backup des
    bisherigen Rohbestands unter <Cache>/midea-ieco/crontab.bak (0600 in einem
    0700-Verzeichnis, auch bei leerem Bestand). Kandidaten- und Backup-Temp-
    dateien heissen cron.*.tmp, liegen im selben 0700-Verzeichnis (0600) und
    werden auf jedem Erfolgs-, Fehler- und Abbruchpfad entfernt; nach dem
    Lock-Erwerb werden liegengebliebene cron.*.tmp entfernt.
  * Der Lock ist ein Kernel-flock auf <Cache>/midea-ieco/cron.lock
    (LOCK_EX|LOCK_NB): ein zweiter Schreiber bricht sofort mit Exit 16 ab, und
    nach Prozessende bleibt kein Stale-Lock zurueck.
  * Doppel-Lesung unter Lock erkennt instabile Lesestaende (Exit 11); der
    CAS-Vergleich (normalisiert: nur abschliessende \\n gestrippt, wie $())
    gegen den vom Installer geplanten Snapshot erkennt Aenderungen zwischen
    Plan und Commit (Exit 12).
  * Readback prueft per Zeilen-Multiset, dass jede Zeile des Kandidaten im
    gelesenen Stand mindestens so oft vorkommt; zusaetzliche Header-Kommentare
    (cronie/openSUSE) stoeren nicht. Bei unvollstaendigem Readback gibt es
    KEINEN automatischen Restore - nur eine Diagnose mit Backup-Pfad und
    Restore-Befehl (Exit 15).

Exit-Codes (append)
-------------------
  0   erfolgreich geschrieben und verifiziert
  10  Crontab nicht klassifizierbar lesbar
  11  Doppel-Lesung instabil
  12  Bestand weicht vom geplanten Snapshot (stdin) ab
  13  Vorpruefung/Guard/Cache/Lock/Backup fehlgeschlagen, nichts geschrieben
  14  `crontab <Datei>` abgelehnt (rc != 0), crontab-Stderr als Detail
  15  `crontab` meldete Erfolg, Readback unvollstaendig oder nicht lesbar
  16  Lock belegt (anderer Schreiber)
  Unerwartete Python-Fehler laufen als Traceback auf stderr aus (Exit != 0);
  der Installer bildet sie auf eine generische Schreibfehler-Meldung ab.

Restlimits (bewusst, vgl. tests/KNOWN_GAPS.md)
-----------------------------------------------
  * Zwischen CAS-Vergleich und `crontab <Datei>` bleibt ein Mikrosekunden-
    fenster fuer fremde Schreiber (z.B. gleichzeitiges `crontab -e`);
    `crontab` bietet keine Lock-API. Der eigene Lock schuetzt nur unsere
    Instanzen.
  * flock ist auf NFS eingeschraenkt; der lokale Normalfall ist unberuehrt.
  * BusyBox/Alpine validiert die Datei nicht - garantiert sind nur die Struktur
    unserer Zeilen und die byte-exakte Erhaltung des Bestands.
  * cronie/openSUSE koennen beim Installieren Header-Kommentarzeilen
    voranstellen; das Readback ist dagegen tolerant, akkumuliert sie aber wie
    bisher.
  * crontab.bak ist eine einzige, je Schreibversuch ersetzte Kopie (nicht
    versioniert) und kann fremde Geheimnisse enthalten - bleibt 0600/0700.
  * Ein unbekannter "keine Crontab"-Wortlaut fuehrt fail-closed zu Exit 10.
  * SIGKILL kann hoechstens eine 0600-Tempdatei cron.*.tmp im 0700-Cache
    hinterlassen (naechster Lauf raeumt sie unter Lock weg); die Crontab bleibt
    unveraendert, der Kernel gibt den Lock frei.
  * NUL-Bytes im Bestand verwirft bash in $(); der CAS-Vergleich bricht dann
    fail-closed mit Exit 12 ab.
  * Ein leerer oder relativer XDG_CACHE_HOME wird wie "nicht gesetzt"
    behandelt (Fallback HOME/.cache, dann pwd-Datenbank).
"""

from __future__ import annotations

import errno
import fcntl
import os
import pwd
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from collections import Counter

CACHE_SUBDIR = "midea-ieco"
LOCK_NAME = "cron.lock"
BACKUP_NAME = "crontab.bak"
TEMP_PREFIX = "cron."
TEMP_SUFFIX = ".tmp"
DETAIL_MAX_LEN = 1000

# Stderr-Signaturen fuer "es gibt keine Crontab" (Plan Entscheidung 3). Nur
# zusammen mit rc != 0, leerem stdout und nichtleerem stderr akzeptiert; jeder
# andere Fehler ist ein Lesefehler (fail-closed).
_NO_CRONTAB_PATTERNS = (
    re.compile(rb"no crontab for \S", re.IGNORECASE),
    re.compile(rb"cat: [^\n]*No such file or directory", re.IGNORECASE),
    re.compile(rb"can't open [^\n]*No such file", re.IGNORECASE),
)


class ReadError(Exception):
    """`crontab -l` liess sich nicht klassifizierbar lesen (Exit 10)."""


class GuardError(Exception):
    """Vorpruefung/Guard/Cache/Lock/Backup fehlgeschlagen (Exit 13)."""


class LockBusy(Exception):
    """Der Schreib-Lock ist von einem anderen Prozess belegt (Exit 16)."""


def _one_line(text: str, max_len: int = DETAIL_MAX_LEN) -> str:
    """Fasst Text zu EINER Zeile zusammen und kuerzt ihn auf max_len. Nur
    Zeilen-/Tabulatorzeichen werden zu einem Leerzeichen - mehrfache
    Leerzeichen im Text (z.B. in einem gequoteten Pfad) bleiben erhalten."""
    text = re.sub(r"[\r\n\t\v\f]+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def _one_line_bytes(data: bytes) -> str:
    """Wie _one_line, fuer Diagnosetext aus rohen Stderr-Bytes."""
    return _one_line(data.decode("utf-8", errors="replace"))


def emit_diag(text: str) -> None:
    """Schreibt eine einzeilige, gekuerzte Diagnose (UTF-8) auf stdout."""
    line = _one_line(text)
    sys.stdout.buffer.write(line.encode("utf-8", errors="replace") + b"\n")
    sys.stdout.buffer.flush()


def _crontab_env() -> dict[str, str]:
    """Umgebung fuer crontab-Aufrufe: bestehende Umgebung plus LC_ALL=C."""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    return env


# ---------------------------------------------------------------------------
# Cache-Verzeichnis und Lock
# ---------------------------------------------------------------------------

def resolve_cache_dir() -> str:
    """Loest <Cache>/midea-ieco auf: XDG_CACHE_HOME (nur absolut), sonst
    HOME/.cache (nur absolutes HOME), sonst pwd-Heimatverzeichnis/.cache."""
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    if xdg and os.path.isabs(xdg):
        base = xdg
    else:
        home = os.environ.get("HOME", "")
        if home and os.path.isabs(home):
            base = os.path.join(home, ".cache")
        else:
            base = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".cache")
    return os.path.join(base, CACHE_SUBDIR)


def prepare_cache_dir(cache_dir: str, euid: int | None = None) -> None:
    """Legt das Cache-Verzeichnis an bzw. prueft ein vorhandenes per lstat:
    kein Symlink, Verzeichnis, Eigentuemer == euid; setzt abweichende Rechte
    auf 0700. Jeder Verstoss/Fehler -> GuardError (Exit 13). euid ist nur fuer
    den In-Process-Test der Eigentuemerpruefung injizierbar."""
    if euid is None:
        euid = os.geteuid()
    try:
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise GuardError(
            f"cache directory {cache_dir} could not be created: {exc}"
        ) from exc
    try:
        st = os.lstat(cache_dir)
    except OSError as exc:
        raise GuardError(
            f"cache directory {cache_dir} could not be checked: {exc}"
        ) from exc
    if stat.S_ISLNK(st.st_mode):
        raise GuardError(
            f"cache directory {cache_dir} is a symlink; refusing to use it"
        )
    if not stat.S_ISDIR(st.st_mode):
        raise GuardError(f"cache directory {cache_dir} is not a directory")
    if st.st_uid != euid:
        raise GuardError(
            f"cache directory {cache_dir} is owned by uid {st.st_uid}, "
            f"expected {euid}"
        )
    if stat.S_IMODE(st.st_mode) != 0o700:
        try:
            os.chmod(cache_dir, 0o700)
        except OSError as exc:
            raise GuardError(
                f"cache directory {cache_dir} could not be set to 0700: {exc}"
            ) from exc


def acquire_lock(cache_dir: str) -> int:
    """Oeffnet <cache>/cron.lock (0600, kein Symlink) und nimmt
    flock(LOCK_EX|LOCK_NB). Belegt -> LockBusy (Exit 16); jeder andere Fehler
    -> GuardError (Exit 13). Liefert den offenen Lock-fd."""
    lock_path = os.path.join(cache_dir, LOCK_NAME)
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise GuardError(
            f"lock file {lock_path} could not be opened: {exc}"
        ) from exc
    try:
        os.fchmod(fd, 0o600)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise GuardError(
            f"lock file {lock_path} could not be set to 0600: {exc}"
        ) from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise LockBusy() from None
        raise GuardError(
            f"lock {lock_path} could not be acquired: {exc}"
        ) from exc
    return fd


def cleanup_stale_temps(cache_dir: str) -> None:
    """Entfernt unter dem exklusiven Lock liegengebliebene cron.*.tmp."""
    try:
        names = [entry.name for entry in os.scandir(cache_dir)]
    except OSError as exc:
        raise GuardError(
            f"cache directory {cache_dir} could not be listed: {exc}"
        ) from exc
    for name in names:
        if name.startswith(TEMP_PREFIX) and name.endswith(TEMP_SUFFIX):
            path = os.path.join(cache_dir, name)
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise GuardError(
                    f"stale temp file {path} could not be removed: {exc}"
                ) from exc


# ---------------------------------------------------------------------------
# Klassifiziertes Lesen
# ---------------------------------------------------------------------------

def is_no_crontab_stderr(stderr: bytes) -> bool:
    """True, wenn stderr eine bekannte 'keine Crontab'-Signatur traegt."""
    return any(pattern.search(stderr) for pattern in _NO_CRONTAB_PATTERNS)


def read_crontab() -> bytes:
    """Liest die Crontab klassifiziert (`crontab -l`, LC_ALL=C). Ergebnis:
    Rohbytes; bei erkannter 'keine Crontab'-Signatur b''. Jeder andere
    Fehlschlag -> ReadError."""
    try:
        proc = subprocess.run(
            ["crontab", "-l"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_crontab_env(),
            check=False,
        )
    except OSError as exc:
        raise ReadError(f"crontab -l could not be executed: {exc}") from exc
    if proc.returncode == 0:
        return proc.stdout
    if proc.stdout == b"" and is_no_crontab_stderr(proc.stderr):
        return b""
    detail = _one_line_bytes(proc.stderr) or "no error output"
    raise ReadError(f"crontab -l failed (rc {proc.returncode}): {detail}")


# ---------------------------------------------------------------------------
# Kandidatenbau und Pruefungen (reine Funktionen, in-process testbar)
# ---------------------------------------------------------------------------

def normalize_crontab(raw: bytes) -> bytes:
    """Normalisiert Crontab-Rohbytes wie bash $(): nur abschliessende \\n
    werden gestrippt (alle, nicht nur eines)."""
    return raw.rstrip(b"\n")


def split_crontab_lines(data: bytes) -> list[bytes]:
    """Zerlegt Crontab-Bytes in Zeilen (ohne Zeilenende); der abschliessende
    \\n erzeugt keine zusaetzliche Leerzeile."""
    if not data:
        return []
    parts = data.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
    return parts


def build_candidate(existing: bytes, lines: list[bytes], marker: bytes) -> bytes:
    """Baut den neuen Crontab-Inhalt und prueft die Strukturzusagen (Plan §5
    Schritt 5). Reine Funktion (kein I/O), damit der NUL-Guard in-process
    testbar ist; Verstoss -> GuardError.

    existing: Rohbytes des bisherigen Bestands (oder Snapshot)
    lines:    anzuhangende Zeilen ohne Zeilenende
    marker:   Marker, den jede angehaengte Zeile enthalten muss
    """
    if not marker:
        raise GuardError("marker must not be empty")
    if any(bad in marker for bad in (b"\n", b"\r", b"\x00")):
        raise GuardError("marker contains a forbidden control character")
    if not lines:
        raise GuardError("no --line given; nothing to append")
    for index, line in enumerate(lines, 1):
        if b"\n" in line:
            raise GuardError(f"appended line {index} contains a newline")
        if b"\r" in line:
            raise GuardError(f"appended line {index} contains a carriage return")
        if b"\x00" in line:
            raise GuardError(f"appended line {index} contains a NUL byte")
        if marker not in line:
            raise GuardError(f"appended line {index} is missing the marker")
    base = normalize_crontab(existing)
    candidate = (base + b"\n" if base else b"") + b"".join(
        line + b"\n" for line in lines
    )
    if not candidate:
        raise GuardError("candidate is empty")
    if not candidate.endswith(b"\n"):
        raise GuardError("candidate does not end with a newline")
    available = Counter(split_crontab_lines(candidate))
    needed = Counter(lines)
    if any(available[line] < count for line, count in needed.items()):
        raise GuardError("appended line missing from candidate")
    return candidate


def count_missing_lines(candidate: bytes, readback: bytes) -> int:
    """Anzahl erwarteter Kandidaten-Zeilen, die im Readback als Zeile fehlen.
    Header-tolerantes Zeilen-Multiset: zusaetzliche Readback-Zeilen stoeren
    nicht, mehrfach erwartete Zeilen muessen mindestens so oft vorkommen."""
    have = Counter(split_crontab_lines(readback))
    need = Counter(split_crontab_lines(candidate))
    return sum(max(0, count - have[line]) for line, count in need.items())


def verify_failure_detail(backup_path: str, reason: str) -> str:
    """Detail fuer Exit 15: Backup-Pfad und fertiger Restore-Befehl (kein
    Auto-Restore)."""
    quoted = shlex.quote(backup_path)
    return (
        f"readback verification failed ({reason}); "
        f"backup: {quoted}; restore with: crontab {quoted}"
    )


# ---------------------------------------------------------------------------
# Atomare Dateien
# ---------------------------------------------------------------------------

def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _write_temp(directory: str, data: bytes) -> str:
    """Schreibt data in eine neue cron.*.tmp-Datei (0600, fsync) im selben
    Verzeichnis und liefert deren Pfad. Bei jedem Fehler wird die Tempdatei
    entfernt."""
    fd, path = tempfile.mkstemp(
        dir=directory, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX
    )
    try:
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                fd = -1  # Ownership an das Dateiobjekt uebergegangen
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        return path
    except BaseException:
        _unlink_quiet(path)
        raise


def atomic_write_file(path: str, data: bytes) -> None:
    """Schreibt data atomar nach path (mkstemp im Zielverzeichnis, 0600, fsync,
    os.replace); bei jedem Fehler wird die Tempdatei entfernt."""
    directory = os.path.dirname(path) or "."
    tmp = _write_temp(directory, data)
    try:
        os.replace(tmp, path)
    except BaseException:
        _unlink_quiet(tmp)
        raise


def crontab_install(path: str) -> subprocess.CompletedProcess[bytes]:
    """Startet `crontab <Datei>` mit LC_ALL=C und faengt stdout/stderr als
    Bytes ein - nie `crontab -`. OSError (z.B. crontab fehlt) wird an den
    Aufrufer weitergereicht."""
    return subprocess.run(
        ["crontab", path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_crontab_env(),
        check=False,
    )


# ---------------------------------------------------------------------------
# Kommandozeile
# ---------------------------------------------------------------------------

def parse_append_args(argv: list[str]) -> tuple[bytes, list[bytes]]:
    """Parst `append --marker <m> [--line <zeile>]...`; Argumente werden per
    os.fsencode zu Bytes. Unbekanntes/Fehlendes -> GuardError (Exit 13)."""
    marker: bytes | None = None
    lines: list[bytes] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--marker":
            if index + 1 >= len(argv):
                raise GuardError("--marker requires a value")
            if marker is not None:
                raise GuardError("--marker given more than once")
            marker = os.fsencode(argv[index + 1])
            index += 2
        elif arg == "--line":
            if index + 1 >= len(argv):
                raise GuardError("--line requires a value")
            lines.append(os.fsencode(argv[index + 1]))
            index += 2
        else:
            raise GuardError(f"unexpected argument: {_one_line(arg)}")
    if marker is None:
        raise GuardError("--marker is required")
    return marker, lines


def cmd_read() -> int:
    """Subkommando `read`: Rohbytes auf stdout (Exit 0) oder Diagnose auf
    stdout (Exit 10)."""
    try:
        data = read_crontab()
    except ReadError as exc:
        emit_diag(str(exc))
        return 10
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


def cmd_append(argv: list[str]) -> int:
    """Subkommando `append`: transaktionale Read-Modify-Write-Sequenz
    (Plan §5 Schritte 1-9)."""
    # Schritt 1: Snapshot vollstaendig lesen, BEVOR irgendein frueher Abbruch
    # (Lock belegt, Guard, Cache-Fehler) den Produzenten mit SIGPIPE treffen
    # koennte.
    snapshot = sys.stdin.buffer.read()
    try:
        marker, lines = parse_append_args(argv)
        cache_dir = resolve_cache_dir()
        prepare_cache_dir(cache_dir)
        lock_fd = acquire_lock(cache_dir)
    except LockBusy:
        emit_diag("crontab lock is busy (another writer holds it)")
        return 16
    except GuardError as exc:
        emit_diag(str(exc))
        return 13

    try:
        # Schritt 3: liegengebliebene cron.*.tmp unter dem Lock entfernen.
        try:
            cleanup_stale_temps(cache_dir)
        except GuardError as exc:
            emit_diag(str(exc))
            return 13

        # Schritt 4: Doppel-Lesung + CAS gegen den geplanten Snapshot.
        try:
            first = read_crontab()
            second = read_crontab()
        except ReadError as exc:
            emit_diag(str(exc))
            return 10
        if first != second:
            emit_diag(
                "crontab -l returned different results on two consecutive reads"
            )
            return 11
        existing = normalize_crontab(first)
        if existing != snapshot:
            emit_diag("crontab changed since the installer read it")
            return 12

        # Schritt 5: Kandidat bauen und Struktur pruefen.
        try:
            candidate = build_candidate(first, lines, marker)
        except GuardError as exc:
            emit_diag(str(exc))
            return 13

        # Schritt 6: Backup des bisherigen Rohbestands (auch 0 Byte).
        backup_path = os.path.join(cache_dir, BACKUP_NAME)
        try:
            atomic_write_file(backup_path, first)
        except OSError as exc:
            emit_diag(f"backup to {backup_path} failed: {exc}")
            return 13

        # Schritt 7: Kandidat als Datei an crontab uebergeben (nie `-`).
        try:
            cand_path = _write_temp(cache_dir, candidate)
        except OSError as exc:
            emit_diag(f"candidate file could not be written: {exc}")
            return 13
        try:
            try:
                proc = crontab_install(cand_path)
            except OSError as exc:
                emit_diag(f"crontab could not be executed: {exc}")
                return 14
        finally:
            _unlink_quiet(cand_path)
        if proc.returncode != 0:
            detail = _one_line_bytes(proc.stderr) or "no error output"
            emit_diag(
                f"crontab rejected the new file (rc {proc.returncode}): {detail}"
            )
            return 14

        # Schritt 8: Readback multisetbasiert pruefen; kein Auto-Restore.
        try:
            readback = read_crontab()
        except ReadError as exc:
            emit_diag(
                verify_failure_detail(backup_path, f"readback failed: {exc}")
            )
            return 15
        missing = count_missing_lines(candidate, readback)
        if missing:
            emit_diag(
                verify_failure_detail(
                    backup_path, f"{missing} expected line(s) missing in readback"
                )
            )
            return 15
        return 0
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    """Einstieg: `read` oder `append ...`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        sys.stderr.write(
            "usage: midea_cron.py read | append --marker <m> [--line <line>]...\n"
        )
        return 2
    command, rest = args[0], args[1:]
    if command == "read":
        if rest:
            sys.stderr.write("usage: midea_cron.py read\n")
            return 2
        return cmd_read()
    if command == "append":
        return cmd_append(rest)
    sys.stderr.write(f"unknown command: {_one_line(command)}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
