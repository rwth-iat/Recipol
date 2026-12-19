"""Service-scoped settings, class resolution and optional static values."""

from xml.etree import ElementTree as ET

import pytest

from synthetic_data import Signal, uid, write_module, write_package, write_recipe
from src.backend import control
from src.backend.mtp_parser import NAMESPACE as N, getMtps
from src.backend.opcua_recording import OpcUaRecordingManager


CONFIG = "MTPServiceSUCLib/ServiceParameter/ConfigurationParameter"
PROCEDURE = "MTPServiceSUCLib/Service/Procedure"
LIMITS = {"VMin": 0, "VMax": "19.75", "VUnit": 1006}


def configured(tmp_path, defaults):
    return write_module(tmp_path, "Flint", [("Align", 7, True, [])],
                        config=[("Delay", "AnaServParam", defaults)])


def test_service_membership_and_independent_metadata(tmp_path):
    aml = write_module(
        tmp_path, "Flint", [("Align", 7, True, [Signal("Travel")]), ("Park", 9, False, [])],
        config=[("Delay", "AnaServParam", dict(LIMITS, VExt="0")),
                ("Guard", "BinServParam", {"VOut": "false"})],
    )
    tree = ET.parse(aml)
    root = tree.getroot()
    service = root.find(f"{N}InstanceHierarchy[@Name='Services']/{N}InternalElement")
    service.set("RefBaseSystemUnitPath", "MTPServiceSUCLib/Service")
    for child in service.findall(f"{N}InternalElement[@Name='Align']"):
        child.set("RefBaseSystemUnitPath", PROCEDURE)
    # A local, explicitly derived configuration class is valid. An arbitrary
    # suffix on an unknown class is insufficient, even with a ProcedureID.
    lib = ET.SubElement(root, N + "SystemUnitClassLib", Name="Local")
    ET.SubElement(lib, N + "SystemUnitClass", Name="Setting", RefBaseClassPath=CONFIG)
    service.find(f"{N}InternalElement[@Name='GuardLink']").set("RefBaseSystemUnitPath", "Local/Setting")
    other = ET.SubElement(service, N + "InternalElement", Name="Extra",
                          RefBaseSystemUnitPath="Unknown/Procedure")
    for key, value in (("ProcedureID", "5"), ("RefID", uid("Extra"))):
        ET.SubElement(ET.SubElement(other, N + "Attribute", Name=key), N + "Value").text = value
    tree.write(aml)
    messages = []
    pea, = getMtps([write_package(aml)], logger=messages.append)
    svc, = pea.servs
    assert any("Unknown/Procedure" in m for m in messages)
    assert svc.procs == pea.procs
    assert [(p.name, p.procId) for p in pea.procs] == [("Align", 7), ("Park", 9)]
    delay, guard = svc.config_params
    assert delay.id == uid("Flint/Delay")
    assert delay.element_refid == delay.refid == uid("Flint/reference/Delay")
    assert delay.element_id == uid("Flint/config/Delay")
    assert delay.element_name == "DelayLink"
    assert delay.parameter_type == guard.parameter_type == "ConfigurationParameter"
    assert guard.ref_base_system_unit_path == "Local/Setting"
    assert guard.data_assembly_path.endswith("/BinServParam")
    assert guard.paramElem["VOut"]["Type"] == "BOOL"
    assert guard.default == "false"
    assert delay.data_assembly_path.endswith("/AnaServParam")
    assert (delay.default, delay.min, delay.max, delay.unit) == ("0", 0.0, 19.75, "Minute")
    assert delay.paramElem["VExt"] == {"ID": "Config.Delay.VExt", "Access": 3,
                                       "Type": "REAL", "Default": "0"}
    for key in (delay.id, delay.refid, delay.element_id):
        assert pea.getProcedure(key) is None
        assert not pea.hasProcedure(key) and not pea.hasParameter(key)
        assert all(p.getParameter(key) is None for p in pea.procs)
    original = pea.getInstance(delay.refid)
    assert original not in pea.sensacts
    delay.paramElem["VExt"]["Access"] = 0
    assert original.paramElem["VExt"]["Access"] == 3
    assert original.parameter_type == "AnaServParam" and original.element_id is None


def test_config_does_not_enter_recipe_or_recording(tmp_path):
    aml = configured(tmp_path, {"VOut": 4})
    recipe = write_recipe(tmp_path, [("Move", "Align", "Step Move is Completed")],
                          [(1, "Flint/Delay", "9", "minute")])
    package = write_package(aml)
    parsed = control.bml.main(input_file=recipe)
    assert len(parsed[2].getParameter()) == 1
    with pytest.raises(ValueError, match="expected one ProcedureParameter"):
        control.build_execution_procedure([recipe], [package])
    # Keep the same definition in Formula, without an illegal execution request.
    tree = ET.parse(recipe)
    element = tree.find(".//{*}RecipeElement/{*}Parameter/..")
    element.remove(element.find("{*}Parameter"))
    assert len(tree.findall(".//{*}Formula/{*}Parameter")) == 1
    tree.write(recipe)
    plan, _ = control.build_execution_procedure([recipe], [package])
    assert plan[2]["bml"].getParameter() == []
    assert plan[2]["params"] == []
    manager = OpcUaRecordingManager(procedure=plan, recipe_files=[recipe], logger=None,
                                    output_path=tmp_path / "out.csv")
    assert manager._build_signal_catalog() == ([], 1)
    assert manager._build_procedure_parameters() == []


def test_explicit_derived_classes_and_reordered_hierarchies(tmp_path):
    aml = configured(tmp_path, {"VOut": "sample"})
    tree = ET.parse(aml)
    root = tree.getroot()
    root.insert(0, root[-1])
    del root[-1]
    lib = ET.SubElement(root, N + "SystemUnitClassLib", Name="Local")
    for name, cls, parent in [
        ("Align", "Activity", PROCEDURE),
        ("Delay", "Message", "MTPDataObjectSUCLib/DataAssembly/ServiceElement/ParameterElement/StringServParam"),
    ]:
        ET.SubElement(lib, N + "SystemUnitClass", Name=cls, RefBaseClassPath=parent)
        node = tree.find(f".//{N}InternalElement[@Name='{name}']")
        node.set("RefBaseSystemUnitPath", "Local/" + cls)
    tree.write(aml)
    pea, = getMtps([aml])
    assert pea.getProcedure(uid("Align")).procId == 7
    param, = pea.servs[0].config_params
    assert param.default == "sample" and param.data_assembly_path == "Local/Message"
    assert param.paramElem["VOut"]["Type"] == "STRING"


def test_unresolved_typed_numeric_id_is_not_a_limit(tmp_path):
    aml = configured(tmp_path, {"VMin": None})
    tree = ET.parse(aml)
    tree.find(f".//{N}Attribute[@Name='VMin']/{N}Value").text = "123"
    tree.write(aml)
    pea, = getMtps([aml])
    assert pea.servs[0].config_params[0].min is None


def test_optional_hmi_dimensions_use_default_without_casting_none(tmp_path):
    aml = configured(tmp_path, {})
    tree = ET.parse(aml)
    hmi = ET.SubElement(tree.getroot(), N + "InstanceHierarchy", Name="HMI")
    picture = ET.SubElement(hmi, N + "InternalElement", RefBaseSystemUnitPath="MTPHMISUCLib/Picture")
    ET.SubElement(picture, N + "Attribute", Name="Height")
    width = ET.SubElement(picture, N + "Attribute", Name="Width")
    ET.SubElement(width, N + "DefaultValue").text = "312"
    tree.write(aml)
    pea, = getMtps([aml])
    assert pea.hmis[0].height is None and pea.hmis[0].width == 312


@pytest.mark.parametrize("ref", [None, "", "missing", uid("Flint/Panel")])
def test_bad_configuration_link_diagnosed(tmp_path, ref):
    aml = configured(tmp_path, {})
    tree = ET.parse(aml)
    link = tree.find(f".//{N}InternalElement[@Name='DelayLink']")
    if ref is None:
        link.remove(link.find(N + "Attribute"))
    else:
        link.find(f"{N}Attribute/{N}Value").text = ref
    tree.write(aml)
    messages = []
    pea, = getMtps([aml], logger=messages.append)
    assert not pea.servs[0].config_params
    assert [p.name for p in pea.procs] == ["Align"]
    assert any("RefID" in msg and "DelayLink" in msg for msg in messages)


@pytest.mark.parametrize("selector", [None, "", "0", "-2", "7.0", "4294967296"])
def test_missing_or_invalid_procedure_id_does_not_create_procedure(tmp_path, selector):
    aml = configured(tmp_path, {})
    tree = ET.parse(aml)
    proc = tree.find(f".//{N}InternalElement[@Name='Align']")
    attr = proc.find(f"{N}Attribute[@Name='ProcedureID']")
    if selector is None:
        proc.remove(attr)
    else:
        attr.find(N + "Value").text = selector
    tree.write(aml)
    messages = []
    pea, = getMtps([aml], logger=messages.append)
    assert not pea.procs and not pea.servs[0].procs
    assert any("ProcedureID" in msg for msg in messages)


@pytest.mark.parametrize("missing", [("VMin",), ("VMax",), ("VUnit",), tuple(LIMITS)])
@pytest.mark.parametrize("present", [True, False])
def test_missing_limits_do_not_invent_static_values(tmp_path, missing, present):
    defaults = {k: v for k, v in LIMITS.items() if k not in missing}
    if present:
        defaults.update(dict.fromkeys(missing))
    pea, = getMtps([configured(tmp_path, defaults)])
    param, = pea.servs[0].config_params
    assert param.min == defaults.get("VMin")
    assert param.max == (None if "VMax" in missing else 19.75)
    assert param.unit == (None if "VUnit" in missing else "Minute")
    for key in missing:
        attr = param.paramElem[key]
        assert attr["Default"] is None
        assert attr["ID"] == (f"Config.Delay.{key}" if present else None)
        assert attr["Access"] == (1 if present else None)


@pytest.mark.parametrize("value", ["nan", "inf", "typo", " "])
def test_invalid_or_blank_values_keep_interface(tmp_path, value):
    messages = []
    pea, = getMtps([configured(tmp_path, dict.fromkeys(LIMITS, value))], logger=messages.append)
    param, = pea.servs[0].config_params
    assert param.min is param.max is param.unit is param.unitval is None
    assert param.paramElem["VUnit"]["ID"] == "Config.Delay.VUnit"
    assert len(messages) == (3 if value.strip() else 0)


def test_explicit_static_values_numeric_interface_and_unknown_unit(tmp_path):
    aml = configured(tmp_path, dict.fromkeys(LIMITS))
    tree = ET.parse(aml)
    assembly = tree.find(f".//{N}InternalElement[@Name='Delay']")
    for key, value in (("VMin", "-0.25"), ("VMax", "47"), ("VUnit", "6578")):
        attr = assembly.find(f"{N}Attribute[@Name='{key}']")
        attr.set("AttributeDataType", "xs:float" if key == "VMin" else "xs:int")
        if key == "VMax":
            interface = tree.find(f".//{N}ExternalInterface[@Name='Config.Delay.VMax']")
            interface.set("ID", value)
        attr.find(N + "Value").text = value
    tree.write(aml)
    pea, = getMtps([aml])
    param, = pea.servs[0].config_params
    assert param.min == -0.25 and param.max is None
    assert param.unitval == 6578 and param.unit is None
    assert param.paramElem["VMax"]["ID"] == "Config.Delay.VMax"
