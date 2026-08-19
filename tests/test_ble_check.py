#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Frank Seidel <frank@f-seidel.de>
# SPDX-License-Identifier: MIT
"""Unit-Tests fuer midea_ble_check.py (stdlib unittest, keine Hardware).

Ausfuehren: python3 -m unittest tests.test_ble_check  (aus dem Repo-Root)

Vier Schichten:

1. Auswertung (FindingsTests, ClassifyTests, MaskTests): die reinen Funktionen
   an formtreuen Attrappen des bleak-Scanergebnisses.
2. Bericht (ReportTests): die AUSSAGE des Berichts - insbesondere die
   Unterscheidung "nichts von Midea gesehen" gegen "gar nichts gesehen", die
   ohne Adapter-Diagnose eine Falschaussage waere.
3. Zusage "nur lesend" (ReadOnlyContractTests): das Modul greift nachweislich
   auf KEINE verbindende bleak-API zu. Diese Zusage steht im Kopf der Datei und
   in der README - eine Zusage ohne Test ist eine Absichtserklaerung.
4. Abhaengigkeitsvertrag (BleakContractTests): die Scanschnittstelle, auf die
   sich das Werkzeug stuetzt, hat in der ECHTEN Bibliothek die erwartete Form.
   Uebersprungen, solange bleak nicht installiert ist - es ist ein optionaler
   Zusatz (requirements-ble.txt), und die uebrige Suite muss ohne ihn gruen sein.
"""
import ast
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import midea_ble_check  # noqa: E402

_LANG_PATCHER = None

BLEAK_INSTALLED = importlib.util.find_spec("bleak") is not None


def setUpModule():
    global _LANG_PATCHER
    _LANG_PATCHER = mock.patch.dict(os.environ, {"MIDEA_IECO_LANG": "en"})
    _LANG_PATCHER.start()


def tearDownModule():
    if _LANG_PATCHER is not None:
        _LANG_PATCHER.stop()


# Ein realistisches Werbe-Paket: 15 Byte, wie es die oeffentliche
# Protokollbeschreibung fuer diese Geraete angibt (Kennbyte, Seriennummer,
# MAC). Der Inhalt ist frei erfunden - traegend ist allein die LAENGE, weil an
# ihr die Maskierung gemessen wird.
SAMPLE_PAYLOAD = bytes.fromhex("01313233343536373839414243444546")[:15]


class _FakeAdv:
    """Formtreue Attrappe von bleaks AdvertisementData.

    Bewusst AERMER als das Original (das ein NamedTuple mit sieben Feldern ist):
    nachgebildet sind genau die drei Felder, die das Werkzeug liest. Eine
    Attrappe darf aermer sein als die Wirklichkeit, nie reicher - sonst haelt
    sie einen Pfad gruen, den es in Wahrheit nicht gibt."""

    def __init__(self, manufacturer_data=None, rssi=None, local_name=None):
        self.manufacturer_data = manufacturer_data or {}
        self.rssi = rssi
        self.local_name = local_name


class _FakeDevice:
    """Formtreue Attrappe von bleaks BLEDevice (address/name/details)."""

    def __init__(self, address, name=None):
        self.address = address
        self.name = name


def _entry(address, *, midea=True, rssi=-70, local_name=None, device_name=None,
           payload=SAMPLE_PAYLOAD):
    """Baut einen Eintrag in der Form, die discover(return_adv=True) liefert:
    Adresse -> (BLEDevice, AdvertisementData)."""
    company = midea_ble_check.MIDEA_COMPANY_ID if midea else 0x004C  # 0x004C: Apple
    adv = _FakeAdv({company: payload}, rssi=rssi, local_name=local_name)
    return address, (_FakeDevice(address, device_name), adv)


# --------------------------------------------------------------------------
# 1. Auswertung
# --------------------------------------------------------------------------

class ClassifyTests(unittest.TestCase):
    """Die Bandgrenzen sind INKLUSIV nach oben - genau auf der Schwelle gilt
    noch das staerkere Band. Ohne Test waere das eine stille Konvention."""

    def test_bands_at_their_exact_thresholds(self):
        self.assertEqual(midea_ble_check.classify_rssi(-59), "band_near")
        self.assertEqual(midea_ble_check.classify_rssi(-60), "band_near")
        self.assertEqual(midea_ble_check.classify_rssi(-61), "band_strong")
        self.assertEqual(midea_ble_check.classify_rssi(-75), "band_strong")
        self.assertEqual(midea_ble_check.classify_rssi(-76), "band_usable")
        self.assertEqual(midea_ble_check.classify_rssi(-85), "band_usable")
        self.assertEqual(midea_ble_check.classify_rssi(-86), "band_weak")

    def test_missing_rssi_is_its_own_band(self):
        self.assertEqual(midea_ble_check.classify_rssi(None), "band_unknown")

    def test_every_band_key_exists_in_the_catalogue(self):
        # Ein Tippfehler in einem Bandschluessel wuerde erst am echten Geraet
        # als KeyError auffallen - also genau dann, wenn niemand mehr zusieht.
        keys = {key for _, key in midea_ble_check.RSSI_BANDS}
        keys |= {midea_ble_check.RSSI_BAND_WEAK,
                 midea_ble_check.RSSI_BAND_UNKNOWN}
        for key in keys:
            self.assertIn(key, midea_ble_check._MESSAGES, key)


class MaskTests(unittest.TestCase):
    def test_mac_keeps_first_and_last_octet_only(self):
        self.assertEqual(midea_ble_check.mask_address("AA:BB:CC:DD:EE:FF"),
                         "AA:**:**:**:**:FF")

    def test_two_units_stay_distinguishable_after_masking(self):
        # Der ganze Zweck der Maskierung waere verfehlt, wenn sie zwei Anlagen
        # ununterscheidbar machte - dann koennte man den Bericht nicht lesen.
        first = midea_ble_check.mask_address("AA:BB:CC:DD:EE:01")
        second = midea_ble_check.mask_address("AA:BB:CC:DD:EE:02")
        self.assertNotEqual(first, second)

    def test_macos_uuid_keeps_head_and_tail(self):
        uuid = "C111157E-FC67-4E5E-8C4F-690C955E1234"
        masked = midea_ble_check.mask_address(uuid)
        self.assertTrue(masked.startswith("C111"))
        self.assertTrue(masked.endswith("1234"))
        self.assertNotIn("FC67", masked)

    def test_unknown_short_format_is_passed_through_unchanged(self):
        # Ein unbekanntes kurzes Format zu "maskieren" wuerde nur so aussehen,
        # als sei etwas geschuetzt.
        self.assertEqual(midea_ble_check.mask_address("abc"), "abc")

    def test_payload_hides_the_middle_and_names_the_gap(self):
        masked = midea_ble_check.mask_payload(SAMPLE_PAYLOAD)
        full = SAMPLE_PAYLOAD.hex()
        self.assertTrue(masked.startswith(full[:4]))
        self.assertTrue(masked.endswith(full[-4:]))
        self.assertIn(f"[masked:{len(full) - 8}]", masked)

    def test_payload_middle_bytes_never_appear(self):
        # Die eigentliche Zusage: was zwischen Anfang und Ende steht - also
        # Seriennummer und MAC - taucht in der Standardausgabe NICHT auf.
        masked = midea_ble_check.mask_payload(SAMPLE_PAYLOAD)
        middle = SAMPLE_PAYLOAD.hex()[4:-4]
        self.assertNotIn(middle, masked)

    def test_short_payload_is_left_alone(self):
        self.assertEqual(midea_ble_check.mask_payload(b"\x01\x02"), "0102")


class FindingsTests(unittest.TestCase):
    def test_only_midea_manufacturer_data_counts_as_a_finding(self):
        discovered = dict([_entry("AA:BB:CC:DD:EE:01"),
                           _entry("AA:BB:CC:DD:EE:02", midea=False)])
        findings, total = midea_ble_check.findings_from_discovery(discovered)
        self.assertEqual([f.address for f in findings], ["AA:BB:CC:DD:EE:01"])
        self.assertEqual(total, 2)

    def test_total_counts_every_seen_device_not_just_midea(self):
        # Diese Zahl trennt "kein Midea in Reichweite" von "der Adapter sieht
        # nichts". Zaehlte sie nur Funde, waeren beide Faelle identisch 0.
        discovered = dict([_entry(f"AA:BB:CC:DD:EE:{i:02X}", midea=False)
                           for i in range(5)])
        findings, total = midea_ble_check.findings_from_discovery(discovered)
        self.assertEqual(findings, [])
        self.assertEqual(total, 5)

    def test_findings_are_sorted_by_descending_signal_strength(self):
        discovered = dict([_entry("AA:BB:CC:DD:EE:01", rssi=-88),
                           _entry("AA:BB:CC:DD:EE:02", rssi=-42),
                           _entry("AA:BB:CC:DD:EE:03", rssi=-70)])
        findings, _ = midea_ble_check.findings_from_discovery(discovered)
        self.assertEqual([f.rssi for f in findings], [-42, -70, -88])

    def test_findings_without_rssi_sort_last_but_are_kept(self):
        discovered = dict([_entry("AA:BB:CC:DD:EE:01", rssi=None),
                           _entry("AA:BB:CC:DD:EE:02", rssi=-90)])
        findings, _ = midea_ble_check.findings_from_discovery(discovered)
        self.assertEqual([f.rssi for f in findings], [-90, None])

    def test_advertised_name_wins_over_the_cached_device_name(self):
        _, entry = _entry("AA:BB:CC:DD:EE:01", local_name="Wohnzimmer",
                          device_name="stale")
        findings, _ = midea_ble_check.findings_from_discovery(
            {"AA:BB:CC:DD:EE:01": entry})
        self.assertEqual(findings[0].name, "Wohnzimmer")

    def test_device_name_is_used_when_the_advertisement_carries_none(self):
        _, entry = _entry("AA:BB:CC:DD:EE:01", local_name=None,
                          device_name="Schlafzimmer")
        findings, _ = midea_ble_check.findings_from_discovery(
            {"AA:BB:CC:DD:EE:01": entry})
        self.assertEqual(findings[0].name, "Schlafzimmer")

    def test_blank_names_are_treated_as_absent(self):
        _, entry = _entry("AA:BB:CC:DD:EE:01", local_name="   ",
                          device_name=None)
        findings, _ = midea_ble_check.findings_from_discovery(
            {"AA:BB:CC:DD:EE:01": entry})
        self.assertEqual(findings[0].name, "")

    def test_malformed_entry_is_counted_but_skipped(self):
        # Ein fremdartiger Eintrag eines Backends darf den Bericht nicht
        # abstuerzen lassen - er zaehlt als gesehenes Geraet und faellt raus.
        discovered = {"AA:BB:CC:DD:EE:01": "not-a-tuple",
                      "AA:BB:CC:DD:EE:02": (object(),),
                      "AA:BB:CC:DD:EE:03": _entry("AA:BB:CC:DD:EE:03")[1]}
        findings, total = midea_ble_check.findings_from_discovery(discovered)
        self.assertEqual(len(findings), 1)
        self.assertEqual(total, 3)

    def test_entry_without_manufacturer_mapping_is_skipped(self):
        adv = _FakeAdv(manufacturer_data=None)
        adv.manufacturer_data = None  # Backend ohne Herstellerdaten
        discovered = {"AA:BB:CC:DD:EE:01": (_FakeDevice("AA:BB:CC:DD:EE:01"),
                                            adv)}
        findings, total = midea_ble_check.findings_from_discovery(discovered)
        self.assertEqual(findings, [])
        self.assertEqual(total, 1)

    def test_empty_and_none_results_are_both_empty_reports(self):
        for value in (None, {}):
            findings, total = midea_ble_check.findings_from_discovery(value)
            self.assertEqual(findings, [])
            self.assertEqual(total, 0)


# --------------------------------------------------------------------------
# 2. Bericht
# --------------------------------------------------------------------------

class ReportTests(unittest.TestCase):
    def _render(self, findings, total, configured=None, show_raw=False):
        return "\n".join(midea_ble_check.render_report(
            findings, total, configured, show_raw))

    def test_nothing_seen_at_all_blames_the_adapter_not_the_units(self):
        # Der wichtigste Fall: 0 von 0 ist KEIN Ergebnis, sondern ein
        # Werkzeugproblem. "Keine Anlage in Reichweite" waere hier falsch.
        text = self._render([], 0)
        self.assertIn("adapter", text.lower())
        self.assertNotIn("none of your units", text)

    def test_midea_absent_but_adapter_working_says_out_of_range(self):
        text = self._render([], 12)
        self.assertIn("12", text)
        self.assertIn("none of your units", text)

    def test_finding_is_masked_by_default(self):
        finding = midea_ble_check.Finding("AA:BB:CC:DD:EE:FF", -55, "",
                                          SAMPLE_PAYLOAD)
        text = self._render([finding], 3)
        self.assertIn("AA:**:**:**:**:FF", text)
        self.assertNotIn("AA:BB:CC:DD:EE:FF", text)
        self.assertNotIn(SAMPLE_PAYLOAD.hex(), text)

    def test_show_raw_prints_everything_and_warns_about_it(self):
        finding = midea_ble_check.Finding("AA:BB:CC:DD:EE:FF", -55, "",
                                          SAMPLE_PAYLOAD)
        text = self._render([finding], 3, show_raw=True)
        self.assertIn("AA:BB:CC:DD:EE:FF", text)
        self.assertIn(SAMPLE_PAYLOAD.hex(), text)
        self.assertIn("WARNING", text)

    def test_report_states_that_a_hit_is_not_a_vulnerability(self):
        # Diese Einordnung ist der Grund, warum das Werkzeug ueberhaupt
        # verantwortbar ist: es misst Reichweite, nicht Angreifbarkeit.
        finding = midea_ble_check.Finding("AA:BB:CC:DD:EE:FF", -55, "",
                                          SAMPLE_PAYLOAD)
        text = self._render([finding], 3)
        self.assertIn("NOT \"vulnerable\"", text)

    def test_unknown_rssi_renders_without_a_made_up_number(self):
        finding = midea_ble_check.Finding("AA:BB:CC:DD:EE:FF", None, "",
                                          SAMPLE_PAYLOAD)
        text = self._render([finding], 1)
        self.assertIn("n/a", text)
        self.assertIn("unknown signal strength", text)
        # Die Einheit darf nicht stehenbleiben: "n/a dBm" waere eine Messangabe,
        # wo es keine Messung gab.
        self.assertNotIn("n/a dBm", text)

    def test_a_known_rssi_still_carries_its_unit(self):
        finding = midea_ble_check.Finding("AA:BB:CC:DD:EE:FF", -52, "",
                                          SAMPLE_PAYLOAD)
        self.assertIn("-52 dBm", self._render([finding], 1))

    def test_matching_device_count_is_confirmed(self):
        findings = [midea_ble_check.Finding(f"AA:BB:CC:DD:EE:{i:02X}", -60, "",
                                            SAMPLE_PAYLOAD) for i in range(2)]
        self.assertIn("matches the 2", self._render(findings, 4, configured=2))

    def test_differing_device_count_is_explained_not_flagged_as_an_error(self):
        findings = [midea_ble_check.Finding("AA:BB:CC:DD:EE:01", -60, "",
                                            SAMPLE_PAYLOAD)]
        text = self._render(findings, 4, configured=3)
        self.assertIn("devices.json lists 3", text)
        self.assertNotIn("ERROR", text)

    def test_without_devices_json_no_count_hint_appears(self):
        findings = [midea_ble_check.Finding("AA:BB:CC:DD:EE:01", -60, "",
                                            SAMPLE_PAYLOAD)]
        text = self._render(findings, 4, configured=None)
        self.assertNotIn("devices.json", text)


class ConfiguredCountTests(unittest.TestCase):
    def test_missing_config_yields_none_not_zero(self):
        # "Keine Datei" und "null Anlagen" sind verschiedene Aussagen: aus einer
        # fehlenden Konfiguration darf nicht "du hast 0 Anlagen" werden.
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(midea_ble_check, "CONFIG_PATH",
                                   Path(tmp) / "devices.json"):
                self.assertIsNone(midea_ble_check.configured_device_count())

    def test_configured_devices_are_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.json"
            path.write_text(json.dumps({"devices": [
                {"name": "Wohnzimmer", "ip": "192.168.0.186", "id": 1},
                {"name": "Schlafzimmer", "ip": "192.168.0.185", "id": 2},
            ]}), encoding="utf-8")
            with mock.patch.object(midea_ble_check, "CONFIG_PATH", path):
                self.assertEqual(midea_ble_check.configured_device_count(), 2)

    def test_broken_config_yields_none_rather_than_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.json"
            path.write_text("{ this is not json", encoding="utf-8")
            with mock.patch.object(midea_ble_check, "CONFIG_PATH", path):
                self.assertIsNone(midea_ble_check.configured_device_count())


# --------------------------------------------------------------------------
# 3. Zusage "nur lesend"
# --------------------------------------------------------------------------

class ReadOnlyContractTests(unittest.TestCase):
    """Das Werkzeug verspricht in seinem Kopf und in der README, NUR Werbe-
    Pakete mitzulesen. Diese Zusage wird hier am Quelltext festgenagelt: sie ist
    der Grund, warum ein Expositionspruefer kein Angriffswerkzeug ist, und genau
    so etwas erodiert sonst beim naechsten 'schnell noch eben' im Code.

    Geprueft wird ueber den SYNTAXBAUM, nicht ueber Textsuche. Das ist kein
    Selbstzweck: die erste Fassung dieses Tests suchte nach Zeichenketten und
    schlug an einem Kommentar an, der das Verbotene gerade AUSSCHLOSS ('kein
    BleakClient'). Ein Waechter, der Prosa nicht von Code unterscheidet, zwingt
    dazu, die Begruendung aus dem Quelltext zu entfernen - er macht die Datei
    also schlechter, nicht sicherer."""

    TREE = ast.parse((REPO_DIR / "midea_ble_check.py").read_text(encoding="utf-8"))

    # Alles, womit man von einem Scanner zu einem Steuerwerkzeug wuerde.
    FORBIDDEN = frozenset({
        "BleakClient", "BleakGATTCharacteristic", "connect", "disconnect",
        "write_gatt_char", "write_gatt_descriptor", "read_gatt_char",
        "read_gatt_descriptor", "start_notify", "stop_notify", "pair",
    })

    @classmethod
    def _identifiers(cls) -> set[str]:
        """Alle im CODE verwendeten Namen - Variablen, Attribute, Importe.
        Kommentare und Zeichenketten sind hier bewusst nicht dabei."""
        names: set[str] = set()
        for node in ast.walk(cls.TREE):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.alias):
                names.add(node.name.split(".")[0])
                if node.asname:
                    names.add(node.asname)
        return names

    @classmethod
    def _bleak_imports(cls) -> set[str]:
        """Was das Modul aus bleak holt, in der Form 'modul:name'."""
        found: set[str] = set()
        for node in ast.walk(cls.TREE):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(
                    ".")[0] == "bleak":
                found.update(f"{node.module}:{a.name}" for a in node.names)
            elif isinstance(node, ast.Import):
                found.update(f"import:{a.name}" for a in node.names
                             if a.name.split(".")[0] == "bleak")
        return found

    def test_no_connecting_bleak_api_is_referenced(self):
        used = self.FORBIDDEN & self._identifiers()
        self.assertEqual(used, set(),
                         f"connecting API referenced in code: {sorted(used)}")

    def test_the_only_bleak_import_is_the_scanner(self):
        # Ein einziger Name aus bleak - der Scanner - plus die reine
        # Verfuegbarkeitspruefung in main().
        self.assertEqual(self._bleak_imports(),
                         {"bleak:BleakScanner", "import:bleak"})

    def test_bleak_is_never_imported_at_module_level(self):
        # Traegend fuer zwei Zusagen: --help funktioniert ohne bleak, und die
        # gesamte Auswertung ist ohne die optionale Abhaengigkeit testbar -
        # genau das tut diese Datei ja gerade.
        for node in self.TREE.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                module = getattr(node, "module", None) or ""
                names = [a.name for a in node.names]
                self.assertNotEqual(module.split(".")[0], "bleak", ast.dump(node))
                self.assertNotIn("bleak", [n.split(".")[0] for n in names])
        self.assertNotIn("bleak", vars(midea_ble_check))


class CliTests(unittest.TestCase):
    """Die beiden Wege, die ein Nutzer als Erstes geht - im Unterprozess, weil
    sie ueber sys.exit laufen."""

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO_DIR / "midea_ble_check.py"), *args],
            cwd=str(REPO_DIR), capture_output=True, text=True,
            env={**os.environ, "MIDEA_IECO_LANG": "en"}, timeout=60)

    def test_help_works_without_bleak_installed(self):
        result = self._run("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--show-raw", result.stdout)

    def test_a_nonsensical_timeout_is_refused_before_any_radio_contact(self):
        for bad in ("0", "-5", "9999"):
            result = self._run("--timeout", bad)
            self.assertEqual(result.returncode, 1, bad)
            self.assertIn("--timeout must be", result.stderr)
            # Entscheidend: die Ablehnung kommt VOR dem Scan.
            self.assertNotIn("Scanning for", result.stdout)

    @unittest.skipIf(BLEAK_INSTALLED, "bleak installed - the miss cannot occur")
    def test_a_missing_bleak_is_reported_clearly_and_early(self):
        result = self._run()
        self.assertEqual(result.returncode, 1)
        self.assertIn("'bleak' library is not installed", result.stderr)
        self.assertIn("requirements-ble.txt", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


# --------------------------------------------------------------------------
# 4. Abhaengigkeitsvertrag
# --------------------------------------------------------------------------

class BleakContractTests(unittest.TestCase):
    """Die Form, auf die sich das Werkzeug in der ECHTEN Bibliothek stuetzt.

    Ohne diese Schicht saehe die Suite auch dann gruen aus, wenn bleak die
    Scanschnittstelle umbaut - die Attrappen oben wuerden ja weiter passen.

    Uebersprungen, solange der optionale Zusatz nicht installiert ist: die
    uebrige Suite muss ohne ihn gruen sein. Ist STRICT_ENV gesetzt, wird das
    Ueberspringen zum Fehler - genau wie beim msmart-Vertrag in test_conn.py und
    aus demselben Grund: unittest beendet einen komplett uebersprungenen Lauf mit
    0, ein Waechter darf sich nicht selbst stillegen koennen. Der CI-Schritt
    setzt die Variable, weil dort ein fehlendes bleak selbst schon ein Befund
    ist."""

    #: Gesetzt vom CI-Schritt: hier darf nicht uebersprungen werden.
    STRICT_ENV = "MIDEA_IECO_REQUIRE_BLEAK"

    @classmethod
    def setUpClass(cls):
        if BLEAK_INSTALLED:
            return
        reason = "bleak is an optional extra (requirements-ble.txt)"
        if os.environ.get(cls.STRICT_ENV, "").strip():
            raise AssertionError(
                f"{cls.STRICT_ENV} ist gesetzt, der Vertrag MUSS hier laufen: "
                f"{reason}")
        raise unittest.SkipTest(reason)

    def test_discover_accepts_the_return_adv_keyword(self):
        import inspect

        from bleak import BleakScanner
        params = inspect.signature(BleakScanner.discover).parameters
        self.assertIn("return_adv", params)
        self.assertIn("timeout", params)

    def test_advertisement_data_carries_the_three_fields_we_read(self):
        from bleak.backends.scanner import AdvertisementData
        for field in ("manufacturer_data", "rssi", "local_name"):
            self.assertIn(field, AdvertisementData._fields)

    def test_ble_device_exposes_address_and_name(self):
        from bleak.backends.device import BLEDevice
        for field in ("address", "name"):
            self.assertIn(field, BLEDevice.__slots__)


if __name__ == "__main__":
    unittest.main()
