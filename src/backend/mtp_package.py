"""Read the AML root of an MTP 1.x OPC package without extracting files."""

import re
from urllib.parse import unquote
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from defusedxml.ElementTree import fromstring

_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_ROOT_TYPE = "http://schemas.automationml.org/container/relationship/RootDocument"
_AML_MIME = "model/vnd.automationml+xml"
_RELS_MIME = "application/vnd.openxmlformats-package.relationships+xml"
_MAX_PACKAGE = 64 * 1024 * 1024
_MAX_MANIFEST = 32 * 1024 * 1024
_MAX_METADATA = 1024 * 1024


def _part_name(name):
    """Check internal URI segments, retaining the actual spelling for ZIP lookup."""
    decoded = unquote(name, errors="strict")
    if (re.search(r"%(?![0-9a-fA-F]{2})", name)
            or decoded.count("/") != name.count("/")
            or re.search(r"[:\\?#%\x00-\x1f]", decoded)
            or any(part in ("", ".", "..") for part in decoded.split("/"))):
        raise ValueError(f"Invalid MTP part path: {name!r}")
    return name


def _read_xml(package, name, limit):
    try:
        info = package.getinfo(name)
    except KeyError as exc:
        raise ValueError(f"Missing MTP part: {name}") from exc
    if info.flag_bits & 1 or info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise ValueError(f"Encrypted or unsupported MTP part: {name}")
    if info.file_size > limit:
        raise ValueError(f"MTP part too large: {name}")
    with package.open(info) as stream:
        data = stream.read(limit + 1)
    if len(data) != info.file_size:
        raise ValueError(f"Invalid MTP part size: {name}")
    return fromstring(data, forbid_dtd=True)


def _root_document(relationships):
    if relationships.tag != _REL + "Relationships":
        raise ValueError("Invalid MTP relationships document")
    ids = set()
    targets = []
    for rel in relationships:
        rid = rel.get("Id", "").strip()
        if rel.tag != _REL + "Relationship" or not rid or rid in ids:
            raise ValueError("Invalid or duplicate MTP relationship")
        ids.add(rid)
        if rel.get("Type") == _ROOT_TYPE:
            if rel.get("TargetMode", "Internal") != "Internal":
                raise ValueError("MTP RootDocument must be internal")
            targets.append(_part_name(rel.get("Target", "").removeprefix("/")))
    if len(targets) != 1 or not targets[0].lower().endswith(".aml"):
        raise ValueError("Expected exactly one AML RootDocument relationship")
    return targets[0]


def _check_types(types, manifest):
    if types.tag != _CT + "Types":
        raise ValueError("Invalid MTP content types document")
    defaults, overrides = {}, {}
    for entry in types:
        if entry.tag == _CT + "Default":
            mapping, key = defaults, entry.get("Extension", "").lower()
        elif entry.tag == _CT + "Override" and entry.get("PartName", "").startswith("/"):
            mapping, key = overrides, _part_name(entry.get("PartName")[1:])
        else:
            raise ValueError("Invalid MTP content type entry")
        if not key or key in mapping:
            raise ValueError(f"Invalid or duplicate MTP content type: {key}")
        mapping[key] = entry.get("ContentType", "").lower()
    for name, mime in ((manifest, _AML_MIME), ("_rels/.rels", _RELS_MIME)):
        if overrides.get(name, defaults.get(name.rsplit(".", 1)[1].lower())) != mime:
            raise ValueError(f"Missing or inconsistent content type for {name}")


def read_mtp_root(path):
    if path.stat().st_size > _MAX_PACKAGE:
        raise ValueError("MTP package too large")
    try:
        with ZipFile(path) as package:
            names = set()
            for info in package.infolist():
                name = _part_name(info.orig_filename.removesuffix("/")).casefold()
                if name in names:
                    raise ValueError(f"Duplicate MTP part: {info.filename}")
                names.add(name)
            manifest = _root_document(_read_xml(package, "_rels/.rels", _MAX_METADATA))
            _check_types(_read_xml(package, "[Content_Types].xml", _MAX_METADATA), manifest)
            return _read_xml(package, manifest, _MAX_MANIFEST)
    except (BadZipFile, ZlibError, RuntimeError, EOFError) as exc:
        raise ValueError(f"Unreadable MTP package {path}: {exc}") from exc
