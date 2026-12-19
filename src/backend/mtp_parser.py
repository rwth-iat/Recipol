"""Main XML parsing workflow for MTP files."""

import logging
import math
from copy import deepcopy
from pathlib import Path

from defusedxml.ElementTree import parse

from .mtp_package import read_mtp_root
from .mtp_models import (
    HMI,
    Instance,
    Junction,
    Line,
    Pea,
    Pipe,
    Port,
    Procedure,
    Service,
    Sink,
    Source,
    VisualObject,
)
from .mtp_units import getUnit

# Path
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"

### static variables for testing
TESTMTP1 = ARTIFACTS_DIR / "2025-11-18-Zenon_HC10_MTP_V3.0.0.aml"
TESTMTP2 = ARTIFACTS_DIR / "2025-11-10-HC20-Zenon v1.0.0.aml"
TESTMTP3 = ARTIFACTS_DIR / "2026-05-18-HC30_Stirring_V8.aml"
TESTMTPS = [TESTMTP1, TESTMTP2, TESTMTP3]
NAMESPACE = "{http://www.dke.de/CAEX}"

def _value_or_default(node):
    """Return an AML attribute's explicit value, falling back to its default."""
    if node is None:
        return None
    value = node.findtext(f"{NAMESPACE}Value")
    if value and value.strip():
        return value
    return node.findtext(f"{NAMESPACE}DefaultValue")


def _parse_access(value):
    """Normalize the OPC UA access mode while tolerating vendor extensions."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _resolve_param_interfaces(inst_node, inst, interfaces_by_id):
    """Resolve channel attributes to their OPC UA Identifier and Access mode."""
    for attr_node in inst_node.findall(f"{NAMESPACE}Attribute"):
        channel = attr_node.get("Name")
        if channel not in inst.paramElem:
            continue

        default = attr_node.findtext(f"{NAMESPACE}DefaultValue")
        interface_id = _value_or_default(attr_node)
        # A legacy export can put the interface ID in DefaultValue itself.
        default_is_link = default == interface_id and default in interfaces_by_id
        has_default = default and default.strip() and not default_is_link
        inst.paramElem[channel]["Default"] = default if has_default else None
        interface = interfaces_by_id.get(interface_id)
        if interface is None:
            continue

        identifier = interface.find(
            f"{NAMESPACE}Attribute[@Name='Identifier']"
        )
        access = interface.find(f"{NAMESPACE}Attribute[@Name='Access']")
        inst.paramElem[channel]["ID"] = _value_or_default(identifier)
        if channel in ("VUnit", "VMin", "VMax") and not inst.paramElem[channel]["ID"]:
            inst.invalid_limits.append(channel)
        inst.paramElem[channel]["Access"] = _parse_access(
            _value_or_default(access)
        )


_SERVICE_CHANNELS = (
    "CommandEn", "CommandExt", "CommandInt", "CommandOp", "ConfigParamApplyEn",
    "ConfigParamApplyExt", "ConfigParamApplyInt", "ConfigParamApplyOp", "InteractAddInfo",
    "InteractAnswerID", "InteractQuestionID", "OSLevel", "PosTextID", "ProcParamApplyEn",
    "ProcParamApplyExt", "ProcParamApplyInt", "ProcParamApplyOp", "ProcedureCur", "ProcedureExt",
    "ProcedureInt", "ProcedureOp", "ProcedureReq", "ReportValueFreeze", "SrcChannel", "SrcExtAct",
    "SrcExtAut", "SrcExtOp", "SrcIntAct", "SrcIntAut", "SrcIntOp", "StateAutAct", "StateAutAut",
    "StateAutOp", "StateChannel", "StateCur", "StateOffAct", "StateOffAut", "StateOffOp",
    "StateOpAct", "StateOpAut", "StateOpOp",
)
_SERVICE = "MTPServiceSUCLib/Service"
_PROCEDURE = _SERVICE + "/Procedure"
_CONFIG = "MTPServiceSUCLib/ServiceParameter/ConfigurationParameter"
_PROC_PARAM = "MTPServiceSUCLib/ServiceParameter/ProcedureParameter"
_PROC_MEMBERS = {
    _PROC_PARAM, "MTPServiceSUCLib/ReportValue",
    "MTPProcessValueSUCLib/ProcessValue/ReportValue",
    "MTPProcessValueSUCLib/ProcessValue/ProcessValueIn",
    "MTPProcessValueSUCLib/ProcessValue/ProcessValueOut",
    # Short forms used by older exports.
    "MTPServiceSUCLib/ProcedureParameter", "MTPServiceSUCLib/ProcessValueIn",
    "MTPServiceSUCLib/ProcessValueOut",
}
_PARAMETER_BASE = "MTPDataObjectSUCLib/DataAssembly/ServiceElement/ParameterElement"
_PARAMETER_TYPES = {
    "AnaServParam": "REAL", "DIntServParam": "DINT", "BinServParam": "BOOL", "StringServParam": "STRING",
}
_KNOWN_CLASSES = _PROC_MEMBERS | {
    _SERVICE, _PROCEDURE, _CONFIG, "MTPServiceSUCLib/RequiredEquipment", _PARAMETER_BASE,
    *(f"{_PARAMETER_BASE}/{name}" for name in _PARAMETER_TYPES),
}


def _attribute(node, name):
    return _value_or_default(node.find(f"{NAMESPACE}Attribute[@Name='{name}']"))


def _class_bases(root):
    """Only explicit local CAEX inheritance establishes a vendor subtype."""
    bases = {}
    for library in root.findall(f"{NAMESPACE}SystemUnitClassLib"):
        stack = [(library, library.get("Name", ""))]
        while stack:
            parent, prefix = stack.pop()
            for cls in parent.findall(f"{NAMESPACE}SystemUnitClass"):
                path = f"{prefix}/{cls.get('Name')}"
                bases[path] = cls.get("RefBaseClassPath")
                stack.append((cls, path))
    return bases


def _resolve_class(path, bases):
    path = (path or "").strip()
    seen = set()
    while path not in _KNOWN_CLASSES and bases.get(path) and path not in seen:
        seen.add(path)
        path = bases[path]
    return path


def _read_limit(attr, inst, interfaces, warn):
    """A dynamic Value links to an interface, even for numeric IDs."""
    name = attr.get("Name")
    default = (attr.findtext(f"{NAMESPACE}DefaultValue") or "").strip()
    value = (attr.findtext(f"{NAMESPACE}Value") or "").strip()
    is_link = value in interfaces or attr.get("AttributeDataType", "").split(":")[-1] == "IDREF"
    if is_link and value and value not in interfaces:
        inst.invalid_limits.append(name)
    raw = default or (None if is_link else value)
    if not raw or (not value and raw in interfaces):
        return
    try:
        number = int(raw) if name == "VUnit" else float(raw)
        if not math.isfinite(number):
            raise ValueError
    except (ValueError, OverflowError):
        inst.invalid_limits.append(name)
        warn(f"{inst.name}: invalid static {name} {raw!r}, ignored")
        return
    if name == "VUnit":
        inst.unitval = number
        inst.addUnit(getUnit(number))
    elif name == "VMin":
        inst.addMin(number)
    else:
        inst.addMax(number)


def _dimension(node):
    value = _value_or_default(node)
    return int(value) if value and value.strip() else None


def _linked_parameter(node, instances, kind, bases, warn):
    ref = _attribute(node, "RefID")
    base = instances.get(ref)
    if base is None:
        warn(f"{node.get('Name')}: missing, unknown or ambiguous parameter RefID {ref!r}")
        return None
    param = deepcopy(base)
    param.element_id = node.get("ID")
    param.element_name = node.get("Name")
    param.element_refid = ref
    if kind:
        param.addRefBaseSystemUnitPath(node.get("RefBaseSystemUnitPath"))
        param.parameter_type = kind.rsplit("/", 1)[-1]
    if param.parameter_type in ("ConfigurationParameter", "ProcedureParameter"):
        assembly = _resolve_class(base.data_assembly_path, bases)
        param.parameter_class = assembly.rsplit("/", 1)[-1]
        value_type = _PARAMETER_TYPES.get(param.parameter_class)
        if kind == _CONFIG and assembly and not value_type and assembly != _PARAMETER_BASE:
            warn(f"{node.get('Name')}: configuration RefID {ref!r} does not identify a parameter")
            return None
        if value_type:
            for key in ("VReq", "VOut", "VExt", "VOp", "VInt", "VFbk"):
                param.paramElem[key]["Type"] = value_type
            if value_type == "DINT":
                for key in ("VMin", "VMax", "VSclMin", "VSclMax"):
                    param.paramElem[key]["Type"] = value_type
    if kind == _CONFIG:
        # Keep channel defaults individually, including zero and binary values.
        param.default = next((param.paramElem[key]["Default"]
                              for key in ("VReq", "VOut", "V", "VExt", "VOp", "VInt")
                              if param.paramElem[key]["Default"] not in (None, "")), None)
    return param


def _read_services(root, mtp, health_refs, warn):
    bases = _class_bases(root)
    instances = {}
    for instance in mtp.insts:
        for key in {instance.id, instance.refid}:
            if key:
                instances[key] = instance if key not in instances else None
    for node in root.findall(f"{NAMESPACE}InstanceHierarchy[@Name='Services']/{NAMESPACE}InternalElement"):
        if _resolve_class(node.get("RefBaseSystemUnitPath"), bases) not in ("", _SERVICE):
            warn(f"Ignoring unknown service class {node.get('RefBaseSystemUnitPath')!r}")
            continue
        service = Service()
        service.name = node.get("Name")
        service.id = node.get("ID")
        service.refid = _attribute(node, "RefID")
        control = instances.get(service.refid)
        if control is None:
            raise ValueError(f"{service.name}: unresolved service RefID {service.refid!r}")
        service.paramElem = {key: control.paramElem[key] for key in _SERVICE_CHANNELS}
        mtp.addService(service)
        for child in node.findall(f"{NAMESPACE}InternalElement"):
            kind = _resolve_class(child.get("RefBaseSystemUnitPath"), bases)
            if kind == _CONFIG:
                param = _linked_parameter(child, instances, kind, bases, warn)
                if param is not None:
                    service.config_params.append(param)
                continue
            if kind not in ("", _PROCEDURE):
                warn(f"{service.name}: ignoring service child {kind!r}")
                continue

            # Pathless legacy procedures still require both a reference and a selector.
            ref = _attribute(child, "RefID")
            selector = (_attribute(child, "ProcedureID") or "").strip()
            valid_ref = ref and ref.strip() and ref not in instances and (not health_refs or ref in health_refs)
            valid_id = selector.isdecimal() and len(selector) <= 10 and 0 < int(selector) <= 0xFFFFFFFF
            if not valid_ref or not valid_id:
                warn(f"{child.get('Name')}: invalid procedure RefID {ref!r} or ProcedureID {selector!r}")
                continue
            proc = Procedure(name=child.get("Name"), id=ref)
            proc.element_id = child.get("ID")
            proc.serviceId = service.id
            proc.procId = int(selector)
            if any(other.procId == proc.procId for other in service.procs):
                raise ValueError(f"{service.name}: duplicate ProcedureID {selector}")
            proc.setSelfCompleting(_attribute(child, "IsSelfCompleting"))
            service.procs.append(proc)
            mtp.procs.append(proc)
            for member in child.findall(f"{NAMESPACE}InternalElement"):
                kind = _resolve_class(member.get("RefBaseSystemUnitPath"), bases)
                if kind == "MTPServiceSUCLib/RequiredEquipment":
                    continue
                if kind and kind not in _PROC_MEMBERS:
                    warn(f"{proc.name}: ignoring procedure child {kind!r}")
                    continue
                param = _linked_parameter(member, instances, kind, bases, warn)
                if param is not None:
                    proc.addParameter(param)


def validate_selection(mtps):
    """Disallow first-match resolution of duplicate module and procedure identities."""
    seen = {}
    for mtp in mtps:
        identities = [("module", mtp.id)]
        for proc in mtp.procs:
            identities.extend(("procedure", key) for key in {proc.id, proc.element_id})
        for kind, key in identities:
            if not key:
                continue
            identity = (kind, key.casefold())
            if identity in seen:
                raise ValueError(f"Duplicate {kind} ID {key}: {seen[identity]} and {mtp.source_file}")
            seen[identity] = mtp.source_file


def getMtps(input_files=None, logger=None) -> list[Pea]:
    mtps:list[Pea] = []

    if input_files is None:
        input_files =  TESTMTPS

    warn = logger or logging.getLogger(__name__).warning
    for file in input_files:
        path = Path(file)
        if path.suffix.lower() == ".mtp":
            root = read_mtp_root(path)
        elif path.suffix.lower() == ".aml":
            root = parse(path, forbid_dtd=True).getroot()
        else:
            raise ValueError(f"Unsupported MTP file format: {file}")

        modules = root.findall(f"{NAMESPACE}InstanceHierarchy[@Name='ModuleTypePackage']/{NAMESPACE}InternalElement")
        if root.tag != f"{NAMESPACE}CAEXFile" or len(modules) != 1 or not modules[0].get("Name"):
            raise ValueError(f"Expected one CAEX ModuleTypePackage in {file}")

        # create mtp object
        mtp = Pea()
        mtp.source_file = str(file)
        mtp.id = modules[0].get("ID")
        mtp.nameMtp(modules[0].get("Name"))
        health_refs = set()

        # parse mtp
        for child in root:
            if child.tag == f"{NAMESPACE}InstanceHierarchy" and child.get("Name") == "ModuleTypePackage":
                for gchild in child.iter(f"{NAMESPACE}InternalElement"):
                    if gchild.get("Name") == "CommunicationSet" or gchild.get("Name") == "Communication":
                        interfaces_by_id = {
                            interface.get("ID"): interface
                            for interface in gchild.iter(
                                f"{NAMESPACE}ExternalInterface"
                            )
                            if interface.get("ID")
                        }
                        for node in gchild:
                            if node.get("Name") == "InstanceList" or node.get("Name") == "Instances":
                                # parse instances
                                for instNode in node.iter(f"{NAMESPACE}InternalElement"):
                                    if instNode.get("RefBaseSystemUnitPath") == "MTPDataObjectSUCLib/DataAssembly/ServiceElement/ProcedureHealthView":
                                        health_refs.update(filter(None, (instNode.get("ID"), _attribute(instNode, "RefID"))))
                                        continue
                                    if (instNode.get("Name") == "InstanceList" or 
                                        instNode.get("Name") == "Instances" or
                                        instNode.get("RefBaseSystemUnitPath") == "MTPDataObjectSUCLib/DataAssembly/PeaElement/PeaInformationLabel" or
                                        instNode.get("RefBaseSystemUnitPath") == "MTPDataObjectSUCLib/DataAssembly/PeaElement/WebServerUrlInfo"
                                        ):
                                        continue
                                    inst = Instance(name=instNode.get("Name"), id=instNode.get("ID"))
                                    # Base instance type from Communication/InstanceList layer (fallback type in UI).
                                    inst.addRefBaseSystemUnitPath(instNode.get("RefBaseSystemUnitPath"))
                                    inst.data_assembly_path = inst.ref_base_system_unit_path

                                    for attrNode in instNode.iter(f"{NAMESPACE}Attribute"):
                                        if attrNode.get("Name") == "RefID":
                                            inst.addRefId(_value_or_default(attrNode))
                                        elif attrNode.get("Name") == "WQC":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['WQC']['ID'] = id
                                            inst.paramElem['WQC']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "OSLevel":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['OSLevel']['ID'] = id
                                            inst.paramElem['OSLevel']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "CommandInfo":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['CommandInfo']['ID'] = id
                                            inst.paramElem['CommandInfo']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "CommandOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['CommandOp']['ID'] = id
                                            inst.paramElem['CommandOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "CommandInt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['CommandInt']['ID'] = id
                                            inst.paramElem['CommandInt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "CommandExt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['CommandExt']['ID'] = id
                                            inst.paramElem['CommandExt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcedureOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcedureOp']['ID'] = id
                                            inst.paramElem['ProcedureOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcedureInt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcedureInt']['ID'] = id
                                            inst.paramElem['ProcedureInt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcedureExt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcedureExt']['ID'] = id
                                            inst.paramElem['ProcedureExt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateCur":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateCur']['ID'] = id
                                            inst.paramElem['StateCur']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "CommandEn":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['CommandEn']['ID'] = id
                                            inst.paramElem['CommandEn']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcedureCur":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcedureCur']['ID'] = id
                                            inst.paramElem['ProcedureCur']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcedureReq":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcedureReq']['ID'] = id
                                            inst.paramElem['ProcedureReq']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "PosTextID":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['PosTextID']['ID'] = id
                                            inst.paramElem['PosTextID']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "InteractQuestionID":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['InteractQuestionID']['ID'] = id
                                            inst.paramElem['InteractQuestionID']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "InteractAnswerID":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['InteractAnswerID']['ID'] = id
                                            inst.paramElem['InteractAnswerID']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "InteractAddInfo":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['InteractAddInfo']['ID'] = id
                                            inst.paramElem['InteractAddInfo']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateChannel":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateChannel']['ID'] = id
                                            inst.paramElem['StateChannel']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateOffAut":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateOffAut']['ID'] = id
                                            inst.paramElem['StateOffAut']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateOpAut":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateOpAut']['ID'] = id
                                            inst.paramElem['StateOpAut']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateAutAut":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateAutAut']['ID'] = id
                                            inst.paramElem['StateAutAut']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateOffOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateOffOp']['ID'] = id
                                            inst.paramElem['StateOffOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateOpOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateOpOp']['ID'] = id
                                            inst.paramElem['StateOpOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateAutOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateAutOp']['ID'] = id
                                            inst.paramElem['StateAutOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateOpAct":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateOpAct']['ID'] = id
                                            inst.paramElem['StateOpAct']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateAutAct":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateAutAct']['ID'] = id
                                            inst.paramElem['StateAutAct']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "StateOffAct":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['StateOffAct']['ID'] = id
                                            inst.paramElem['StateOffAct']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "SrcChannel":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['SrcChannel']['ID'] = id
                                            inst.paramElem['SrcChannel']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "SrcExtAut":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['SrcExtAut']['ID'] = id
                                            inst.paramElem['SrcExtAut']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "SrcIntAut":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['SrcIntAut']['ID'] = id
                                            inst.paramElem['SrcIntAut']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "SrcExtOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['SrcExtOp']['ID'] = id
                                            inst.paramElem['SrcExtOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "SrcIntOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['SrcIntOp']['ID'] = id
                                            inst.paramElem['SrcIntOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "SrcIntAct":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['SrcIntAct']['ID'] = id
                                            inst.paramElem['SrcIntAct']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "SrcExtAct":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['SrcExtAct']['ID'] = id
                                            inst.paramElem['SrcExtAct']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcParamApplyEn":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcParamApplyEn']['ID'] = id
                                            inst.paramElem['ProcParamApplyEn']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcParamApplyExt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcParamApplyExt']['ID'] = id
                                            inst.paramElem['ProcParamApplyExt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcParamApplyOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcParamApplyOp']['ID'] = id
                                            inst.paramElem['ProcParamApplyOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ProcParamApplyInt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ProcParamApplyInt']['ID'] = id
                                            inst.paramElem['ProcParamApplyInt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ConfigParamApplyEn":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ConfigParamApplyEn']['ID'] = id
                                            inst.paramElem['ConfigParamApplyEn']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ConfigParamApplyExt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ConfigParamApplyExt']['ID'] = id
                                            inst.paramElem['ConfigParamApplyExt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ConfigParamApplyOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ConfigParamApplyOp']['ID'] = id
                                            inst.paramElem['ConfigParamApplyOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ConfigParamApplyInt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ConfigParamApplyInt']['ID'] = id
                                            inst.paramElem['ConfigParamApplyInt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ReportValueFreeze":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ReportValueFreeze']['ID'] = id
                                            inst.paramElem['ReportValueFreeze']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ApplyEn":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ApplyEn']['ID'] = id
                                            inst.paramElem['ApplyEn']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ApplyExt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ApplyExt']['ID'] = id
                                            inst.paramElem['ApplyExt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ApplyOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ApplyOp']['ID'] = id
                                            inst.paramElem['ApplyOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "ApplyInt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['ApplyInt']['ID'] = id
                                            inst.paramElem['ApplyInt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "Sync":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['Sync']['ID'] = id
                                            inst.paramElem['Sync']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "VExt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['VExt']['ID'] = id
                                            inst.paramElem['VExt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "VInt":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['VInt']['ID'] = id
                                            inst.paramElem['VInt']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "VOp":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['VOp']['ID'] = id
                                            inst.paramElem['VOp']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "VFbk":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['VFbk']['ID'] = id
                                            inst.paramElem['VFbk']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "VOut":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['VOut']['ID'] = id
                                            inst.paramElem['VOut']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "V":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['V']['ID'] = id
                                            inst.paramElem['V']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "Pos":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['Pos']['ID'] = id
                                            inst.paramElem['Pos']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "Ctrl":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['Ctrl']['ID'] = id
                                            inst.paramElem['Ctrl']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "FwdCtrl":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['FwdCtrl']['ID'] = id
                                            inst.paramElem['FwdCtrl']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "RevCtrl":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['RevCtrl']['ID'] = id
                                            inst.paramElem['RevCtrl']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "VSclMin":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['VSclMin']['ID'] = id
                                            inst.paramElem['VSclMin']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") == "VSclMax":
                                            elemNode = attrNode.findtext(f"{NAMESPACE}Value")
                                            id = gchild.findtext(f".//{NAMESPACE}ExternalInterface[@ID='{elemNode}']/{NAMESPACE}Attribute[@Name='Identifier']/{NAMESPACE}Value")
                                            inst.paramElem['VSclMax']['ID'] = id
                                            inst.paramElem['VSclMax']['Default'] = attrNode.findtext(f"{NAMESPACE}DefaultValue")
                                        elif attrNode.get("Name") in ("VMin", "VMax", "VUnit"):
                                            _read_limit(attrNode, inst, interfaces_by_id, warn)

                                    # Resolve all modeled data channels uniformly.
                                    # This also supplies StringView.Text and preserves
                                    # the Access metadata of the linked OPC UA item.
                                    _resolve_param_interfaces(
                                        instNode, inst, interfaces_by_id
                                    )

                                    # add instance to mtp
                                    mtp.addInstance(inst)
                            elif node.get("Name") == "SourceList" or node.get("Name") == "Sources":
                                # parse url
                                mtp.addUrl(url=node.findtext(f".//*[@Name='Endpoint']/{NAMESPACE}Value"))
                                # parse namespace
                                mtp.ns = node.findtext(f".//*[@Name='Namespace']/{NAMESPACE}Value")

            elif child.tag == f"{NAMESPACE}InstanceHierarchy" and child.get("Name") == "HMI":
                # parse HMI Information for HC10/HC2040
                children = child.findall(".//*[@RefBaseSystemUnitPath='MTPHMISUCLib/Picture']")
                if len(children) == 1:
                    # HC2040
                    # create HMI instance
                    hmi = HMI()
                    # set type to RI because HC2040 doesn't support services
                    hmi.type = "RI"
                    # set width, height and hierarchy level
                    for gchild in children[0]:
                        if gchild.tag == f"{NAMESPACE}Attribute":
                            # width
                            if gchild.get("Name") == "Width":
                                hmi.width = _dimension(gchild)
                            # height
                            elif gchild.get("Name") == "Height":
                                hmi.height = _dimension(gchild)
                            # hierarchy level
                            elif gchild.get("Name") == "HierarchyLevel":
                                if gchild.findtext(f"{NAMESPACE}Value") is not None:
                                    hmi.hierarchy = gchild.findtext(f"{NAMESPACE}Value")
                                elif gchild.findtext(f"{NAMESPACE}DefaultValue") is not None:
                                    hmi.hierarchy = gchild.findtext(f"{NAMESPACE}DefaultValue")
                        elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/VisualObject":
                            # add visual objects
                            visObj = VisualObject()
                            visObj.name = gchild.get("Name")
                            # width
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}Value") is not None:
                                visObj.width = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}DefaultValue") is not None:
                                visObj.width = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}DefaultValue")
                            # height
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}Value") is not None:
                                visObj.height = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}DefaultValue") is not None:
                                visObj.height = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}DefaultValue")
                            # x coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                visObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                visObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                visObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                visObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            # z index
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                                visObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                                visObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")
                            # rotation
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}Value") is not None:
                                visObj.rotation = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}DefaultValue") is not None:
                                visObj.rotation = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}DefaultValue")
                            # eClass Version
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}Value") is not None:
                                visObj.eClassVer = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}DefaultValue") is not None:
                                visObj.eClassVer = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}DefaultValue")
                            # eClass Classification Class
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}Value") is not None:
                                visObj.eClassClass = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}DefaultValue") is not None:
                                visObj.eClassClass = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}DefaultValue")
                            # eClass IRDI
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}Value") is not None:
                                visObj.eClassIRDI = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}DefaultValue") is not None:
                                visObj.eClassIRDI = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}DefaultValue")
                            # refId
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}Value") is not None:
                                visObj.refId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}DefaultValue") is not None:
                                visObj.refId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}DefaultValue")
                            # refInstance
                            visObj.refInst = mtp.getInstance(instId=visObj.refId)

                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")

                                visObj.ports.append(port)
                            hmi.visuals.append(visObj)
                        elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Junction":
                            # add junction objects
                            junc = Junction()
                            junc.name = gchild.get("Name")
                            # x coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                junc.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                junc.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                junc.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                junc.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")

                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                
                                junc.ports.append(port)
                            hmi.juncts.append(junc)
                        elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Termination/Sink":
                            # add sink objects
                            sinkObj = Sink()
                            sinkObj.name = gchild.get("Name")
                            # x coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                sinkObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                sinkObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                sinkObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                sinkObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            # term ID
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value") is not None:
                                sinkObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue") is not None:
                                sinkObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue")
                            
                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                
                                sinkObj.ports.append(port)
                            hmi.sinks.append(sinkObj)
                        elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Termination/Source":
                            # add source objects
                            sourceObj = Source()
                            sourceObj.name = gchild.get("Name")
                            # x coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                sourceObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                sourceObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                sourceObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                sourceObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            # term ID
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value") is not None:
                                sourceObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue") is not None:
                                sourceObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue")
                            
                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                
                                sourceObj.ports.append(port)
                            hmi.srcs.append(sourceObj)
                        elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/Pipe":
                            # add pipe objects
                            pipeObj = Pipe()
                            pipeObj.name = gchild.get("Name")
                            # directed flag
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}Value") is not None:
                                pipeObj.direct = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}DefaultValue") is not None:
                                pipeObj.direct = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}DefaultValue")
                            # edge path
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                                pipeObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                                pipeObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                            
                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                
                                pipeObj.ports.append(port)
                            hmi.pipes.append(pipeObj)
                        elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/FunctionLine":
                            # add function line objects
                            functlinObj = Line()
                            functlinObj.type = "Function Line"
                            functlinObj.name = gchild.get("Name")
                            # edge path
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                                functlinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                                functlinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                            
                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/LogicalPort']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                
                                functlinObj.ports.append(port)
                            hmi.lines.append(functlinObj)
                        elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/MeasurementLine":
                            # add measurement line objects
                            measLinObj = Line()
                            measLinObj.type = "Measurement Line"
                            measLinObj.name = gchild.get("Name")
                            # edge path
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                                measLinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                                measLinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                            
                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/MeasurementPoint']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                
                                measLinObj.ports.append(port)
                            hmi.lines.append(measLinObj)
                        elif gchild.tag == f"{NAMESPACE}InternalLink":
                            # side A
                            sideA = gchild.get("RefPartnerSideA")
                            # side B
                            sideB = gchild.get("RefPartnerSideB")
                            hmi.links.append((sideA, sideB))

                    mtp.hmis.append(hmi)
                else:
                    # HC10
                    for hminode in children:
                        # create hmi instance
                        hmi = HMI()
                        if hminode.get("Name") == "Services":
                            # set type to service
                            hmi.type = "Service"
                            for gchild in hminode:
                                if gchild.tag == f"{NAMESPACE}Attribute":
                                    if gchild.get("Name") == "Width":
                                        hmi.width = _dimension(gchild)
                                    elif gchild.get("Name") == "Height":
                                        hmi.height = _dimension(gchild)
                                    elif gchild.get("Name") == "HierarchyLevel":
                                        if gchild.findtext(f"{NAMESPACE}Value") is not None:
                                            hmi.hierarchy = gchild.findtext(f"{NAMESPACE}Value")
                                        elif gchild.findtext(f"{NAMESPACE}DefaultValue") is not None:
                                            hmi.hierarchy = gchild.findtext(f"{NAMESPACE}DefaultValue")
                                elif gchild.tag == f"{NAMESPACE}InternalElement":
                                    # add visual object
                                    visObj = VisualObject()
                                    visObj.name = gchild.get("Name")
                                    visObj.refId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}Value")
                                    visObj.refInst = mtp.getInstance(visObj.refId)
                                    visObj.width = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}Value")
                                    visObj.height = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}Value")
                                    visObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                    visObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                    visObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                                    visObj.rotation = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}Value")
                                    visObj.eClassVer = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}Value")
                                    visObj.eClassClass = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}Value")
                                    visObj.eClassIRDI = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}Value")
                                    hmi.visuals.append(visObj)

                            mtp.hmis.append(hmi)
                        elif hminode.get("Name") == "RI_Fliessbild":
                            # set type to ri
                            hmi.type = "RI"
                            for gchild in hminode:
                                if gchild.tag == f"{NAMESPACE}Attribute":
                                    if gchild.get("Name") == "Width":
                                        hmi.width = _dimension(gchild)
                                    elif gchild.get("Name") == "Height":
                                        hmi.height = _dimension(gchild)
                                    elif gchild.get("Name") == "HierarchyLevel":
                                        if gchild.findtext(f"{NAMESPACE}Value") is not None:
                                            hmi.hierarchy = gchild.findtext(f"{NAMESPACE}Value")
                                        elif gchild.findtext(f"{NAMESPACE}DefaultValue") is not None:
                                            hmi.hierarchy = gchild.findtext(f"{NAMESPACE}DefaultValue")
                                elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Termination/Sink":
                                    # add sink objects
                                    sinkObj = Sink()
                                    sinkObj.name = gchild.get("Name")
                                    # x coordinate
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                        sinkObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                        sinkObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                    # y coordinate
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                        sinkObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                        sinkObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                    # term ID
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value") is not None:
                                        sinkObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue") is not None:
                                        sinkObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue")
                                    
                                    # find nodes that have port information
                                    portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                                    for pn in portNodes:
                                        # create port
                                        port = Port()
                                        port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                        port.name = pn.get("Name")
                                        # x coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                        # y coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                        
                                        sinkObj.ports.append(port)
                                    hmi.sinks.append(sinkObj)
                                elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Junction":
                                    # add junction objects
                                    junc = Junction()
                                    junc.name = gchild.get("Name")
                                    # x coordinate
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                        junc.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                        junc.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                    # y coordinate
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                        junc.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                        junc.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")

                                    # find nodes that have port information
                                    portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                                    for pn in portNodes:
                                        # create port
                                        port = Port()
                                        port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                        port.name = pn.get("Name")
                                        # x coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                        # y coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                        
                                        junc.ports.append(port)
                                    hmi.juncts.append(junc)
                                elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/MeasurementLine":
                                    # add measurement line objects
                                    measLinObj = Line()
                                    measLinObj.type = "Measurement Line"
                                    measLinObj.name = gchild.get("Name")
                                    # edge path
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                                        measLinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                                        measLinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                                    
                                    # find nodes that have port information
                                    portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/MeasurementPoint']")
                                    for pn in portNodes:
                                        # create port
                                        port = Port()
                                        port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                        port.name = pn.get("Name")
                                        # x coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                        # y coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                        
                                        measLinObj.ports.append(port)
                                    hmi.lines.append(measLinObj)
                                elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/FunctionLine":
                                    # add function line objects
                                    functlinObj = Line()
                                    functlinObj.type = "Function Line"
                                    functlinObj.name = gchild.get("Name")
                                    # edge path
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                                        functlinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                                        functlinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                                    
                                    # find nodes that have port information
                                    portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/LogicalPort']")
                                    for pn in portNodes:
                                        # create port
                                        port = Port()
                                        port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                        port.name = pn.get("Name")
                                        # x coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                        # y coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                        
                                        functlinObj.ports.append(port)
                                    hmi.lines.append(functlinObj)
                                elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/Pipe":
                                    # add pipe objects
                                    pipeObj = Pipe()
                                    pipeObj.name = gchild.get("Name")
                                    # directed flag
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}Value") is not None:
                                        pipeObj.direct = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}DefaultValue") is not None:
                                        pipeObj.direct = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}DefaultValue")
                                    # edge path
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                                        pipeObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                                        pipeObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                                    
                                    # find nodes that have port information
                                    portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                                    for pn in portNodes:
                                        # create port
                                        port = Port()
                                        port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                        port.name = pn.get("Name")
                                        # x coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                        # y coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                        
                                        pipeObj.ports.append(port)
                                    hmi.pipes.append(pipeObj)
                                elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/VisualObject":
                                    # add visual objects
                                    visObj = VisualObject()
                                    visObj.name = gchild.get("Name")
                                    # width
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}Value") is not None:
                                        visObj.width = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.width = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}DefaultValue")
                                    # height
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}Value") is not None:
                                        visObj.height = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.height = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}DefaultValue")
                                    # x coordinate
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                        visObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                    # y coordinate
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                        visObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                    # z index
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                                        visObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")
                                    # rotation
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}Value") is not None:
                                        visObj.rotation = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.rotation = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}DefaultValue")
                                    # eClass Version
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}Value") is not None:
                                        visObj.eClassVer = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.eClassVer = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}DefaultValue")
                                    # eClass Classification Class
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}Value") is not None:
                                        visObj.eClassClass = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.eClassClass = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}DefaultValue")
                                    # eClass IRDI
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}Value") is not None:
                                        visObj.eClassIRDI = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.eClassIRDI = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}DefaultValue")
                                    # refId
                                    if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}Value") is not None:
                                        visObj.refId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}Value")
                                    elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}DefaultValue") is not None:
                                        visObj.refId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}DefaultValue")
                                    # refInstance
                                    visObj.refInst = mtp.getInstance(instId=visObj.refId)
                                    
                                    # find nodes that have port information
                                    portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                                    for pn in portNodes:
                                        # create port
                                        port = Port()
                                        port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                        port.name = pn.get("Name")
                                        # x coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                            port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                        # y coordinate
                                        if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                        elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                            port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                        
                                        visObj.ports.append(port)
                                    hmi.visuals.append(visObj)
                                elif gchild.tag == f"{NAMESPACE}InternalLink":
                                    sideA = gchild.get("RefPartnerSideA")
                                    sideB = gchild.get("RefPartnerSideB")
                                    hmi.links.append((sideA, sideB))

                            mtp.hmis.append(hmi)
            elif child.tag == f"{NAMESPACE}InstanceHierarchy" and child.get("Name") == "Pictures":
                # parse HMI Information for HC30
                hminode = child.find(f".//*[@RefBaseSystemUnitPath='MTPHMISUCLib/Picture'][@Name='{mtp.name}']")
                if hminode is None:
                    picture_nodes = child.findall(f".//*[@RefBaseSystemUnitPath='MTPHMISUCLib/Picture']")
                    hminode = next(
                        (node for node in picture_nodes if node.find(f"{NAMESPACE}InternalElement") is not None),
                        None,
                    )
                if hminode is None:
                    if logger is not None:
                        logger(f"No HMI picture found in {file}")
                    continue
                # create hmi
                hmi = HMI()
                # set type to RI because HC30 doesn't support services
                hmi.type = "RI"
                for gchild in hminode:
                    if gchild.tag == f"{NAMESPACE}Attribute":
                        if gchild.get("Name") == "Width":
                            hmi.width = _dimension(gchild)
                        elif gchild.get("Name") == "Height":
                            hmi.height = _dimension(gchild)
                        elif gchild.get("Name") == "HierarchyLevel":
                            if gchild.findtext(f"{NAMESPACE}Value") is not None:
                                hmi.hierarchy = gchild.findtext(f"{NAMESPACE}Value")
                            elif gchild.findtext(f"{NAMESPACE}DefaultValue") is not None:
                                hmi.hierarchy = gchild.findtext(f"{NAMESPACE}DefaultValue")
                    elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/MeasurementLine":
                        # add measurement line objects
                        measLinObj = Line()
                        measLinObj.type = "Measurement Line"
                        measLinObj.name = gchild.get("Name")
                        # edge path
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                            measLinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                            measLinObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                        # z index
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                            measLinObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                            measLinObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")
                        
                        # find nodes that have port information
                        portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/MeasurementPoint']")
                        for pn in portNodes:
                            # create port
                            port = Port()
                            port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                            port.name = pn.get("Name")
                            # x coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            
                            measLinObj.ports.append(port)
                        hmi.lines.append(measLinObj)
                    elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/Connection/Pipe":
                        # add pipe objects
                        pipeObj = Pipe()
                        pipeObj.name = gchild.get("Name")
                        # directed flag
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}Value") is not None:
                            pipeObj.direct = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}DefaultValue") is not None:
                            pipeObj.direct = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Directed']/{NAMESPACE}DefaultValue")
                        # edge path
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value") is not None:
                            pipeObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue") is not None:
                            pipeObj.ep = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Edgepath']/{NAMESPACE}DefaultValue")
                        # z Index
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                            pipeObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                            pipeObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")
                        
                        # find nodes that have port information
                        portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                        for pn in portNodes:
                            # create port
                            port = Port()
                            port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                            port.name = pn.get("Name")
                            # x coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            
                            pipeObj.ports.append(port)
                        hmi.pipes.append(pipeObj)
                    elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/VisualObject":
                        # add visual objects
                        visObj = VisualObject()
                        visObj.name = gchild.get("Name")
                        # width
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}Value") is not None:
                            visObj.width = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}DefaultValue") is not None:
                            visObj.width = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Width']/{NAMESPACE}DefaultValue")
                        # height
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}Value") is not None:
                            visObj.height = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}DefaultValue") is not None:
                            visObj.height = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Height']/{NAMESPACE}DefaultValue")
                        # x coordinate
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                            visObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                            visObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                        # y coordinate
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                            visObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                            visObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                        # z index
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                            visObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                            visObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")
                        # rotation
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}Value") is not None:
                            visObj.rotation = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}DefaultValue") is not None:
                            visObj.rotation = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Rotation']/{NAMESPACE}DefaultValue")
                        # eClass Version
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}Value") is not None:
                            visObj.eClassVer = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}DefaultValue") is not None:
                            visObj.eClassVer = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassVersion']/{NAMESPACE}DefaultValue")
                        # eClass Classification Class
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}Value") is not None:
                            visObj.eClassClass = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}DefaultValue") is not None:
                            visObj.eClassClass = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassClassificationClass']/{NAMESPACE}DefaultValue")
                        # eClass IRDI
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}Value") is not None:
                            visObj.eClassIRDI = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}DefaultValue") is not None:
                            visObj.eClassIRDI = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='eClassIRDI']/{NAMESPACE}DefaultValue")
                        # refId
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}Value") is not None:
                            visObj.refId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}DefaultValue") is not None:
                            visObj.refId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='RefID']/{NAMESPACE}DefaultValue")
                        # refInstance
                        visObj.refInst = mtp.getInstance(instId=visObj.refId)

                        # find nodes that have port information
                        portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                        for pn in portNodes:
                            # create port
                            port = Port()
                            port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                            port.name = pn.get("Name")
                            # x coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")

                            visObj.ports.append(port)
                        hmi.visuals.append(visObj)
                    elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Termination/Source":
                        # add source objects
                        sourceObj = Source()
                        sourceObj.name = gchild.get("Name")
                        # x coordinate
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                            sourceObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                            sourceObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                        # y coordinate
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                            sourceObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                            sourceObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                        # z index
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                            sourceObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                            sourceObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")
                        # term ID
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value") is not None:
                            sourceObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue") is not None:
                            sourceObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue")
                        
                        # find nodes that have port information
                        portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                        for pn in portNodes:
                            # create port
                            port = Port()
                            port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                            port.name = pn.get("Name")
                            # x coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            
                            sourceObj.ports.append(port)
                        hmi.srcs.append(sourceObj)
                    elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Termination/Sink":
                        # add sink objects
                        sinkObj = Sink()
                        sinkObj.name = gchild.get("Name")
                        # x coordinate
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                            sinkObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                            sinkObj.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                        # y coordinate
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                            sinkObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                            sinkObj.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                        # z index
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                            sinkObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                            sinkObj.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")
                        # term ID
                        if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value") is not None:
                            sinkObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}Value")
                        elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue") is not None:
                            sinkObj.termId = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='TermID']/{NAMESPACE}DefaultValue")
                        
                        # find nodes that have port information
                        portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                        for pn in portNodes:
                            # create port
                            port = Port()
                            port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                            port.name = pn.get("Name")
                            # x coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            
                            sinkObj.ports.append(port)
                        hmi.sinks.append(sinkObj)
                    elif gchild.tag == f"{NAMESPACE}InternalElement" and gchild.get("RefBaseSystemUnitPath") == "MTPHMISUCLib/TopologyObject/Junction":
                            # add junction objects
                            junc = Junction()
                            junc.name = gchild.get("Name")
                            # x coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                junc.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                junc.x = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                            # y coordinate
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                junc.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                junc.y = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                            # z index
                            if gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value") is not None:
                                junc.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}Value")
                            elif gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue") is not None:
                                junc.zindex = gchild.findtext(f".//{NAMESPACE}Attribute[@Name='ZIndex']/{NAMESPACE}DefaultValue")

                            # find nodes that have port information
                            portNodes = gchild.findall(f".//{NAMESPACE}InternalElement[@RefBaseSystemUnitPath='MTPHMISUCLib/PortObject/Nozzle']")
                            for pn in portNodes:
                                # create port
                                port = Port()
                                port.connectId = pn.find(f".//{NAMESPACE}ExternalInterface[@Name='Connector']").get("ID")
                                port.name = pn.get("Name")
                                # x coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue") is not None:
                                    port.x = pn.findtext(f".//{NAMESPACE}Attribute[@Name='X']/{NAMESPACE}DefaultValue")
                                # y coordinate
                                if pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}Value")
                                elif pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue") is not None:
                                    port.y = pn.findtext(f".//{NAMESPACE}Attribute[@Name='Y']/{NAMESPACE}DefaultValue")
                                
                                junc.ports.append(port)
                            hmi.juncts.append(junc)

                mtp.hmis.append(hmi)
        if not any(i.name and (i.id or i.refid) for i in mtp.insts):
            raise ValueError(f"No usable MTP communication instances in {file}")
        _read_services(root, mtp, health_refs, warn)
        config_ids = {p.id for service in mtp.servs for p in service.config_params}
        for i in mtp.insts:
            if not (i.id in config_ids or mtp.hasParameter(i.id) or mtp.hasProcedure(i.id)
                    or mtp.hasService(i.id) or i.name == "PeaInforamtionLabel"):
                mtp.sensacts.append(i)
        mtps.append(mtp)

    validate_selection(mtps)
    return mtps
