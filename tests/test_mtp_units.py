"""Unit identity and ambiguity checks independent of private recipes."""

from collections import defaultdict

import pytest

from src.backend import mtp_units as units
from src.backend import control
from src.backend.opcua_recording import OpcUaRecordingManager
from synthetic_data import Signal, write_module, write_package, write_recipe


def test_complete_catalog():
    names = defaultdict(set)
    assert len(units.UNIT_MAP) == 617
    for code, name in units.UNIT_MAP.items():
        assert units.getUnit(code) == name
        names[name.strip().casefold()].add(code)
    for name, codes in names.items():
        if name in ("", "-", "unit not known", "special"):
            with pytest.raises(ValueError, match="unknown"):
                units.resolve_unit(name)
        elif len(codes) != 1:
            with pytest.raises(ValueError, match="ambiguous"):
                units.resolve_unit(name)
        else:
            assert units.resolve_unit(f"  {name.upper()}  ") in codes


def test_aliases_and_symbols_do_not_overwrite_names():
    for code, symbols in units._SYMBOLS.items():
        assert code in units.UNIT_MAP
        for symbol in symbols:
            assert units.resolve_unit(symbol) == code
    for target, aliases in units._ALIASES.items():
        for alias in aliases:
            if len(units._NAMES[target.casefold()]) > 1:
                with pytest.raises(ValueError, match="ambiguous"):
                    units.resolve_unit(alias)
            else:
                assert units.resolve_unit(alias.upper()) == units.resolve_unit(target)


def test_collisions_across_sources(monkeypatch):
    names, exact = units._indexes({1: "One", 2: "Two", 3: "Three"},
                                  {"Two": ("one",)}, {2: ("Z",), 3: ("Z", "One", "Two")})
    monkeypatch.setattr(units, "_NAMES", names)
    monkeypatch.setattr(units, "_EXACT", exact)
    for token in ("one", "One", "Two", "Z"):
        with pytest.raises(ValueError, match="ambiguous"):
            units.resolve_unit(token)


@pytest.mark.parametrize("text, code", [
    ("Kilogram", 1088), ("KILOGRAM", 1088), ("Kilogramm", 1088), (" kg ", 1088),
    ("s", 1054), ("min", 1058), ("h", 1059), ("L", 1038), ("l", 1038),
    ("L/h", 1353), ("Liter pro Stunde", 1353), ("L/min", 1352),
    ("°C", 1001), ("Grad Celsius", 1001), ("K", 1000), ("%", 1342),
    ("Prozent", 1342), ("rpm", 1085), ("Umdrehungen pro Minute", 1085),
    ("mW", 1191), ("MW", 1189), ("mPa", 1134), ("MPa", 1132),
    ("mm", 1013), ("m", 1010), ("g", 1089), ("Pa", 1130), ("bar", 1137),
])
def test_spelling(text, code):
    assert units.resolve_unit(text) == code


@pytest.mark.parametrize("text", ["Kg", "KG", "Mm", "pa", "UnbekannteEinheit", "L/H"])
def test_unknown_or_wrong_case(text):
    with pytest.raises(ValueError, match="unknown"):
        units.resolve_unit(text)


@pytest.mark.parametrize("text, expected", [
    ("g", 1088), ("min", 1054), ("L/min", 1353), ("K", 1001),
    ("mW", 1189), ("MW", 1191), ("mPa", 1132), ("MPa", 1134),
])
def test_incompatible_unit(text, expected):
    with pytest.raises(ValueError, match="incompatible") as exc:
        units.check_unit(text, None, expected)
    assert f"VUnit={expected}" in str(exc.value)
    assert units.getUnit(expected) in str(exc.value)


@pytest.mark.parametrize("code", [1418, 1560, 1561, 1624, 1998, 1999, 9999])
def test_unsupported_vunit(code):
    with pytest.raises(ValueError, match=f"unsupported VUnit={code}"):
        units.check_unit(units.getUnit(code) or "", None, code)


@pytest.mark.parametrize("text, pair", [
    ("Second", (1007, 1054)), ("SECOND", (1007, 1054)), ("Sekunde", (1007, 1054)),
    ("Sekunden", (1007, 1054)), ("Minute", (1006, 1058)), ("Liter", (1038, 1574)),
])
def test_contextual_names(text, pair):
    with pytest.raises(ValueError, match="ambiguous"):
        units.resolve_unit(text)
    for code in pair:
        units.check_unit(text, None, code)
    with pytest.raises(ValueError, match="incompatible"):
        units.check_unit(text, None, 1088)


@pytest.mark.parametrize("symbol, code", [("s", 1007), ("min", 1006), ("L", 1574)])
def test_symbol_cannot_follow_duplicate_label(symbol, code):
    with pytest.raises(ValueError, match="incompatible"):
        units.check_unit(symbol, None, code)


def test_missing_metadata_and_zero():
    units.check_unit("", None, None)
    units.check_unit("", None, 0)
    units.check_unit("kg", None, None, live_pending=True)
    with pytest.raises(ValueError, match="empty unit"):
        units.check_unit("kg", None, 0)
    with pytest.raises(ValueError, match="unknown"):
        units.check_unit("KG", None, None, live_pending=True)
    with pytest.raises(ValueError, match="ambiguous"):
        units.check_unit("Cubic meter", None, 1034)


def test_explicit_unit_requires_evidence_before_connection(tmp_path, monkeypatch):
    parameter = Signal("Mass", "ProcedureParameter", "VOut")
    aml = write_module(tmp_path, "Arc", [("Dose", 1, True, [parameter])])
    recipe = write_recipe(tmp_path, [("One", "Dose", "True")], [(1, "Arc/Mass", "7", "kg")])
    monkeypatch.setattr(control.opc, "namespace", lambda *_: pytest.fail("connected"))
    with pytest.raises(ValueError, match="Mass.*'kg'.*VUnit unavailable"):
        control.run_from_files([aml], [recipe])


def test_same_name_cannot_mask_changed_code():
    with pytest.raises(ValueError, match="1007.*1054"):
        units.check_unit("Second", None, 1054, imported_code=1007)


@pytest.mark.parametrize("text", ["Kilogram", " kg ", "KILOGRAMM"])
def test_recipe_and_recording_preserve_input(tmp_path, text):
    parameter = Signal("Mass", "ProcedureParameter", "VOut", limits=(("VUnit", 1088),))
    aml = write_module(tmp_path, "Arc", [("Dose", 1, True, [parameter])])
    recipe = write_recipe(tmp_path, [("One", "Dose", "True")], [(1, "Arc/Mass", "007", text)])
    for path in (aml, write_package(aml)):
        plan, _ = control.build_execution_procedure([recipe], [path])
        item, = plan[2]["params"]
        assert (item.raw, item.value, item.unit) == ("007", 7, text)
        recorder = OpcUaRecordingManager(procedure=plan, recipe_files=[recipe], logger=None,
                                         output_path=tmp_path / "out.csv")
        record, = recorder._build_procedure_parameters()
        assert (record.configured_value, record.unit) == ("007", text)


def test_incompatible_before_connection(tmp_path, monkeypatch):
    parameter = Signal("Mass", "ProcedureParameter", "VOut", limits=(("VUnit", 1088),))
    aml = write_module(tmp_path, "Arc", [("Dose", 1, True, [parameter])])
    recipe = write_recipe(tmp_path, [("One", "Dose", "True")], [(1, "Arc/Mass", "7", "g")])
    monkeypatch.setattr(control.opc, "namespace", lambda *_: pytest.fail("connected"))
    with pytest.raises(ValueError, match="Mass.*'g'.*incompatible.*1088.*Kilogram"):
        control.run_from_files([aml], [recipe])
