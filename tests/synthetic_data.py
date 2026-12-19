"""Generate minimal, fictional CAEX and BatchML documents in pytest's tmp_path."""

from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile


def uid(label):
    return str(uuid5(NAMESPACE_URL, "urn:example:recipol:" + label))


@dataclass(frozen=True)
class Signal:
    name: str
    kind: str = "ProcessValueOut"
    channel: str = "V"
    access: int = 1
    node: str = ""
    assembly: str = ""
    limits: tuple = ()


PARAM_FLAGS = ("Sync StateChannel StateAutOp StateOpOp StateAutAct StateOpAct StateOffAct "
               "SrcChannel SrcExtOp SrcExtAct SrcIntAct ApplyEn ApplyExt ApplyOp").split()


def _attribute(parent, name, value):
    ET.SubElement(ET.SubElement(parent, "Attribute", Name=name), "Value").text = str(value)


def write_module(tmp_path, name, procedures, *, endpoint="opc.tcp://127.0.0.1:49101/",
                 namespace=None, channels=(), sensors=(), config=()):
    """One service. Each procedure tuple supplies name, ID, self-completion and signals."""
    root = ET.Element("CAEXFile", xmlns="http://www.dke.de/CAEX", FileName="design.aml")
    hierarchy = ET.SubElement(root, "InstanceHierarchy", Name="ModuleTypePackage")
    module = ET.SubElement(hierarchy, "InternalElement", Name=name, ID=uid("module/" + name))
    communication = ET.SubElement(module, "InternalElement", Name="CommunicationSet")
    instances = ET.SubElement(communication, "InternalElement", Name="InstanceList")
    sources = ET.SubElement(communication, "InternalElement", Name="SourceList")
    server = ET.SubElement(sources, "InternalElement", Name="LocalServer")
    _attribute(server, "Endpoint", endpoint)
    _attribute(server, "Namespace", namespace or f"urn:example:{name}")

    def instance(label, kind):
        return ET.SubElement(instances, "InternalElement", Name=label, ID=uid(f"{name}/{label}"),
                             RefBaseSystemUnitPath=f"MTPDataObjectSUCLib/DataAssembly/{kind}")

    def bind(item, key, address, access, default=None):
        ref = uid(f"{item.get('ID')}/{key}")
        attr = ET.SubElement(item, "Attribute", Name=key, AttributeDataType="xs:IDREF")
        if default is not None:
            ET.SubElement(attr, "DefaultValue").text = str(default)
        ET.SubElement(attr, "Value").text = ref
        interface = ET.SubElement(server, "ExternalInterface", ID=ref, Name=address)
        _attribute(interface, "Identifier", address)
        _attribute(interface, "Access", access)

    panel = instance("Panel", "ServiceElement/ServiceControl")
    for key in channels:
        bind(panel, key, key, 3 if key.endswith(("Op", "Ext")) else 1)

    services = ET.SubElement(root, "InstanceHierarchy", Name="Services")
    service = ET.SubElement(services, "InternalElement", Name="Station", ID=uid(name + "/station"))
    _attribute(service, "RefID", panel.get("ID"))
    for label, kind, defaults in config:
        item = instance(label, "ServiceElement/ParameterElement/" + kind)
        ref_id = uid(f"{name}/reference/{label}")
        _attribute(item, "RefID", ref_id)
        for key, default in defaults.items():
            bind(item, key, f"Config.{label}.{key}", 3 if key == "VExt" else 1, default)
        ref = ET.SubElement(service, "InternalElement", Name=label + "Link",
                            ID=uid(f"{name}/config/{label}"),
                            RefBaseSystemUnitPath="MTPServiceSUCLib/ServiceParameter/ConfigurationParameter")
        _attribute(ref, "RefID", ref_id)
    signals = dict.fromkeys(sensors)
    for label, number, self_completing, values in procedures:
        proc = ET.SubElement(service, "InternalElement", Name=label, ID=uid("element/" + label))
        _attribute(proc, "RefID", uid(label))
        _attribute(proc, "ProcedureID", number)
        _attribute(proc, "IsSelfCompleting", str(self_completing).lower())
        for signal in values:
            signals[signal] = None  # shared values have one base instance
            ref = ET.SubElement(proc, "InternalElement", Name=signal.name,
                                RefBaseSystemUnitPath="MTPServiceSUCLib/" + signal.kind)
            _attribute(ref, "RefID", uid(f"{name}/{signal.name}"))

    for signal in signals:
        kind = {"Text": "StringView", "VOut": "DIntServParam"}.get(signal.channel, "AnaView")
        item = instance(signal.name, signal.assembly or kind)
        address = signal.node or f"Bench.{signal.name}.{signal.channel}"
        bind(item, signal.channel, address, signal.access)
        if signal.kind == "ProcedureParameter":
            for key in [*PARAM_FLAGS, "VExt", "VOp", "VReq"]:
                access = 3 if key.endswith(("Op", "Ext")) else 1
                bind(item, key, f"Bench.{signal.name}.{key}", access)
            for key, default in signal.limits:
                bind(item, key, f"Bench.{signal.name}.{key}", 1, default)

    path = tmp_path / f"{name}.aml"
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
    return path


def package_parts(aml, target="/Manifest.aml"):
    return {
        "_rels/.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="root" Type="http://schemas.automationml.org/container/relationship/RootDocument" '
            f'Target="{target}"/></Relationships>'
        ),
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="aml" ContentType="model/vnd.automationml+xml"/>'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '</Types>'
        ),
        target.lstrip("/"): aml.read_bytes(),
    }


def write_package(aml, *, parts=None, compression=ZIP_DEFLATED):
    path = aml.with_suffix(".mtp")
    with ZipFile(path, "w", compression=compression) as package:
        for name, data in (package_parts(aml) if parts is None else parts).items():
            package.writestr(name, data)
    return path


def write_recipe(tmp_path, steps, assignments=()):
    """Steps contain a description, procedure label and outgoing condition."""
    root = ET.Element("BatchInformation", xmlns="http://www.mesa.org/xml/B2MML")
    master = ET.SubElement(root, "MasterRecipe")
    ET.SubElement(master, "ID").text = "TrialIndigo"
    ET.SubElement(master, "Version").text = "3.7"
    ET.SubElement(ET.SubElement(master, "Header"), "ProductID").text = "IndigoSample"
    formula = ET.SubElement(master, "Formula") if assignments else None
    logic = ET.SubElement(master, "ProcedureLogic")
    chain = ["S1"]
    for i in range(1, len(steps) + 2):
        chain.extend((f"T{i}", f"S{i+1}"))
    for i, (source, target) in enumerate(zip(chain, chain[1:]), 1):
        link = ET.SubElement(logic, "Link")
        ET.SubElement(link, "ID").text = f"L{i}"
        for side, ref in (("From", source), ("To", target)):
            end = ET.SubElement(link, side + "ID")
            ET.SubElement(end, side + "IDValue").text = ref
            ET.SubElement(end, side + "Type").text = "Step" if ref.startswith("S") else "Transition"
            ET.SubElement(end, "IDScope").text = "Internal"
        ET.SubElement(link, "LinkType").text = "ControlLink"
        ET.SubElement(link, "Depiction").text = "None"

    operations = [(f"{i:03d}:{uid(proc)}", name, "Operation")
                  for i, (name, proc, _) in enumerate(steps, 1)]
    sequence = [("Init", "Init", "Begin"), *operations, ("End", "End", "End")]
    for i, (ref, name, kind) in enumerate(sequence):
        step = ET.SubElement(logic, "Step")
        ET.SubElement(step, "ID").text = f"S{i+1}"
        ET.SubElement(step, "RecipeElementID").text = ref
        ET.SubElement(step, "RecipeElementVersion").text = "1.0"
        if name is not None:
            ET.SubElement(step, "Description").text = name
        element = ET.SubElement(master, "RecipeElement")
        ET.SubElement(element, "ID").text = ref
        ET.SubElement(element, "RecipeElementType").text = kind
        for index, parameter, value, unit, *dtype in assignments:
            if index != i:
                continue
            for parent in (formula, element):
                param = ET.SubElement(parent, "Parameter")
                ET.SubElement(param, "ID").text = f"{i:03d}:{uid(parameter)}"
                ET.SubElement(param, "ParameterType").text = "ProcessParameter"
                if parent is formula:
                    assignment = ET.SubElement(param, "Value")
                    ET.SubElement(assignment, "ValueString").text = value
                    ET.SubElement(assignment, "DataInterpretation").text = "Constant"
                    ET.SubElement(assignment, "DataType").text = dtype[0] if dtype else "integer"
                    ET.SubElement(assignment, "UnitOfMeasure").text = unit

    for i, condition in enumerate(["True", *(s[2] for s in steps)], 1):
        transition = ET.SubElement(logic, "Transition")
        ET.SubElement(transition, "ID").text = f"T{i}"
        ET.SubElement(transition, "Condition").text = condition
    path = tmp_path / "trial.xml"
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
    return path


def catalog_files(tmp_path, *, extended=False):
    """Two or three modules with shared, unselected and write-only values."""
    note = Signal("RunNote", channel="Text")

    def setting(name):
        code = {"Stroke": 1013, "Pitch": 1013, "AirTarget": 1001, "Speed": 1085}.get(name)
        return Signal(name, "ProcedureParameter", "VOut", limits=(("VUnit", code),) if code else ())

    def readings(prefix, count):
        return [Signal(f"{prefix}{i}") for i in range(count)]

    lumen = write_module(tmp_path, "Lumen", [
        ("Prime", 7, True, [note, setting("Stroke"), setting("Count"), *readings("Feed", 6)]),
        ("Polish", 8, True, [note, setting("Pitch"), setting("Cycles"), *readings("Finish", 6)]),
        ("Unused", 9, True, [Signal("Unselected")]),
    ])
    opal = write_module(tmp_path, "Opal", [
        ("Dry", 7, True, [setting("AirTarget"), setting("Speed"), setting("Unassigned"),
                          Signal("Probe"), Signal("Ready", "ProcessValueIn", access=3),
                          *readings("Vapour", 4)]),
    ])
    modules = [lumen, opal]
    labels = ["Prime", "Polish", "Dry"]
    if extended:
        shared = Signal("Quality")
        modules.append(write_module(tmp_path, "Kite", [
            ("Sort", 7, True, [shared, Signal("Probe"), Signal("Blind", "ProcessValueIn", access=2)]),
            ("Pack", 8, True, [shared, Signal("Seal")]),
            ("Ship", 9, True, [shared, Signal("Ticket", channel="Text")]),
        ], endpoint="opc.tcp://127.0.0.1:49102/"))
        labels.extend(("Sort", "Pack", "Ship"))

    recipe = write_recipe(tmp_path, [(p, p, f"Step {p} is Completed") for p in labels], [
        (1, "Lumen/Stroke", "41", "mm"), (1, "Lumen/Count", "13", ""),
        (2, "Lumen/Pitch", "17", "mm"), (2, "Lumen/Cycles", "26", ""),
        (3, "Opal/AirTarget", "37", "degC"), (3, "Opal/Speed", "73", "rpm"),
    ])
    return recipe, modules
