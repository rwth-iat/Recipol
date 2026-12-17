"""MTP and standalone AML must reach the same model and execution plan."""

import json
from zipfile import ZIP_STORED, ZIP_DEFLATED, ZipFile
from xml.etree.ElementTree import ParseError

import pytest
from defusedxml.common import DTDForbidden

from synthetic_data import Signal, package_parts, uid, write_module, write_package, write_recipe
from src.backend import control, mtp_package
from src.backend.mtp_parser import getMtps
from src.backend.opcua_recording import OpcUaRecordingManager


@pytest.fixture
def aml(tmp_path):
    return write_module(tmp_path, "Topaz", [("Orbit", 5, True, [Signal("Velocity")])])


@pytest.mark.parametrize("target", ["/Manifest.aml", "/manifest.aml", "data/Core.aml"])
@pytest.mark.parametrize("compression", [ZIP_STORED, ZIP_DEFLATED])
def test_root_relationship_and_same_model(tmp_path, aml, target, compression):
    parts = package_parts(aml, target)
    parts["auxiliary.aml"] = b"<unrelated/>"
    package = write_package(aml, parts=parts, compression=compression)
    package = package.rename(package.with_suffix(".Mtp"))
    aml = aml.rename(aml.with_suffix(".AML"))
    recipe = write_recipe(tmp_path, [("Rotate", "Orbit", "Step Rotate is Completed")])

    def inspect(path):
        plan, (pea,) = control.build_execution_procedure([recipe], [path])
        assert pea.source_file == str(path)
        assert plan[2]["inst"] is pea.getProcedure(uid("Orbit"))
        manager = OpcUaRecordingManager(procedure=plan, recipe_files=[recipe], logger=None,
                                        output_path=tmp_path / "out.csv")
        signals, steps = manager._build_signal_catalog()
        assert steps == 1
        assert [s.node_address for s in signals] == ["Bench.Velocity.V"]
        data = vars(pea).copy()
        del data["source_file"]
        return json.dumps(data, default=vars, sort_keys=True), signals

    assert inspect(aml) == inspect(package)


def test_override_takes_precedence(aml):
    parts = package_parts(aml)
    key = "[Content_Types].xml"
    parts[key] = parts[key].replace("model/vnd.automationml+xml", "application/xml").replace(
        "</Types>", '<Override PartName="/Manifest.aml" ContentType="model/vnd.automationml+xml"/></Types>'
    )
    assert getMtps([write_package(aml, parts=parts)])[0].name == "Topaz"


@pytest.mark.parametrize("part", ["_rels/.rels", "[Content_Types].xml", "Manifest.aml"])
def test_missing_parts(aml, part):
    parts = package_parts(aml)
    del parts[part]
    with pytest.raises(ValueError, match="Missing MTP part"):
        getMtps([write_package(aml, parts=parts)])


@pytest.mark.parametrize("target", [
    "https://example.invalid/x.aml", "//example.invalid/x.aml", "../Manifest.aml",
    "/sub/../Manifest.aml", r"C:\Manifest.aml", "sub%2FManifest.aml",
    "%2e%2e/Manifest.aml", "./Manifest.aml", "/Manifest.aml?other", "/Manifest.aml#frag",
    "/manifest.aml", "", "/other.xml",
])
def test_invalid_target_cannot_fall_back_to_existing_manifest(aml, target):
    parts = package_parts(aml)
    parts["_rels/.rels"] = parts["_rels/.rels"].replace("/Manifest.aml", target)
    with pytest.raises(ValueError):
        getMtps([write_package(aml, parts=parts)])


@pytest.mark.parametrize("part,original,replacement", [
    ("_rels/.rels", "RootDocument", "AnyContent"),
    ("_rels/.rels", 'Id="root"', 'Id="root" TargetMode="External"'),
    ("_rels/.rels", 'Id="root"', ""),
    ("_rels/.rels", "</Relationships>",
     '<Relationship Type="http://schemas.automationml.org/container/relationship/RootDocument" '
     'Id="other" Target="/Manifest.aml"/></Relationships>'),
    ("[Content_Types].xml", "model/vnd.automationml+xml", "application/pdf"),
    ("[Content_Types].xml", "</Types>",
     '<Override PartName="/Manifest.aml" ContentType="text/plain"/></Types>'),
    ("[Content_Types].xml", "relationships+xml", "other"),
])
def test_inconsistent_metadata(aml, part, original, replacement):
    parts = package_parts(aml)
    parts[part] = parts[part].replace(original, replacement)
    with pytest.raises(ValueError):
        getMtps([write_package(aml, parts=parts)])


@pytest.mark.parametrize("key", ["_rels/.rels", "[Content_Types].xml", "Manifest.aml"])
def test_malformed_xml(aml, key):
    parts = package_parts(aml)
    parts[key] = b"<unfinished>"
    with pytest.raises(ParseError):
        getMtps([write_package(aml, parts=parts)])


@pytest.mark.parametrize("xml,error", [
    (b"<CAEXFile/>", ValueError),
    (b'<CAEXFile xmlns="http://www.dke.de/CAEX"><InstanceHierarchy Name="ModuleTypePackage">'
     b'<InternalElement Name="Shell"/></InstanceHierarchy></CAEXFile>', ValueError),
    (b'<!DOCTYPE test SYSTEM "https://example.invalid/test"><test/>', DTDForbidden),
])
def test_invalid_document(aml, xml, error):
    aml.write_bytes(xml)
    for path in (aml, write_package(aml)):
        with pytest.raises(error):
            getMtps([path])


@pytest.mark.parametrize("extra", ["../rogue", "manifest.aml", "Manifest.aml", "_rels/.rels"])
def test_unsafe_or_duplicate_member(aml, extra):
    parts = package_parts(aml)
    if extra in parts:
        path = write_package(aml)
        with pytest.warns(UserWarning, match="Duplicate name"), ZipFile(path, "a") as z:
            z.writestr(extra, parts[extra])
    else:
        parts[extra] = b"x"
        path = write_package(aml, parts=parts)
    with pytest.raises(ValueError):
        getMtps([path])


@pytest.mark.parametrize("limit", ["_MAX_PACKAGE", "_MAX_METADATA", "_MAX_MANIFEST"])
def test_size_guards(aml, limit, monkeypatch):
    monkeypatch.setattr(mtp_package, limit, 32)
    with pytest.raises(ValueError, match="too large"):
        getMtps([write_package(aml)])


def test_encrypted_flag(aml):
    package = write_package(aml)
    data = bytearray(package.read_bytes())
    # General purpose bit 0 of the first central directory entry.
    data[data.index(b"PK\x01\x02") + 8] |= 1
    package.write_bytes(data)
    with pytest.raises(ValueError, match="Encrypted"):
        getMtps([package])


def test_missing_file_bad_extension_and_corrupt_zip(tmp_path):
    path = tmp_path / "broken.mtp"
    with pytest.raises(FileNotFoundError):
        getMtps([path])
    path.write_bytes(b"broken")
    with pytest.raises(ValueError, match="Unreadable"):
        getMtps([path])
    with pytest.raises(ValueError, match="Unsupported"):
        getMtps([path.rename(tmp_path / "module.txt")])


@pytest.mark.parametrize("same_module", [False, True])
def test_conflicting_module_or_procedure_cannot_run(tmp_path, aml, same_module):
    other = write_module(tmp_path, "Jade", [("Twirl" if same_module else "Orbit", 7, True, [])])
    if same_module:
        other.write_bytes(other.read_bytes().replace(uid("module/Jade").encode(), uid("module/Topaz").encode()))
    with pytest.raises(ValueError, match="Duplicate module" if same_module else "Duplicate procedure"):
        control.build_execution_procedure([], [aml, write_package(other)])
