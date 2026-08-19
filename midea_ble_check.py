#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Frank Seidel <frank@f-seidel.de>
# SPDX-License-Identifier: MIT
"""
midea_ble_check.py

Passive Expositionspruefung: zeigt, ob und wie stark die eigenen Midea-Geraete
ihre Bluetooth-Low-Energy-Kennung in die Umgebung funken - gemessen von genau
dem Ort, an dem dieses Werkzeug laeuft.

WOZU DAS GUT IST
----------------
heise Security hat am 18.08.2026 gezeigt, dass sich PortaSplit-Geraete ueber
eine OEM-Schnittstelle (com.midea.oem.iot.sdk.ble) per BLE steuern lassen -
unabhaengig von Pairing-Status und Geraete-PIN. Der Schluessel dafuer wird aus
genau den Daten abgeleitet, die das Geraet dauerhaft als Werbe-Paket (Advertise-
ment) aussendet. Wer in Funkreichweite ist, hat damit alles, was er braucht.

Die einzige Groesse, die ein Betroffener selbst beeinflussen kann, ist deshalb
die REICHWEITE. Genau die misst dieses Werkzeug: Man laesst es dort laufen, wo
ein Angreifer stuende - Nachbarbalkon, Treppenhaus, Gehweg - und sieht, ob von
dort ueberhaupt noch ein Signal ankommt.

WAS ES AUSDRUECKLICH NICHT TUT
------------------------------
Es liest NUR die frei ausgesendeten Werbe-Pakete mit (dasselbe, was jede
Bluetooth-Scanner-App eines Smartphones anzeigt). Es baut KEINE Verbindung auf,
fuehrt KEINEN Handshake, liest und schreibt KEINE GATT-Merkmale und sendet
KEINEN Steuerbefehl. Das ist eine bewusste Grenze und keine Bequemlichkeit: das
Projekt misst die Aussetzung, es fuehrt sie nicht vor.

WAS EIN FUND BEDEUTET - UND WAS NICHT
-------------------------------------
Ein Fund heisst: "Dieses Geraet ist von hier aus funktechnisch erreichbar."
Ein Fund heisst NICHT: "Dieses Geraet ist angreifbar." Ein Geraet sendet sein
Werbe-Paket auch dann weiter, wenn Midea die Luecke laengst per Firmware
geschlossen hat - das Aussenden IST die normale Funktion. Ob die Firmware die
Luecke noch hat, kann dieser Scan grundsaetzlich nicht feststellen; dafuer
muesste er genau den Handshake fuehren, den er bewusst nicht fuehrt.

Umgekehrt ist ein NICHT-Fund die belastbarere Aussage: was hier kein Signal
liefert, ist von hier aus auch nicht per BLE steuerbar.

WARUM DIE AUSGABE STANDARDMAESSIG MASKIERT IST
----------------------------------------------
Das Werbe-Paket enthaelt Seriennummer und MAC - also das Material, aus dem der
rootKey abgeleitet wird. In Funkreichweite ist das ohnehin fuer jeden lesbar;
eine Logdatei, ein Screenshot oder ein Forenbeitrag traegt es dagegen genau
dorthin, wo es sonst nie hinkaeme. Die Standardausgabe ist deshalb gekuerzt und
bedenkenlos teilbar. --show-raw zeigt alles vollstaendig - diese Ausgabe gehoert
NICHT in ein Forum, ein Ticket oder ein Issue.

Die Ausgabe ist zweisprachig (Englisch als Default, Deutsch bei deutscher
Locale oder MIDEA_IECO_LANG=de) - siehe midea_i18n.py.

Nutzung:
    python3 midea_ble_check.py
    python3 midea_ble_check.py --timeout 30
    python3 midea_ble_check.py --show-raw

Exit-Codes:
    0  Scan durchgefuehrt (unabhaengig davon, ob etwas gefunden wurde)
    1  Scan nicht moeglich (bleak fehlt, kein/kein nutzbarer Bluetooth-Adapter)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from midea_devices import load_devices
from midea_i18n import (install_excepthook_redaction,
                        install_line_buffered_stdout, install_log_redaction,
                        make_translator)

# Bluetooth-SIG-Herstellerkennung 1704 = "GD Midea Air-Conditioning Equipment
# Co., Ltd.". Nach genau diesem Schluessel im manufacturer_data-Verzeichnis wird
# gefiltert - er steht im Werbe-Paket und ist das einzige stabile Merkmal, an dem
# sich ein Midea-Geraet ohne Verbindungsaufbau erkennen laesst. Der lokale Name
# taugt dafuer NICHT: er fehlt bei diesen Geraeten haeufig ganz.
MIDEA_COMPANY_ID = 0x06A8

# Dieselbe Konvention wie in midea_ieco_ensure.py: die Konfiguration liegt neben
# dem Skript, nicht am aktuellen Arbeitsverzeichnis. Hier nur fuer einen
# freiwilligen Zusatzhinweis ("du hast N Anlagen konfiguriert") - das Werkzeug
# funktioniert vollstaendig ohne devices.json, denn ein Expositionsscan ist auch
# VOR der Einrichtung sinnvoll.
CONFIG_PATH = Path(__file__).parent / "devices.json"

DEFAULT_TIMEOUT = 15.0
# Obergrenze gegen einen vertippten --timeout (300 statt 30 waere ein Scan von
# fuenf Minuten, bei dem man vor dem Geraet steht und nichts passiert).
MAX_TIMEOUT = 300.0

# RSSI-Schwellen in dBm, absteigend geprueft. Die Zahlen sind Erfahrungswerte
# fuer BLE und bewusst grob: sie beschreiben FELDSTAERKE, nicht Angreifbarkeit.
# Ob ein Handshake zustande kaeme, haengt zusaetzlich an Stoerern, Antenne und
# Adapter - deshalb wird die Einordnung im Bericht ausdruecklich relativiert.
RSSI_BANDS: tuple[tuple[int, str], ...] = (
    (-60, "band_near"),
    (-75, "band_strong"),
    (-85, "band_usable"),
)
RSSI_BAND_WEAK = "band_weak"
RSSI_BAND_UNKNOWN = "band_unknown"


_MESSAGES: dict[str, tuple[str, str]] = {
    # --- CLI ---------------------------------------------------------------
    "cli_description": (
        "Passively check whether your Midea units are broadcasting their "
        "Bluetooth Low Energy identity, and how strong that signal is from "
        "where this runs. Read-only: it never connects, never sends a command.",
        "Prueft passiv, ob die eigenen Midea-Geraete ihre Bluetooth-Low-Energy-"
        "Kennung aussenden und wie stark das Signal von hier aus ist. Nur "
        "lesend: es wird keine Verbindung aufgebaut und kein Befehl gesendet."),
    "cli_help_timeout": (
        "scan duration in seconds (default: %s, maximum: %s)",
        "Scandauer in Sekunden (Standard: %s, Maximum: %s)"),
    "cli_help_show_raw": (
        "show addresses and advertisement payloads in full - do NOT paste that "
        "output into a forum, ticket or issue",
        "Adressen und Werbe-Pakete vollstaendig anzeigen - diese Ausgabe NICHT "
        "in ein Forum, Ticket oder Issue kopieren"),
    "cli_bad_timeout": (
        "ERROR: --timeout must be a number greater than 0 and at most %s.",
        "FEHLER: --timeout muss eine Zahl groesser 0 und hoechstens %s sein."),
    # --- Vorbedingungen ----------------------------------------------------
    "bleak_missing": (
        "ERROR: the 'bleak' library is not installed in the active Python "
        "interpreter. It is an optional extra - only this check needs it. "
        "Install it e.g. with: venv/bin/pip install -r requirements-ble.txt",
        "FEHLER: die Bibliothek 'bleak' ist im aktiven Python-Interpreter nicht "
        "installiert. Sie ist ein optionaler Zusatz - nur diese Pruefung "
        "braucht sie. Installation z.B. mit: "
        "venv/bin/pip install -r requirements-ble.txt"),
    "bleak_too_old": (
        "ERROR: the installed 'bleak' is too old - this check needs the "
        "return_adv scan interface added in bleak 0.19. Update it e.g. with: "
        "venv/bin/pip install -r requirements-ble.txt",
        "FEHLER: das installierte 'bleak' ist zu alt - diese Pruefung braucht "
        "die return_adv-Scanschnittstelle ab bleak 0.19. Aktualisierung z.B. "
        "mit: venv/bin/pip install -r requirements-ble.txt"),
    "scan_failed": (
        "ERROR: the Bluetooth scan failed (%s: %s). Common causes: no Bluetooth "
        "adapter, the adapter is switched off, or this user may not scan. On "
        "Linux check 'bluetoothctl show' and that the bluetooth service is "
        "running.",
        "FEHLER: der Bluetooth-Scan ist fehlgeschlagen (%s: %s). Haeufige "
        "Ursachen: kein Bluetooth-Adapter, Adapter ausgeschaltet, oder dieser "
        "Nutzer darf nicht scannen. Unter Linux 'bluetoothctl show' pruefen und "
        "ob der bluetooth-Dienst laeuft."),
    # --- Bericht -----------------------------------------------------------
    "intro": (
        "Passive BLE exposure check - reading advertisements only, no "
        "connection and no control command is sent.",
        "Passive BLE-Expositionspruefung - es werden nur Werbe-Pakete "
        "mitgelesen, keine Verbindung aufgebaut und kein Steuerbefehl "
        "gesendet."),
    "scanning": (
        "Scanning for %s seconds ...",
        "Es wird %s Sekunden lang gescannt ..."),
    "result_none_at_all": (
        "No Bluetooth device of any kind was seen. That usually means the "
        "adapter is off or unusable rather than that nothing is nearby - check "
        "the adapter before drawing conclusions.",
        "Es wurde ueberhaupt kein Bluetooth-Geraet gesehen. Das spricht eher "
        "fuer einen ausgeschalteten oder unbrauchbaren Adapter als dafuer, dass "
        "nichts in der Naehe ist - bitte erst den Adapter pruefen."),
    "result_none_midea": (
        "No Midea device in range: %s Bluetooth device(s) seen, none of them "
        "Midea. From this spot, none of your units can be reached over BLE.",
        "Kein Midea-Geraet in Reichweite: %s Bluetooth-Geraet(e) gesehen, "
        "keines davon von Midea. Von diesem Standort aus ist keine Deiner "
        "Anlagen per BLE erreichbar."),
    "result_found": (
        "%s Midea device(s) in range (out of %s Bluetooth device(s) seen):",
        "%s Midea-Geraet(e) in Reichweite (von %s gesehenen Bluetooth-"
        "Geraeten):"),
    "finding_line": (
        "  %s  %s  %s  name=%s  payload=%s",
        "  %s  %s  %s  name=%s  Paket=%s"),
    # Die Einheit gehoert ins Feld, nicht in die Zeilenvorlage: sonst entstuende
    # fuer einen Fund ohne Feldstaerke die Unsinns-Angabe "n/a dBm". Beide
    # Fassungen sind auf dieselbe Breite wie " -52 dBm" rechtsbuendig gesetzt,
    # damit die Spalte auch gemischt ausgerichtet bleibt.
    "rssi_unknown": ("     n/a", "    k.A."),
    "name_empty": ("(none)", "(keiner)"),
    # --- Einordnung --------------------------------------------------------
    "band_near": (
        "very strong (same room / direct line of sight)",
        "sehr stark (gleicher Raum / direkte Sicht)"),
    "band_strong": (
        "strong (through a wall or a few metres away)",
        "stark (durch eine Wand oder wenige Meter entfernt)"),
    "band_usable": (
        "usable (this is the range an attacker would work in)",
        "brauchbar (in dieser Reichweite wuerde ein Angreifer arbeiten)"),
    "band_weak": (
        "marginal (at the edge, a connection may not hold)",
        "grenzwertig (am Rand, eine Verbindung haelt womoeglich nicht)"),
    "band_unknown": (
        "unknown signal strength",
        "unbekannte Signalstaerke"),
    # --- Erlaeuterung ------------------------------------------------------
    "note_band": (
        "The rating is field strength only - a rough guide, not a verdict. "
        "Whether a connection would actually hold also depends on interference, "
        "antenna and adapter.",
        "Die Einordnung beschreibt allein die Feldstaerke - ein grober "
        "Anhaltspunkt, kein Urteil. Ob eine Verbindung tatsaechlich haelt, "
        "haengt zusaetzlich an Stoerern, Antenne und Adapter."),
    "note_meaning": (
        "A hit means \"reachable from here over the air\", NOT \"vulnerable\". "
        "A unit keeps broadcasting even after a firmware fix - broadcasting is "
        "its normal function. This check deliberately performs no handshake, so "
        "it cannot tell a patched unit from an unpatched one.",
        "Ein Fund bedeutet \"von hier aus per Funk erreichbar\", NICHT "
        "\"angreifbar\". Eine Anlage sendet ihr Werbe-Paket auch nach einem "
        "Firmware-Fix weiter - das Aussenden ist ihre normale Funktion. Diese "
        "Pruefung fuehrt bewusst keinen Handshake und kann eine gepatchte "
        "Anlage deshalb nicht von einer ungepatchten unterscheiden."),
    "note_next": (
        "Next step: run this again from where an attacker would stand - the "
        "neighbouring balcony, the stairwell, the pavement. What still shows a "
        "signal there is reachable from there.",
        "Naechster Schritt: denselben Scan dort wiederholen, wo ein Angreifer "
        "stuende - Nachbarbalkon, Treppenhaus, Gehweg. Was dort noch ein Signal "
        "zeigt, ist von dort aus erreichbar."),
    "note_masked": (
        "Addresses and payloads are shortened: they carry the serial number and "
        "MAC the BLE key is derived from. This output is safe to share; "
        "--show-raw output is not.",
        "Adressen und Pakete sind gekuerzt: sie tragen Seriennummer und MAC, "
        "aus denen der BLE-Schluessel abgeleitet wird. Diese Ausgabe kann "
        "bedenkenlos geteilt werden, die von --show-raw nicht."),
    "note_raw": (
        "WARNING: --show-raw is active. The lines above contain the serial "
        "number and MAC that the BLE key is derived from - do not paste them "
        "into a forum, ticket or issue.",
        "WARNUNG: --show-raw ist aktiv. Die Zeilen oben enthalten Seriennummer "
        "und MAC, aus denen der BLE-Schluessel abgeleitet wird - nicht in ein "
        "Forum, Ticket oder Issue kopieren."),
    "note_configured_match": (
        "That matches the %s unit(s) configured in devices.json.",
        "Das entspricht den %s in devices.json konfigurierten Anlage(n)."),
    "note_configured_differs": (
        "devices.json lists %s unit(s) - a different count is normal: units out "
        "of range are missing, and Midea appliances of other people or of other "
        "kinds may be added.",
        "devices.json fuehrt %s Anlage(n) - eine abweichende Zahl ist normal: "
        "Anlagen ausserhalb der Reichweite fehlen, und fremde oder andersartige "
        "Midea-Geraete koennen hinzukommen."),
}

t = make_translator(_MESSAGES)


class Finding(NamedTuple):
    """Ein mitgelesenes Midea-Werbe-Paket.

    ``rssi`` ist bewusst optional: ein Backend, das keine Feldstaerke liefert,
    soll den Fund nicht verlieren, sondern ihn ohne Einordnung zeigen."""

    address: str
    rssi: int | None
    name: str
    payload: bytes


def classify_rssi(rssi: int | None) -> str:
    """Ordnet eine Feldstaerke einem Katalogschluessel zu (siehe RSSI_BANDS)."""
    if rssi is None:
        return RSSI_BAND_UNKNOWN
    for threshold, key in RSSI_BANDS:
        if rssi >= threshold:
            return key
    return RSSI_BAND_WEAK


def mask_address(address: str) -> str:
    """Kuerzt eine Geraeteadresse auf das, was zum UNTERSCHEIDEN reicht.

    Bei einer MAC (sechs Doppelpunkt-getrennte Oktette) bleiben erstes und
    letztes Oktett stehen - das letzte unterscheidet zwei Anlagen desselben
    Herstellers zuverlaessig. macOS liefert statt einer MAC eine geraete-lokale
    UUID; dort bleiben Anfang und Ende stehen. Alles andere wird unveraendert
    durchgereicht: ein unbekanntes Format zu 'maskieren' wuerde nur so aussehen,
    als sei etwas geschuetzt."""
    parts = address.split(":")
    if len(parts) == 6 and all(parts):
        return ":".join([parts[0], "**", "**", "**", "**", parts[5]])
    if len(address) > 12:
        return f"{address[:4]}...{address[-4:]}"
    return address


def mask_payload(payload: bytes) -> str:
    """Kuerzt das Werbe-Paket auf Anfang und Ende und benennt die Luecke.

    Die Laengenangabe bleibt sichtbar, weil sie beim Vergleich zweier Geraete
    hilft und selbst nichts verraet - anders als die Bytes dazwischen, die
    Seriennummer und MAC tragen."""
    text = payload.hex()
    if len(text) <= 8:
        return text
    return f"{text[:4]}[masked:{len(text) - 8}]{text[-4:]}"


def _advertised_name(device: object, adv: object) -> str:
    """Nimmt den Namen aus dem Werbe-Paket, sonst den des Geraets, sonst ''.

    Reihenfolge mit Absicht: local_name stammt aus dem gerade empfangenen Paket,
    device.name kann ein aelterer, zwischengespeicherter Wert des Backends
    sein."""
    for candidate in (getattr(adv, "local_name", None),
                      getattr(device, "name", None)):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def findings_from_discovery(
    discovered: Mapping[str, object] | None,
) -> tuple[list[Finding], int]:
    """Filtert Midea-Werbe-Pakete aus dem Scanergebnis heraus.

    Erwartet die Abbildung, die bleak mit ``discover(return_adv=True)`` liefert:
    Adresse -> (BLEDevice, AdvertisementData). Rein und ohne Bluetooth, damit
    der ganze Auswerteweg ohne Hardware pruefbar ist.

    Rueckgabe: (Funde absteigend nach Feldstaerke, Zahl ALLER gesehenen
    Bluetooth-Geraete). Die zweite Zahl ist kein Beiwerk - sie unterscheidet
    "nichts von Midea in Reichweite" von "der Adapter sieht ueberhaupt nichts",
    und das sind zwei voellig verschiedene Befunde.

    Ein Eintrag, der nicht die erwartete Form hat, zaehlt als gesehenes Geraet
    und wird uebersprungen: ein fremdartiger Eintrag eines Backends darf den
    ganzen Bericht nicht zum Absturz bringen."""
    findings: list[Finding] = []
    total = 0
    for address, entry in (discovered or {}).items():
        total += 1
        if not isinstance(entry, tuple) or len(entry) != 2:
            continue
        device, adv = entry
        manufacturer = getattr(adv, "manufacturer_data", None)
        if not isinstance(manufacturer, Mapping):
            continue
        payload = manufacturer.get(MIDEA_COMPANY_ID)
        if payload is None:
            continue
        rssi = getattr(adv, "rssi", None)
        findings.append(Finding(
            address=str(address),
            rssi=rssi if isinstance(rssi, int) else None,
            name=_advertised_name(device, adv),
            payload=bytes(payload),
        ))
    # Staerkstes Signal zuerst - das ist der Fund, der am ehesten zur eigenen
    # Anlage gehoert. Funde ohne Feldstaerke ans Ende, statt sie mit einer
    # erfundenen Zahl einzureihen.
    findings.sort(key=lambda f: (f.rssi is None, -(f.rssi or 0)))
    return findings, total


def render_report(findings: Iterable[Finding], total_seen: int,
                  configured: int | None, show_raw: bool) -> list[str]:
    """Baut den vollstaendigen Bericht als Zeilenliste.

    Rein und druckfrei, damit die Tests die AUSSAGE pruefen koennen und nicht
    eine abgefangene Standardausgabe."""
    findings = list(findings)
    lines: list[str] = []

    if not findings:
        # Reihenfolge mit Absicht: die Adapter-Diagnose zuerst. Wer 0 von 0
        # Geraeten sieht, hat kein Ergebnis, sondern ein Werkzeugproblem - ihm
        # "keine Anlage in Reichweite" zu melden waere schlicht falsch.
        lines.append(t("result_none_at_all") if total_seen == 0
                     else t("result_none_midea", total_seen))
        return lines

    lines.append(t("result_found", len(findings), total_seen))
    for finding in findings:
        lines.append(t(
            "finding_line",
            finding.address if show_raw else mask_address(finding.address),
            f"{finding.rssi:>4} dBm" if finding.rssi is not None
            else t("rssi_unknown"),
            t(classify_rssi(finding.rssi)),
            finding.name or t("name_empty"),
            finding.payload.hex() if show_raw else mask_payload(finding.payload),
        ))

    lines.append("")
    lines.append(t("note_band"))
    lines.append(t("note_meaning"))
    if configured is not None:
        lines.append(t("note_configured_match", configured)
                     if configured == len(findings)
                     else t("note_configured_differs", configured))
    lines.append(t("note_raw") if show_raw else t("note_masked"))
    lines.append(t("note_next"))
    return lines


def configured_device_count() -> int | None:
    """Zahl der in devices.json konfigurierten Anlagen, oder None ohne Datei.

    Bewusst freiwillig: der Scan ist auch VOR der Einrichtung sinnvoll, und eine
    fehlende Konfiguration ist deshalb kein Fehler, sondern nur ein Hinweis
    weniger. load_devices() faellt bei jedem Lese-/Parse-Fehler auf [] zurueck -
    davon ist hier nur der Fall "Datei existiert nicht" von "leer" zu trennen,
    damit aus einer kaputten Datei nicht die Aussage 'du hast 0 Anlagen' wird."""
    if not CONFIG_PATH.exists():
        return None
    return len(load_devices(str(CONFIG_PATH))) or None


async def scan_once(timeout: float) -> Mapping[str, object]:
    """Fuehrt EINEN passiven Scan aus und gibt bleaks Rohergebnis zurueck.

    Der einzige Ort im Werkzeug, der Bluetooth anfasst - und er ruft
    ausschliesslich discover(): kein BleakClient, keine Verbindung, kein GATT.
    Der Import liegt hier statt am Modulkopf, damit --help und der gesamte
    Auswerteweg (und damit die Tests) ohne installiertes bleak funktionieren."""
    from bleak import BleakScanner
    return await BleakScanner.discover(timeout=timeout, return_adv=True)


def main() -> None:
    install_line_buffered_stdout()
    install_log_redaction(logging.WARNING)
    install_excepthook_redaction()

    parser = argparse.ArgumentParser(
        prog="midea-ieco-ble-check",
        description=t("cli_description"),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=t("cli_help_timeout", DEFAULT_TIMEOUT, MAX_TIMEOUT),
    )
    parser.add_argument(
        "--show-raw",
        action="store_true",
        help=t("cli_help_show_raw"),
    )
    args = parser.parse_args()

    # Eine unbrauchbare Scandauer VOR jedem Bluetooth-Kontakt abfangen: ein
    # negativer Wert laesst bleak je nach Backend still sofort zurueckkehren -
    # das saehe aus wie "nichts gefunden" und waere die gefaehrlichste
    # Falschaussage, die dieses Werkzeug machen kann.
    if not args.timeout > 0 or args.timeout > MAX_TIMEOUT:
        print(t("cli_bad_timeout", MAX_TIMEOUT), file=sys.stderr)
        sys.exit(1)

    print(t("intro"))

    # Fruehe, klare Meldung statt eines rohen Tracebacks - wie bei den
    # Schwesterwerkzeugen und aus demselben Grund. Bewusst ERST nach
    # parse_args, damit --help ohne installiertes bleak funktioniert.
    try:
        import bleak  # noqa: F401  (reine Verfuegbarkeitspruefung)
    except ImportError:
        print(t("bleak_missing"), file=sys.stderr)
        sys.exit(1)

    print(t("scanning", args.timeout))
    try:
        discovered = asyncio.run(scan_once(args.timeout))
    except TypeError:
        # discover(return_adv=...) gibt es erst ab bleak 0.19; ein aelteres
        # bleak lehnt genau dieses Schluesselwort mit TypeError ab. Eigene
        # Meldung, weil "unexpected keyword argument" niemandem sagt, was zu tun
        # ist.
        print(t("bleak_too_old"), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 - Backendfehler sind hier Diagnose
        # Absichtlich breit: bleak wirft je nach Backend BleakError, OSError
        # oder eine DBus-Ausnahme. Sie alle bedeuten fuer den Nutzer dasselbe -
        # "der Scan lief nicht" - und alle sollen die Ursache benennen statt
        # einen Traceback zu zeigen. Der Typ steht in der Meldung.
        print(t("scan_failed", type(exc).__name__, exc), file=sys.stderr)
        sys.exit(1)

    findings, total_seen = findings_from_discovery(discovered)
    for line in render_report(findings, total_seen,
                              configured_device_count(), args.show_raw):
        print(line)


if __name__ == "__main__":
    main()
