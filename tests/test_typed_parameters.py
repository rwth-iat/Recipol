"""BatchML -> MTP mapping, independent of plant files and OPC UA servers."""

from xml.etree import ElementTree as ET

import pytest

from synthetic_data import Signal, uid, write_module, write_package, write_recipe
from src.backend import control, parameters
from src.backend.b2mmlparser import Element, Parameter
from src.backend.mtp_models import Instance, Procedure
from src.backend.opcua_recording import OpcUaRecordingManager


@pytest.mark.parametrize("dtype, raw, target, expected", [
    ("integer", "17", "DINT", 17), ("int", "0", "DINT", 0),
    ("short", "-32768", "DINT", -32768), ("long", "+21", "DINT", 21),
    ("integer", "-2147483648", "DINT", -(2**31)), ("int", "2147483647", "DINT", 2**31-1),
    ("decimal", "1.2", "REAL", 1.2000000476837158), ("float", "5.5", "REAL", 5.5),
    ("integer", "9", "REAL", 9.0), ("double", "-1.25E+2", "REAL", -125.0),
    ("float", "12e-1", "REAL", 1.2000000476837158), ("decimal", ".0", "REAL", 0.0),
    ("boolean", "true", "BOOL", True), ("boolean", "false", "BOOL", False),
    ("boolean", "1", "BOOL", True), ("boolean", "0", "BOOL", False),
])
def test_conversion(dtype, raw, target, expected):
    value = parameters.convert(raw, dtype, target)
    assert type(value) is type(expected)
    assert value == expected


@pytest.mark.parametrize("dtype, raw, target", [
    ("integer", "2147483648", "DINT"), ("long", "-2147483649", "DINT"),
    ("short", "32768", "DINT"), ("int", "2147483648", "REAL"),
    ("long", "9223372036854775808", "REAL"), ("integer", "16777217", "REAL"),
    ("integer", "5.5", "DINT"), ("integer", "1e2", "DINT"),
    ("float", "5.0", "DINT"), ("decimal", "1e2", "REAL"),
    ("float", "1e40", "REAL"), ("double", "1e-500", "REAL"),
    ("float", "NaN", "REAL"), ("float", "+INF", "REAL"), ("float", "-Infinity", "REAL"),
    ("double", "1_2", "REAL"), ("float", "3,2", "REAL"), ("float", "", "REAL"),
    ("integer", False, "DINT"), ("integer", None, "DINT"), ("integer", "1", "BOOL"),
    ("boolean", "false", "DINT"), ("boolean", "1", "REAL"), ("boolean", "2", "BOOL"),
    ("boolean", "False", "BOOL"), ("string", "false", "BOOL"), ("unsignedInt", "4", "DINT"),
])
def test_conversion_refused(dtype, raw, target):
    with pytest.raises(ValueError):
        parameters.convert(raw, dtype, target)


def simple(value="0", dtype="integer", unit=""):
    p = Instance("Target", "target")
    p.data_assembly_path = "ServiceElement/ParameterElement/DIntServParam"
    p.parameter_type = "ProcedureParameter"
    proc = Procedure("Trial", "operation")
    proc.addParameter(p)
    element = Element("Step", "Trial1")
    element.addParameter(Parameter("local:target", value, dtype, unit))
    return proc, element, p


@pytest.mark.parametrize("lower, upper, raw, valid", [
    (0, 3, "0", True), (0, 3, "2", True), (0, 3, "3", True),
    (0, None, "-1", False), (None, 0, "1", False),
    (None, 0, "-1", True), (0, None, "999", True), (None, None, "-999", True),
    (3, 1, "2", False), (0.25, 4, "1", False),
])
def test_static_limits(lower, upper, raw, valid):
    proc, element, p = simple(raw)
    p.min, p.max = lower, upper
    if valid:
        assert control._map_params(proc, element)[0].value == int(raw)
    else:
        with pytest.raises(ValueError, match="VMin|VMax"):
            control._map_params(proc, element)


@pytest.mark.parametrize("unit, code", [
    ("Sekunde", 1007), ("Second", 1054), ("Liter pro Stunde", 1353),
    ("Grad Celsius", 1001), ("Prozent", 1342), ("", 0), ("", None)
])
def test_units(unit, code):
    proc, element, p = simple(unit=unit)
    p.unitval = code
    assert control._map_params(proc, element)[0].unit == unit


@pytest.mark.parametrize("role", ["ConfigurationParameter", "ReportValue", "ProcessValueIn",
                                  "ProcessValueOut", None])
def test_only_procedure_parameters(role):
    proc, element, p = simple()
    p.parameter_type = role
    with pytest.raises(ValueError, match="not a ProcedureParameter"):
        control._map_params(proc, element)


@pytest.mark.parametrize("case", ["missing", "unknown", "ambiguous", "duplicate",
                                  "unit", "no_unit", "unknown_unit", "boolean_unit", "string"])
def test_mapping_errors(case):
    proc, element, p = simple()
    if case == "missing":
        element.params[0].value = None
    if case == "unknown":
        proc.params.clear()
    if case == "ambiguous":
        proc.params.append(p)
    if case == "duplicate":
        element.addParameter(Parameter("second:target", "2", "integer", ""))
    if case in ("unit", "no_unit"):
        p.unitval = 1007
        element.params[0].unit = "Minute" if case == "unit" else ""
    if case == "unknown_unit":
        p.unitval = 9999
    if case == "boolean_unit":
        p.data_assembly_path = "BinServParam"
        element.params[0] = Parameter("target", "true", "boolean", "Second")
    if case == "string":
        p.data_assembly_path = "StringServParam"
    with pytest.raises(ValueError, match="Trial1.*target.*ValueString"):
        control._map_params(proc, element)


def test_typed_plan_local_central_and_recording(tmp_path):
    limits = (("VMin", None), ("VMax", 30), ("VUnit", None))
    signals = [Signal("Level", "ProcedureParameter", "VOut", assembly="AnaServParam", limits=limits),
               Signal("Flag", "ProcedureParameter", "VOut", assembly="BinServParam")]
    aml = write_module(tmp_path, "Arc", [("Spin", 2, True, signals)])
    xml = write_recipe(tmp_path, [(None, "Spin", "True"), ("Again", "Spin", "True")], [
        (1, "Arc/Level", "1.2", "Meter", "float"),
        (1, "Arc/Flag", "false", "", "boolean"),
        (2, "Arc/Level", "5.50", "Meter", "decimal"),
    ])
    tree = ET.parse(xml)
    formula = tree.find(".//{*}Formula")
    last = formula.findall("{*}Parameter")[-1]
    local = tree.findall(".//{*}RecipeElement/{*}Parameter")[-1]
    local.append(last.find("{*}Value"))
    formula.remove(last)
    tree.write(xml)
    for path in (aml, write_package(aml)):
        plan, _ = control.build_execution_procedure([xml], [path])
        first, flag = plan[2]["params"]
        second, = plan[4]["params"]
        assert first.step_id == "001:" + uid("Spin")
        assert first.recipe_parameter_id == "001:" + uid("Arc/Level")
        assert first.parameter.id == second.parameter.id == uid("Arc/Level")
        assert first.parameter.min is None and first.parameter.unitval is None
        assert first.parameter.max == 30
        assert first.parameter.paramElem["VMin"]["ID"] == "Bench.Level.VMin"
        assert flag.parameter.paramElem["VExt"]["Type"] == "BOOL"
        assert flag.value is False
        assert (first.assembly, first.mtp_type, first.dtype, first.unit, first.value) == (
            "AnaServParam", "REAL", "float", "Meter", 1.2000000476837158)
        assert second.dtype == "decimal" and second.value == 5.5
        rec = OpcUaRecordingManager(procedure=plan, recipe_files=[xml], logger=None,
                                    output_path=tmp_path / "out.csv")
        assert [(a.parameter_id, a.configured_value, a.unit)
                for a in rec._build_procedure_parameters()] == [
            (first.parameter.id, "1.2", "Meter"), (flag.parameter.id, "false", ""),
            (first.parameter.id, "5.50", "Meter")]


@pytest.mark.parametrize("name, raw", [("Unknown", "5"), ("Turn", "3.14")])
def test_later_step_invalid_before_recording_or_connection(tmp_path, monkeypatch, name, raw):
    aml = write_module(tmp_path, "Arc", [("Spin", 1, True, [
        Signal("Turn", "ProcedureParameter", "VOut")])])
    xml = write_recipe(tmp_path, [("First", "Spin", "True"), ("Later", "Spin", "True")],
                       [(2, "Arc/" + name, raw, "")])
    monkeypatch.setattr(control.opc, "namespace", lambda *_: pytest.fail("connected"))
    monkeypatch.setattr(OpcUaRecordingManager, "start", lambda *_: pytest.fail("recorded"))
    with pytest.raises(ValueError, match="TrialIndigo.*002:.*ValueString"):
        control.run_from_files([aml], [xml], recording_enabled=True)


@pytest.mark.parametrize("invalid", ["invalid_default", "alias", "unresolved", "no_id"])
def test_invalid_aml_blocks_plan(tmp_path, invalid):
    signal = Signal("Length", "ProcedureParameter", "VOut", limits=(("VMin", None),))
    aml = write_module(tmp_path, "Arc", [("Spin", 2, True, [signal])])
    xml = write_recipe(tmp_path, [("First", "Spin", "True")], [(1, "Arc/Length", "9", "")])
    tree = ET.parse(aml)
    if invalid == "alias":
        interface = tree.find(".//{*}ExternalInterface[@Name='Bench.Length.VOut']")
        interface.find("{*}Attribute[@Name='Identifier']/{*}Value").text = "Bench.Length.VReq"
    elif invalid == "no_id":
        interface = tree.find(".//{*}ExternalInterface[@Name='Bench.Length.VMin']")
        interface.remove(interface.find("{*}Attribute[@Name='Identifier']"))
    else:
        attr = tree.find(".//{*}Attribute[@Name='VMin']")
        if invalid == "unresolved":
            attr.find("{*}Value").text = "dangling"
        else:
            ET.SubElement(attr, "{http://www.dke.de/CAEX}DefaultValue").text = "NaN"
    tree.write(aml)
    with pytest.raises(ValueError, match="aliases|VMin"):
        control.build_execution_procedure([xml], [aml])
