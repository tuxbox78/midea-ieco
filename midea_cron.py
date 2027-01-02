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
    Newline, leere Marker abgelehnt) und als fertige Datei an `crontab <Datei>`
    uebergeben - nie als Stdin-Strom (`crontab -`).
  * Rohbyte-Erhalt: Der Kandidat uebernimmt die Rohbytes des bisherigen
    Bestands bytegenau als Praefix; nur ein fehlender finaler Zeilenumbruch
    wird ergaenzt (abschliessende Leerzeilen bleiben erhalten; bei leerem
    Bestand entsteht keine fuehrende Leerzeile). Das Backup ist der rohe
    Bestand.
  * Vor jedem Installationsversuch liegt ein atomar geschriebenes Backup des
    bisherigen Rohbestands unter <Cache>/midea-ieco/crontab.bak (0600 in einem
    0700-Verzeichnis, auch bei leerem Bestand); der Verzeichniseintrag wird
    nach dem Rename per fsync(dir_fd) dauerhaft gemacht. Kandidaten- und
    Backup-Tempdateien heissen cron.<16 Hex>.tmp, liegen im selben
    0700-Verzeichnis (0600) und werden auf jedem Erfolgs-, Fehler- und
    Abbruchpfad per Dir-FD best-effort entfernt; nach dem Lock-Erwerb werden
    liegengebliebene cron.*.tmp entfernt.
  * Der Lock ist ein Kernel-flock auf <Cache>/midea-ieco/cron.lock (0600, kein
    Symlink, per fstat als regulaere Datei des eigenen euid geprueft;
    LOCK_EX|LOCK_NB): ein zweiter Schreiber bricht sofort mit Exit 16 ab, und
    nach Prozessende bleibt kein Stale-Lock zurueck.
  * Doppel-Lesung unter Lock erkennt instabile Lesestaende (Exit 11); der
    CAS-Vergleich (normalisiert: nur abschliessende \\n gestrippt, wie $())
    gegen den vom Installer geplanten Snapshot erkennt Aenderungen zwischen
    Plan und Commit (Exit 12).
  * Readback prueft per Zeilen-Multiset, dass jede nichtleere Zeile des
    Kandidaten im gelesenen Stand mindestens so oft vorkommt (Leerzeilen sind
    semantisch leer und loesen keinen Fehlalarm aus); zusaetzliche
    Readback-Zeilen (Header) stoeren nicht. Bei fehlenden Zeilen gibt es KEINEN
    automatischen Restore - nur eine Diagnose mit Backup-Pfad und
    Restore-Befehl (Exit 15). Ist der Readback nach erfolgreichem
    `crontab`-Aufruf nicht lesbar, endet der Helfer mit Exit 17 (eigener
    Fall, ebenfalls mit Backup-Pfad/Restore-Befehl, kein Auto-Restore).
  * Cache-Haertung: Der Cache-Pfad muss absolut und normalisiert sein (keine
    `.`-/`..`-Komponenten, keine leeren Komponenten/Doppelslash, kein
    Trailing-Slash; Verstoss -> GuardError/Exit 13 vor jeder Anlage, kein
    stilles normpath). Die gesamte Elternkette bis `/` wird per
    O_DIRECTORY|O_NOFOLLOW + fstat geprueft; Symlink-/dangling-Komponenten
    werden mit "symlink" abgelehnt, fehlende Komponenten schrittweise per
    dir_fd mit 0700 angelegt (und per fchmod(0700) auch unter restriktivem
    umask nutzbar gemacht). Jede Komponente muss Verzeichnis und Eigentuemer
    in {euid, root} sein, darf nicht weltbeschreibbar (ausser sticky) und
    nicht gruppenbeschreibbar sein (ausser sticky oder user-eigen mit
    gid == egid, nicht weltbeschreibbar und nicht gruppen-/other-traversierbar
    - konservativ `mode & 0o011 == 0` bei mindestens einem Vorfahren, z. B.
    Home/Sandbox 0700; sonst chmod go-w-Hinweis). Alle Dateioperationen (Lock,
    Stale-Cleanup, Backup, Kandidat, Unlink, Rename, fsync) laufen ueber den
    Dir-FD des Cache-Verzeichnisses.
  * Signale: SIGINT/SIGTERM/SIGQUIT werden in main() nur registriert, wenn die
    geerbte Disposition nicht SIG_IGN ist (geerbtes Ignorieren bleibt je
    Signal respektiert). Der Handler blockiert die drei Terminationssignale,
    setzt sie auf SIG_IGN und wirft SystemExit(128+signum): ein einzelnes
    Signal beendet den Helfer geordnet mit 130/143/131; das erste prozessierte
    Signal bestimmt den Exit-Code; sequenzielle Wiederholungen sind sauber.
    CPython verarbeitet ausstehende Signale aufsteigend nach Signalnummer: bei
    gleichzeitig ausstehenden verschiedenen Signalen gewinnt die niedrigste
    Nummer (z. B. SIGTERM+SIGINT -> 130 statt 143) und CPython meldet ein
    unraisable `OSError: Signal N ignored due to race condition` auf stderr
    (ggf. mit Traceback-/Kontextblock inkl. SystemExit-Frame; Ausgabe
    versionsabhaengig - Restlimit). Der gesamte Cleanup (Kandidaten-/Temp-
    Unlink, fd-Close, kill+wait) laeuft in einem aeusseren
    _block_termination_signals()-Block; wiederholte Signale waehrend des
    Abbaus sind wirkungslos, und ein erstes Signal waehrend des Cleanups wird
    erst nach vollstaendigem Abschluss zugestellt. Jeder Cleanup-Schritt ist
    einzeln best-effort (try/except OSError: pass, nie BaseException fangen),
    damit Cleanup-Fehler weder die uebrigen Schritte noch die
    Original-Exception/den Exit-Code verdecken. `crontab_install` und
    `read_crontab` nutzen einen gemeinsamen Popen-Wrapper: Terminationssignale
    sind waehrend Popen.__init__ (Init-/Slow-Exec-Fenster) blockiert, das Kind
    entsperrt SIGINT/SIGTERM/SIGQUIT per preexec_fn, und auf jedem
    BaseException-Pfad wird ein gestartetes Kind unter Signalblockade per
    kill() und wait() getrennt best-effort beendet und geerntet, bevor
    cmd_append die Kandidatendatei loescht; SubprocessError wird im selben
    Zweig in OSError konvertiert. Das Temp-Fenster ist strukturell
    geschlossen (Temp-Name vorab None, aeusseres try/finally ab Erzeugung,
    Erzeugung/Zuweisung/Rename unter Signalblockade). Cache-/Lock-/Temp-
    Funktionen schliessen bei jedem Fehler fds/Temps best-effort, wandeln aber
    nur OSError/Guard-Verstoesse in GuardError; SystemExit und andere
    BaseExceptions werden unveraendert weitergeworfen (kein Verschlucken als
    Exit 13).
  * Nicht abfangbare Signale (Restlimit): SIGHUP (nohup-Semantik), SIGKILL,
    SIGSTOP und weitere default-terminierende, nicht registrierte Signale
    (SIGABRT, SIGSEGV, SIGBUS, SIGILL, SIGFPE) sowie Signale vor
    Handler-Installation behalten Standardverhalten; das crontab-Kind kann
    weiterlaufen und installieren, die Crontab kann bereits geaendert sein,
    hoechstens eine 0600-Tempdatei kann bleiben, der Kernel gibt den Lock
    frei. Orphan-Lock-Race nach SIGKILL: ein verwaistes crontab-Kind laeuft
    ohne Lock weiter und kann einen spaeteren append-Erfolg ueberschreiben
    oder die Kandidatendatei verlieren.

Exit-Codes (append)
-------------------
  0   erfolgreich geschrieben und verifiziert
  10  Crontab nicht klassifizierbar lesbar (vor dem Schreiben)
  11  Doppel-Lesung instabil
  12  Bestand weicht vom geplanten Snapshot (stdin) ab
  13  Vorpruefung/Guard/Cache/Lock/Backup/Kandidat fehlgeschlagen, nichts
      geschrieben
  14  `crontab <Datei>` abgelehnt (rc != 0) oder nicht ausfuehrbar,
      crontab-Stderr als Detail
  15  `crontab` meldete Erfolg, Readback unvollstaendig (Zeilen fehlen)
  16  Lock belegt (anderer Schreiber)
  17  `crontab` meldete Erfolg, Readback nicht lesbar (ReadError)
  Unerwartete Python-Fehler laufen als Traceback auf stderr aus (Exit != 0);
  Signale enden geordnet mit 130/143/131 (soweit abgefangen); der Installer
  bildet Unerwartetes auf die neutrale Meldung cron_write_unknown ab.

Restlimits (bewusst, vgl. tests/KNOWN_GAPS.md)
-----------------------------------------------
  * Zwischen CAS-Vergleich und `crontab <Datei>` liegt ein Fenster von
    Millisekunden bis Sekunden (Kandidatenbau, Backup-fsync+rename+fsync(dir_fd),
    Kandidaten-fsync, Prozessstart, Validierung der ganzen Datei) fuer fremde
    Schreiber (z.B. gleichzeitiges `crontab -e`); `crontab` bietet keine
    Lock-API. Der eigene Lock schuetzt nur unsere Instanzen.
  * flock ist auf NFS eingeschraenkt; der lokale Normalfall ist unberuehrt.
  * BusyBox/Alpine validiert die Datei nicht - garantiert sind nur die Struktur
    unserer Zeilen und die Rohbyte-Erhaltung des Bestands.
  * Header: Ungepatchtes Vixie schreibt 3 Header und zeigt sie in `-l`;
    Debian schreibt 3 Header in den Spool und blendet sie in `-l` aus, ausser
    `CRONTAB_NOHEADER=N`; Apple/macOS schreibt 3 Header inkl.
    Kandidatenpfad, aber `crontab -l` ueberspringt bis zu 3 fuehrende
    `#`-Zeilen und zeigt sie nicht; upstream cronie hat NHEADER_LINES 0
    (schreibt keine); openSUSE-cronie schreibt Header per Patch und blendet
    sie in `-l` aus. Das Readback ist header-tolerant; durch den Rohbyte-
    Erhalt koennen Header nur dort weitergetragen/akkumuliert werden, wo `-l`
    sie ausgibt (ungepatchtes Vixie, Debian `CRONTAB_NOHEADER=N`, roher
    Spool).
  * crontab.bak ist eine einzige, je Schreibversuch ersetzte Kopie (nicht
    versioniert) und kann fremde Geheimnisse enthalten - bleibt 0600/0700.
  * Ein unbekannter "keine Crontab"-Wortlaut fuehrt fail-closed zu Exit 10.
  * NUL-Bytes im Bestand verwirft bash in $(); der CAS-Vergleich bricht dann
    fail-closed mit Exit 12 ab.
  * Ein leerer oder relativer XDG_CACHE_HOME/HOME wird wie "nicht gesetzt"
    behandelt (Fallback HOME/.cache, dann pwd-Datenbank); der pwd-Fallback
    nutzt pwd.getpwuid(os.geteuid()) und verlangt ein nichtleeres absolutes
    normalisiertes Ergebnis. Absolute, aber nicht normalisierte Pfade werden
    nicht umgedeutet, sondern fail-closed mit GuardError/Exit 13 abgelehnt.
  * Symlinkte Vorfahren (macOS `/var` -> `/private/var`, `/tmp` ->
    `/private/tmp`) lehnt die Kettenpruefung fail-closed ab; XDG_CACHE_HOME/
    HOME muessen den physischen Pfad nennen.
  * Root, ACLs, Mount-/NFS-Eigenheiten und ein externer `crontab <Pfad>`-
    Aufruf (loest den Pfad selbst neu auf) bleiben ausserhalb des Modells.
  * Zwischen Rueckgabe eines fds aus os.open/openat und seiner Zuweisung an
    die lokale Variable bleibt ein inhaerentes Fenster (Best-Effort).
  * Schlaegt das Cleanup selbst fehl (z. B. os.close/_unlink_at/kill/wait),
    bleibt hoechstens eine cron.*.tmp bis zum naechsten Lauf (cleanup unter
    Lock) bzw. ein Kind un-reaped; die Original-Exception bleibt erhalten.
  * Nach SIGKILL/unbehandelten Signalen kann das crontab-Kind weiterlaufen
    (Orphan-Lock-Race); die Lock-Zusage gilt nur fuer regulaere Schreiber.
"""

from __future__ import annotations

import errno
import fcntl
import os
import pwd
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager

CACHE_SUBDIR = "midea-ieco"
LOCK_NAME = "cron.lock"
BACKUP_NAME = "crontab.bak"
TEMP_PREFIX = "cron."
TEMP_SUFFIX = ".tmp"
TEMP_MAX_ATTEMPTS = 100
DETAIL_MAX_LEN = 1000

# Terminationssignale, die der Helfer geordnet abfaengt (Exit 128+signum).
_TERMINATION_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT)

_DIR_OPEN_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
_LOCK_OPEN_FLAGS = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
_TEMP_OPEN_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
)

# Stderr-Signaturen fuer "es gibt keine Crontab" (Plan Entscheidung 3). Nur
# zusammen mit rc != 0, leerem stdout und nichtleerem stderr akzeptiert; jeder
# andere Fehler ist ein Lesefehler (fail-closed).
_NO_CRONTAB_PATTERNS = (
    re.compile(rb"no crontab for \S", re.IGNORECASE),
    re.compile(rb"cat: [^\n]*No such file or directory", re.IGNORECASE),
    re.compile(rb"can't open [^\n]*No such file", re.IGNORECASE),
)


class ReadError(Exception):
    """`crontab -l` liess sich nicht klassifizierbar lesen (Exit 10/17)."""


class GuardError(Exception):
    """Vorpruefung/Guard/Cache/Lock/Backup/Kandidat fehlgeschlagen (Exit 13)."""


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
# Signalblockade und Signalhandler
# ---------------------------------------------------------------------------

@contextmanager
def _block_termination_signals():
    """Blockiert SIGINT/SIGTERM/SIGQUIT fuer die Dauer des with-Blocks per
    pthread_sigmask und stellt die vorherige Maske im finally wieder her.
    Verschachtelungsfest: jede Ebene sichert/restauriert ihre eigene Maske;
    ausstehende Signale werden erst nach dem Block zugestellt."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, _TERMINATION_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _exit_on_signal(signum, _frame) -> None:
    """Terminations-Signalhandler (Once-Zustand): blockiert die drei
    Terminationssignale, setzt sie auf SIG_IGN und wirft
    SystemExit(128+signum). Das erste prozessierte Signal bestimmt den
    Exit-Code; wiederholte Signale waehrend des Abbaus sind wirkungslos."""
    signal.pthread_sigmask(signal.SIG_BLOCK, _TERMINATION_SIGNALS)
    for sig in _TERMINATION_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def _install_signal_handlers() -> None:
    """Registriert _exit_on_signal fuer SIGINT/SIGTERM/SIGQUIT - je Signal
    nur, wenn die geerbte Disposition nicht SIG_IGN ist (geerbtes Ignorieren
    bleibt erhalten)."""
    for sig in _TERMINATION_SIGNALS:
        if signal.getsignal(sig) is signal.SIG_IGN:
            continue
        signal.signal(sig, _exit_on_signal)


def _child_unblock_termination_signals() -> None:
    """preexec_fn des crontab-Kinds: entsperrt SIGINT/SIGTERM/SIGQUIT, damit
    das Kind die Blockade um Popen.__init__ nicht erbt und bei normalem
    Betrieb sowie kill()/terminate() terminierbar bleibt."""
    signal.pthread_sigmask(signal.SIG_UNBLOCK, _TERMINATION_SIGNALS)


# ---------------------------------------------------------------------------
# Cache-Verzeichnis und Lock
# ---------------------------------------------------------------------------

def _cache_path_components(path: str) -> list[str]:
    """Validiert einen absoluten, normalisierten Pfad und liefert seine
    Komponenten. Nicht absolut, leer, `.`-/`..`-Komponenten, leere Komponenten
    (Doppelslash) oder Trailing-Slash -> GuardError (Exit 13); bewusst KEIN
    stilles normpath (wuerde symlink-haltige Pfade umdeuten und `..`-
    Seiteneffekte verschleiern)."""
    if not path:
        raise GuardError("cache path is empty; refusing to use it")
    if not os.path.isabs(path):
        raise GuardError(f"cache path {path} is not absolute")
    if path == "/":
        return []
    if path.endswith("/"):
        raise GuardError(
            f"cache path {path} is not normalized (trailing slash)"
        )
    if "//" in path:
        raise GuardError(
            f"cache path {path} is not normalized (empty component)"
        )
    components = path[1:].split("/")
    for component in components:
        if component in (".", ".."):
            raise GuardError(
                f"cache path {path} is not normalized "
                f"(contains {component!r} component)"
            )
        if component == "":
            raise GuardError(
                f"cache path {path} is not normalized (empty component)"
            )
    return components


def _group_traversable_step(current: bool, mode: int) -> bool:
    """Konservativer Traversierungsschritt fuer die Elternkette: True, solange
    jeder Vorfahre Gruppen- ODER Other-Execute traegt (mode & 0o011). Ein
    Vorfahre ohne beides (z. B. Home/Sandbox 0700) sperrt die Gruppe aus."""
    return current and bool(mode & 0o011)


def _parent_guard_allows(
    mode: int,
    uid: int,
    gid: int,
    euid: int,
    egid: int,
    group_traversable: bool,
) -> bool:
    """Reine Policy einer Elternkomponente: Eigentuemer euid oder root;
    weltbeschreibbar nur sticky; gruppenbeschreibbar nur sticky oder
    user-eigen mit gid == egid, nicht weltbeschreibbar und nicht
    gruppen-/other-traversierbar (private-group-0775 bei geschuetztem
    Vorfahren)."""
    if uid not in (euid, 0):
        return False
    if mode & 0o002:
        return bool(mode & stat.S_ISVTX)
    if mode & 0o020:
        if mode & stat.S_ISVTX:
            return True
        if not (uid == euid and gid == egid):
            return False
        return not group_traversable
    return True


def _parent_guard_message(path: str, st: os.stat_result) -> str:
    """Diagnose einer abgelehnten Elternkomponente mit chmod-go-w-Hinweis."""
    mode = stat.S_IMODE(st.st_mode)
    return (
        f"cache parent directory {path} is not safe "
        f"(mode {mode:04o}, owner uid {st.st_uid}, group gid {st.st_gid}); "
        f"fix with: chmod go-w {path}"
    )


def _close_quiet(fd: int | None) -> None:
    """Best-Effort-Close: schliesst fd und schluckt alle OSError; faengt nie
    BaseException (Original-Exception bleibt erhalten)."""
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def resolve_cache_dir() -> str:
    """Loest <Cache>/midea-ieco auf: XDG_CACHE_HOME (nur absolut), sonst
    HOME/.cache (nur absolutes HOME), sonst pwd-Heimatverzeichnis/.cache
    (getpwuid(geteuid()), KeyError/OSError -> GuardError). Das Ergebnis muss
    absolut und normalisiert sein (GuardError/Exit 13 sonst)."""
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    if xdg and os.path.isabs(xdg):
        base = xdg
    else:
        home = os.environ.get("HOME", "")
        if home and os.path.isabs(home):
            base = os.path.join(home, ".cache")
        else:
            try:
                pw_dir = pwd.getpwuid(os.geteuid()).pw_dir
            except (KeyError, OSError) as exc:
                raise GuardError(
                    f"home directory could not be determined via pwd: {exc}"
                ) from exc
            if not pw_dir or not os.path.isabs(pw_dir):
                raise GuardError(
                    f"home directory {pw_dir!r} from pwd is not absolute"
                )
            base = os.path.join(pw_dir, ".cache")
    cache_dir = os.path.join(base, CACHE_SUBDIR)
    _cache_path_components(cache_dir)
    return cache_dir


def _ensure_cache_parent(parent: str) -> int:
    """Prueft die gesamte absolute Elternkette von `/` bis `parent`
    komponentenweise per O_DIRECTORY|O_NOFOLLOW + fstat, legt fehlende
    Komponenten schrittweise per dir_fd mit 0700 an (fchmod(0700) auch unter
    restriktivem umask) und liefert den offenen fd der letzten Komponente.
    Symlink-/dangling-Komponenten -> GuardError mit "symlink" (Exit 13). Alle
    geoeffneten fds werden auf Fehler-/Unwind-Pfaden best-effort geschlossen;
    OSError -> GuardError, andere BaseExceptions (z. B. SystemExit) werden
    unveraendert weitergeworfen."""
    components = _cache_path_components(parent)
    euid = os.geteuid()
    egid = os.getegid()
    cur_fd = None
    try:
        try:
            cur_fd = os.open("/", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as exc:
            raise GuardError(f"cache parent / could not be opened: {exc}") from exc
        try:
            st = os.fstat(cur_fd)
        except OSError as exc:
            raise GuardError(f"cache parent / could not be checked: {exc}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise GuardError("cache parent / is not a directory")
        traversal = True
        if not _parent_guard_allows(
            stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, euid, egid,
            traversal,
        ):
            raise GuardError(_parent_guard_message("/", st))
        traversal = _group_traversable_step(traversal, stat.S_IMODE(st.st_mode))
        current_path = "/"
        for component in components:
            next_path = os.path.join(current_path, component)
            child_fd = None
            try:
                try:
                    child_fd = os.open(component, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(component, 0o700, dir_fd=cur_fd)
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        raise GuardError(
                            f"cache parent directory {next_path} could not be "
                            f"created: {exc}"
                        ) from exc
                    try:
                        child_fd = os.open(
                            component, _DIR_OPEN_FLAGS, dir_fd=cur_fd
                        )
                    except OSError as exc:
                        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                            raise GuardError(
                                f"cache parent {next_path} is a symlink or "
                                "not a directory"
                            ) from exc
                        raise GuardError(
                            f"cache parent directory {next_path} could not be "
                            f"opened: {exc}"
                        ) from exc
                    try:
                        os.fchmod(child_fd, 0o700)
                    except OSError as exc:
                        raise GuardError(
                            f"cache parent directory {next_path} could not be "
                            f"set to 0700: {exc}"
                        ) from exc
                except OSError as exc:
                    if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                        raise GuardError(
                            f"cache parent {next_path} is a symlink or not a "
                            "directory"
                        ) from exc
                    raise GuardError(
                        f"cache parent directory {next_path} could not be "
                        f"opened: {exc}"
                    ) from exc
                old_fd = cur_fd
                cur_fd = child_fd
                child_fd = None
                with _block_termination_signals():
                    _close_quiet(old_fd)
                try:
                    st = os.fstat(cur_fd)
                except OSError as exc:
                    raise GuardError(
                        f"cache parent directory {next_path} could not be "
                        f"checked: {exc}"
                    ) from exc
                if not stat.S_ISDIR(st.st_mode):
                    raise GuardError(
                        f"cache parent directory {next_path} is not a directory"
                    )
                if not _parent_guard_allows(
                    stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, euid, egid,
                    traversal,
                ):
                    raise GuardError(_parent_guard_message(next_path, st))
                traversal = _group_traversable_step(
                    traversal, stat.S_IMODE(st.st_mode)
                )
                current_path = next_path
            finally:
                with _block_termination_signals():
                    _close_quiet(child_fd)
        result = cur_fd
        cur_fd = None
        return result
    except OSError as exc:
        raise GuardError(
            f"cache parent {parent} could not be checked: {exc}"
        ) from exc
    finally:
        with _block_termination_signals():
            _close_quiet(cur_fd)


def open_cache_dir(cache_dir: str, euid: int | None = None) -> int:
    """Validiert cache_dir (Defense-in-Depth), prueft die Elternkette ueber
    _ensure_cache_parent, oeffnet das Blatt midea-ieco per openat
    (O_DIRECTORY|O_NOFOLLOW; ENOENT -> mkdir 0700 + openat, EEXIST -> erneut),
    schliesst den Parent-fd nach erfolgreichem Leaf-openat vor fstat/fchmod,
    prueft fstat (Verzeichnis, Eigentuemer == euid) und setzt fchmod 0700.
    Rueckgabe ist der Leaf-dir-FD (der Caller schliesst ihn). OSError/Guard-
    Verstoss -> fds best-effort schliessen + GuardError (Exit 13); andere
    BaseExceptions (insbesondere SystemExit) -> fds best-effort schliessen und
    unveraendert weiterwerfen. `euid` injiziert nur die Blatt-Owner-Pruefung."""
    components = _cache_path_components(cache_dir)
    if not components:
        raise GuardError(f"cache path {cache_dir} has no leaf component")
    if euid is None:
        euid = os.geteuid()
    parent = os.path.dirname(cache_dir)
    leaf = components[-1]
    parent_fd = None
    fd = None
    try:
        try:
            parent_fd = _ensure_cache_parent(parent)
            try:
                try:
                    fd = os.open(leaf, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(leaf, 0o700, dir_fd=parent_fd)
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        raise GuardError(
                            f"cache directory {cache_dir} could not be created: "
                            f"{exc}"
                        ) from exc
                    try:
                        fd = os.open(leaf, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
                    except OSError as exc:
                        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                            raise GuardError(
                                f"cache directory {cache_dir} is a symlink or "
                                "not a directory"
                            ) from exc
                        raise GuardError(
                            f"cache directory {cache_dir} could not be opened: "
                            f"{exc}"
                        ) from exc
                except OSError as exc:
                    if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                        raise GuardError(
                            f"cache directory {cache_dir} is a symlink or not "
                            "a directory"
                        ) from exc
                    raise GuardError(
                        f"cache directory {cache_dir} could not be opened: "
                        f"{exc}"
                    ) from exc
            finally:
                # Parent-fd nach erfolgreichem Leaf-openat (bzw. mkdir+openat)
                # vor fstat/fchmod schliessen; mkdir/openat-Fehler laufen ueber
                # denselben Pfad.
                with _block_termination_signals():
                    _close_quiet(parent_fd)
                parent_fd = None
            try:
                st = os.fstat(fd)
            except OSError as exc:
                raise GuardError(
                    f"cache directory {cache_dir} could not be checked: {exc}"
                ) from exc
            if not stat.S_ISDIR(st.st_mode):
                raise GuardError(
                    f"cache directory {cache_dir} is not a directory"
                )
            if st.st_uid != euid:
                raise GuardError(
                    f"cache directory {cache_dir} is owned by uid {st.st_uid}, "
                    f"expected {euid}"
                )
            try:
                os.fchmod(fd, 0o700)
            except OSError as exc:
                raise GuardError(
                    f"cache directory {cache_dir} could not be set to 0700: "
                    f"{exc}"
                ) from exc
            result = fd
            fd = None
            return result
        except OSError as exc:
            raise GuardError(
                f"cache directory {cache_dir} could not be checked: {exc}"
            ) from exc
    finally:
        with _block_termination_signals():
            _close_quiet(parent_fd)
            _close_quiet(fd)


def acquire_lock(dir_fd: int, cache_dir: str) -> int:
    """Oeffnet cron.lock relativ zum dir_fd (0600, kein Symlink), prueft per
    fstat S_ISREG und Eigentuemer == euid, setzt fchmod 0600 und nimmt
    flock(LOCK_EX|LOCK_NB). Belegt -> LockBusy (Exit 16); jeder andere
    Verstoss/Fehler -> GuardError (Exit 13). Der fd wird auf Fehler-/
    GuardError-/LockBusy-/Unwind-Pfaden best-effort geschlossen; andere
    BaseExceptions (insbesondere SystemExit) werden unveraendert
    weitergeworfen. Liefert den offenen Lock-fd."""
    lock_path = os.path.join(cache_dir, LOCK_NAME)
    fd = None
    try:
        try:
            fd = os.open(
                LOCK_NAME, _LOCK_OPEN_FLAGS, 0o600, dir_fd=dir_fd
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise GuardError(
                    f"lock file {lock_path} is a symlink; refusing to use it"
                ) from exc
            raise GuardError(
                f"lock file {lock_path} could not be opened: {exc}"
            ) from exc
        try:
            st = os.fstat(fd)
        except OSError as exc:
            raise GuardError(
                f"lock file {lock_path} could not be checked: {exc}"
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            raise GuardError(
                f"lock file {lock_path} is not a regular file"
            )
        euid = os.geteuid()
        if st.st_uid != euid:
            raise GuardError(
                f"lock file {lock_path} is owned by uid {st.st_uid}, "
                f"expected {euid}"
            )
        try:
            os.fchmod(fd, 0o600)
        except OSError as exc:
            raise GuardError(
                f"lock file {lock_path} could not be set to 0600: {exc}"
            ) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise LockBusy() from None
            raise GuardError(
                f"lock {lock_path} could not be acquired: {exc}"
            ) from exc
        result = fd
        fd = None
        return result
    except OSError as exc:
        raise GuardError(
            f"lock file {lock_path} could not be checked: {exc}"
        ) from exc
    finally:
        with _block_termination_signals():
            _close_quiet(fd)


def cleanup_stale_temps(dir_fd: int, cache_dir: str) -> None:
    """Entfernt unter dem exklusiven Lock liegengebliebene cron.*.tmp ueber
    den Dir-FD (ENOENT ignorieren, anderer OSError -> GuardError)."""
    try:
        with os.scandir(dir_fd) as entries:
            names = [entry.name for entry in entries]
    except OSError as exc:
        raise GuardError(
            f"cache directory {cache_dir} could not be listed: {exc}"
        ) from exc
    for name in names:
        if name.startswith(TEMP_PREFIX) and name.endswith(TEMP_SUFFIX):
            try:
                os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise GuardError(
                    f"stale temp file {os.path.join(cache_dir, name)} could "
                    f"not be removed: {exc}"
                ) from exc


# ---------------------------------------------------------------------------
# Klassifiziertes Lesen und crontab-Aufrufe
# ---------------------------------------------------------------------------

def is_no_crontab_stderr(stderr: bytes) -> bool:
    """True, wenn stderr eine bekannte 'keine Crontab'-Signatur traegt."""
    return any(pattern.search(stderr) for pattern in _NO_CRONTAB_PATTERNS)


def _run_crontab_captured(
    args: list[str],
) -> subprocess.CompletedProcess[bytes]:
    """Gemeinsamer Popen-Wrapper fuer `crontab -l` und `crontab <Datei>`:
    Terminationssignale sind waehrend Popen.__init__ (Init-/Slow-Exec-Fenster)
    blockiert; die Zuweisung von proc liegt innerhalb der Blockade, sodass ein
    ausstehendes Signal erst im aeusseren try zugestellt wird. Das Kind
    entsperrt die Maske per preexec_fn. Der einzige `except BaseException`-
    Zweig beendet und erntet ein gestartetes Kind unter Signalblockade per
    kill() und wait() getrennt best-effort (ein kill-Fehler ueberspringt wait
    nicht; Cleanup-Fehler verdecken die Original-Exception nicht), danach wird
    subprocess.SubprocessError in OSError konvertiert; OSError und andere
    Exceptions werden unveraendert weitergereicht."""
    proc = None
    try:
        with _block_termination_signals():
            proc = subprocess.Popen(
                ["crontab", *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_crontab_env(),
                preexec_fn=_child_unblock_termination_signals,
            )
        out, err = proc.communicate()
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
    except BaseException as exc:
        if proc is not None:
            with _block_termination_signals():
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait()
                except OSError:
                    pass
        if isinstance(exc, subprocess.SubprocessError):
            raise OSError(str(exc)) from exc
        raise


def read_crontab() -> bytes:
    """Liest die Crontab klassifiziert (`crontab -l`, LC_ALL=C). Ergebnis:
    Rohbytes; bei erkannter 'keine Crontab'-Signatur b''. Jeder andere
    Fehlschlag -> ReadError. Nutzt den gemeinsamen Popen-Wrapper (Signal-
    blockade um Popen.__init__, Kind-Entsperrung, kill/wait bei Abbruch)."""
    try:
        proc = _run_crontab_captured(["-l"])
    except OSError as exc:
        raise ReadError(f"crontab -l could not be executed: {exc}") from exc
    if proc.returncode == 0:
        return proc.stdout
    if proc.stdout == b"" and is_no_crontab_stderr(proc.stderr):
        return b""
    detail = _one_line_bytes(proc.stderr) or "no error output"
    raise ReadError(f"crontab -l failed (rc {proc.returncode}): {detail}")


def crontab_install(path: str) -> subprocess.CompletedProcess[bytes]:
    """Startet `crontab <Datei>` mit LC_ALL=C und faengt stdout/stderr als
    Bytes ein - nie `crontab -`. Nutzt den gemeinsamen Popen-Wrapper
    (Signalblockade um Popen.__init__ inkl. Slow-Exec, Kind-Maske entsperrt,
    kill+wait bei Abbruch); OSError (z.B. crontab fehlt oder Startfehler) wird
    an den Aufrufer weitergereicht."""
    return _run_crontab_captured([path])


# ---------------------------------------------------------------------------
# Kandidatenbau und Pruefungen (reine Funktionen, in-process testbar)
# ---------------------------------------------------------------------------

def normalize_crontab(raw: bytes) -> bytes:
    """Normalisiert Crontab-Rohbytes wie bash $(): nur abschliessende \\n
    werden gestrippt (alle, nicht nur eines). Nur fuer den CAS-Vergleich."""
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

    Die Rohbytes des Bestands bleiben bytegenau als Praefix erhalten; nur ein
    fehlender finaler Zeilenumbruch wird ergaenzt (abschliessende Leerzeilen
    bleiben erhalten, bei leerem Bestand entsteht keine fuehrende Leerzeile).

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
    candidate = existing
    if candidate and not candidate.endswith(b"\n"):
        candidate += b"\n"
    candidate += b"".join(line + b"\n" for line in lines)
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
    nicht, mehrfach erwartete Zeilen muessen mindestens so oft vorkommen.
    Leerzeilen im Bedarf werden ignoriert (semantisch leer), damit erhaltene
    Leerzeilen keinen Fehlalarm ausloesen."""
    have = Counter(split_crontab_lines(readback))
    need = Counter(
        line for line in split_crontab_lines(candidate) if line
    )
    return sum(
        max(0, count - have.get(line, 0)) for line, count in need.items()
    )


def verify_failure_detail(backup_path: str, reason: str) -> str:
    """Detail fuer Exit 15/17: Backup-Pfad und fertiger Restore-Befehl (kein
    Auto-Restore)."""
    quoted = shlex.quote(backup_path)
    return (
        f"readback verification failed ({reason}); "
        f"backup: {quoted}; restore with: crontab {quoted}"
    )


# ---------------------------------------------------------------------------
# Atomare Dateien ueber den Dir-FD
# ---------------------------------------------------------------------------

def _unlink_at(dir_fd: int, name: str) -> None:
    """Best-Effort-Cleanup: entfernt name relativ zum dir_fd; schluckt ALLE
    OSError (ENOENT bis EACCES/EIO) und faengt nie BaseException."""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


def _create_temp(dir_fd: int, data: bytes) -> str:
    """Schreibt data in eine neue cron.<16 Hex>.tmp-Datei (0600, fsync)
    relativ zum dir_fd und liefert deren Namen. Kollisionen werden mit neuem
    Zufallsnamen erneut versucht (bounded). Bei OSError wird die Tempdatei
    best-effort per Dir-FD geloescht und GuardError geworfen; andere
    BaseExceptions (insbesondere SystemExit) loeschen die Temp best-effort
    und werden unveraendert weitergeworfen; Close-/Unlink-Fehler verdecken
    die Original-Exception nicht."""
    name = None
    fd = None
    try:
        for _ in range(TEMP_MAX_ATTEMPTS):
            candidate = f"{TEMP_PREFIX}{secrets.token_hex(8)}{TEMP_SUFFIX}"
            try:
                fd = os.open(
                    candidate, _TEMP_OPEN_FLAGS, 0o600, dir_fd=dir_fd
                )
            except FileExistsError:
                continue
            except OSError as exc:
                raise GuardError(
                    f"temp file {candidate} could not be created: {exc}"
                ) from exc
            name = candidate
            break
        if name is None or fd is None:
            raise GuardError(
                "temp file could not be created: name collisions exhausted"
            )
        try:
            try:
                os.fchmod(fd, 0o600)
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError(errno.EIO, "short write to temp file")
                    view = view[written:]
                os.fsync(fd)
            finally:
                with _block_termination_signals():
                    _close_quiet(fd)
                fd = None
        except BaseException:
            with _block_termination_signals():
                try:
                    _unlink_at(dir_fd, name)
                except OSError:
                    pass
            name = None
            raise
        result = name
        name = None
        return result
    except OSError as exc:
        raise GuardError(f"temp file could not be written: {exc}") from exc
    finally:
        with _block_termination_signals():
            _close_quiet(fd)
            if name is not None:
                try:
                    _unlink_at(dir_fd, name)
                except OSError:
                    pass


def atomic_write_file(dir_fd: int, name: str, data: bytes) -> None:
    """Schreibt data atomar nach name relativ zum dir_fd: Tempdatei per
    _create_temp (0600, fsync), os.rename(tmp, name, src_dir_fd/dst_dir_fd)
    und os.fsync(dir_fd) fuer die Dauerhaftigkeit des Verzeichniseintrags.
    Temp-Erzeugung und Rename laufen unter _block_termination_signals() mit
    aeusserem try/finally ab vor der Erzeugung; der gesamte finally-Cleanup
    (Temp-Unlink per _unlink_at) laeuft in einem eigenen
    _block_termination_signals()-Block. Jeder OSError (auch fsync EINVAL/
    ENOTSUP) wird als GuardError geworfen; nach erfolgreichem Rename gibt es
    keine Temp mehr, ein fsync-Fehler laesst also kein cron.*.tmp zurueck."""
    tmp = None
    try:
        with _block_termination_signals():
            tmp = _create_temp(dir_fd, data)
            os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            tmp = None
        try:
            os.fsync(dir_fd)
        except OSError as exc:
            raise GuardError(
                f"file {name} could not be made durable: {exc}"
            ) from exc
    finally:
        with _block_termination_signals():
            if tmp is not None:
                try:
                    _unlink_at(dir_fd, tmp)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Kommandozeile
# ---------------------------------------------------------------------------

def parse_append_args(argv: list[str]) -> tuple[bytes, list[bytes]]:
    """Parst `append --marker <m> [--line <zeile>]...`; Argumente werden per
    os.fsencode zu Bytes. Unbekanntes/Fehlendes oder leerer Marker ->
    GuardError (Exit 13), vor jeder Cache-/Lock-Oeffnung."""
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
    if not marker:
        raise GuardError("marker must not be empty")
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
    (Plan §5 Schritte 1-9). Exit 17 bei nicht lesbarem Readback nach
    erfolgreichem crontab-Aufruf; SystemExit/Signale werden nicht gefangen."""
    # Schritt 1: Snapshot vollstaendig lesen, BEVOR irgendein frueher Abbruch
    # (Lock belegt, Guard, Cache-Fehler) den Produzenten mit SIGPIPE treffen
    # koennte.
    snapshot = sys.stdin.buffer.read()
    try:
        marker, lines = parse_append_args(argv)
    except GuardError as exc:
        emit_diag(str(exc))
        return 13

    cache_dir = None
    dir_fd = None
    lock_fd = None
    cand_name = None
    try:
        try:
            cache_dir = resolve_cache_dir()
            dir_fd = open_cache_dir(cache_dir)
            lock_fd = acquire_lock(dir_fd, cache_dir)
        except LockBusy:
            emit_diag("crontab lock is busy (another writer holds it)")
            return 16
        except GuardError as exc:
            emit_diag(str(exc))
            return 13

        # Schritt 3: liegengebliebene cron.*.tmp unter dem Lock entfernen.
        try:
            cleanup_stale_temps(dir_fd, cache_dir)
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
            atomic_write_file(dir_fd, BACKUP_NAME, first)
        except (OSError, GuardError) as exc:
            emit_diag(f"backup to {backup_path} failed: {exc}")
            return 13

        # Schritt 7: Kandidat als Datei an crontab uebergeben (nie `-`).
        try:
            with _block_termination_signals():
                cand_name = _create_temp(dir_fd, candidate)
        except (OSError, GuardError) as exc:
            emit_diag(f"candidate file could not be written: {exc}")
            return 13
        try:
            proc = crontab_install(os.path.join(cache_dir, cand_name))
        except OSError as exc:
            emit_diag(f"crontab could not be executed: {exc}")
            return 14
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
            return 17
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
        with _block_termination_signals():
            if cand_name is not None:
                try:
                    _unlink_at(dir_fd, cand_name)
                except OSError:
                    pass
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
            if dir_fd is not None:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass


def main(argv: list[str] | None = None) -> int:
    """Einstieg: `read` oder `append ...`; registriert die
    Terminations-Signalhandler (geerbtes SIG_IGN bleibt je Signal
    respektiert)."""
    args = list(sys.argv[1:] if argv is None else argv)
    _install_signal_handlers()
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
