"""Generate minimal, fictional CAEX and BatchML documents in pytest's tmp_path."""

from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree as ET


def uid(label):
    return str(uuid5(NAMESPACE_URL, "urn:example:recipol:" + label))


@dataclass(frozen=True)
class Signal:
    name: str
    kind: str = "ProcessValueOut"
    channel: str = "V"
    access: int = 1
    node: str = ""


def _attribute(parent, name, value):
    ET.SubElement(ET.SubElement(parent, "Attribute", Name=name), "Value").text = str(value)


def write_module(tmp_path, name, procedures, *, endpoint="opc.tcp://127.0.0.1:49101/",
                 namespace=None, channels=(), sensors=()):
    """One service. Each procedure tuple supplies name, ID, self-completion and signals."""
    root = ET.Element("CAEXFile", xmlns="http://www.dke.de/CAEX")
    hierarchy = ET.SubElement(root, "InstanceHierarchy", Name="ModuleTypePackage")
    module = ET.SubElement(hierarchy, "InternalElement", Name=name)
    communication = ET.SubElement(module, "InternalElement", Name="CommunicationSet")
    instances = ET.SubElement(communication, "InternalElement", Name="InstanceList")
    sources = ET.SubElement(communication, "InternalElement", Name="SourceList")
    server = ET.SubElement(sources, "InternalElement", Name="LocalServer")
    _attribute(server, "Endpoint", endpoint)
    _attribute(server, "Namespace", namespace or f"urn:example:{name}")

    def instance(label, kind):
        return ET.SubElement(instances, "InternalElement", Name=label, ID=uid(f"{name}/{label}"),
                             RefBaseSystemUnitPath=f"MTPDataObjectSUCLib/DataAssembly/{kind}")

    def bind(item, key, address, access):
        ref = uid(f"{item.get('ID')}/{key}")
        _attribute(item, key, ref)
        interface = ET.SubElement(server, "ExternalInterface", ID=ref, Name=address)
        _attribute(interface, "Identifier", address)
        _attribute(interface, "Access", access)

    panel = instance("Panel", "ServiceElement/ServiceControl")
    for key in channels:
        bind(panel, key, key, 3 if key.endswith(("Op", "Ext")) else 1)

    services = ET.SubElement(root, "InstanceHierarchy", Name="Services")
    service = ET.SubElement(services, "InternalElement", Name="Station", ID=uid(name + "/station"))
    _attribute(service, "RefID", panel.get("ID"))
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
        item = instance(signal.name, kind)
        address = signal.node or f"Bench.{signal.name}.{signal.channel}"
        bind(item, signal.channel, address, signal.access)

    path = tmp_path / f"{name}.aml"
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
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
        ET.SubElement(step, "Description").text = name
        element = ET.SubElement(master, "RecipeElement")
        ET.SubElement(element, "ID").text = ref
        ET.SubElement(element, "RecipeElementType").text = kind
        for index, parameter, value, unit in assignments:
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
                    ET.SubElement(assignment, "DataType").text = "integer"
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
        return Signal(name, "ProcedureParameter", "VOut")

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
        (1, "Lumen/Stroke", "41", "mm"), (1, "Lumen/Count", "13", "pieces"),
        (2, "Lumen/Pitch", "17", "mm"), (2, "Lumen/Cycles", "26", "cycles"),
        (3, "Opal/AirTarget", "37", "degC"), (3, "Opal/Speed", "73", "rpm"),
    ])
    return recipe, modules
