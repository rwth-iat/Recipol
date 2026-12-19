"""Import through real Qt widgets and the inspection worker, with no plant access."""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QGraphicsTextItem, QWidget

from synthetic_data import Signal, uid, write_module, write_package, write_recipe
from src.backend import control, sequenz


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def home(tmp_path, monkeypatch, app):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src"))
    from frontend import Home

    parent = QWidget()
    messages = []
    parent.home_page = Home.HomePage(messages.append, parent)
    monkeypatch.setattr(Home, "InfoBar", Mock())
    yield parent.home_page, Home, messages
    parent.close()
    app.processEvents()


def select(page, *names):
    page.reset_selection()
    for row in range(page.table.rowCount()):
        item = page.table.item(row, 1)
        if item and item.text() in names:
            page.table.selectRow(row)
    assert sorted(page.selected_files) == sorted(names)
    page.run_worker()
    assert page.worker.wait(5000)
    QApplication.processEvents()


def test_import_mixed_repeat_alias_and_errors(home, tmp_path, monkeypatch):
    page, ui, messages = home
    dialog = Mock()
    monkeypatch.setattr(ui.QFileDialog, "getOpenFileNames", dialog)
    paths = [tmp_path / f"Sample.{ext}" for ext in ("XML", "AmL", "mTP")]
    for path in paths:
        path.write_bytes(b"untouched")
    dialog.return_value = ([str(p) for p in paths] + ["missing.aml", "other.txt", "folder.xml"], "")
    (tmp_path / "folder.xml").mkdir()
    page.import_file()
    assert "*.mtp" in dialog.call_args.args[3]
    assert ui.InfoBar.success.call_args.kwargs["content"].startswith("3 ")
    assert ui.InfoBar.error.call_args.kwargs["content"].startswith("3 ")
    assert any("Unsupported" in msg for msg in messages)
    stored = [Path(page.artifact_dir) / p.name for p in paths]
    assert all(p.read_bytes() == b"untouched" for p in stored)

    copy = Mock(wraps=ui.shutil.copy2)
    monkeypatch.setattr(ui.shutil, "copy2", copy)
    alias = tmp_path / "alias"
    alias.mkdir()
    (alias / paths[0].name).hardlink_to(stored[0])
    repeated = [str(stored[0]), os.path.relpath(stored[1]),
                os.path.join("artifacts", "..", "artifacts", paths[2].name),
                str(alias / paths[0].name)]
    if os.name == "nt":
        repeated.append(str(stored[0]).swapcase())
    dialog.return_value = (repeated, "")
    page.import_file()
    copy.assert_not_called()
    assert sum("Already in artifacts:" in m for m in messages) == len(repeated)
    assert ui.InfoBar.success.call_args.kwargs["content"].startswith(f"{len(repeated)} ")
    assert ui.InfoBar.error.call_count == 1
    assert all(p.read_bytes() == b"untouched" for p in stored)
    assert sorted(page.table.item(i, 1).text() for i in range(page.table.rowCount())
                  if page.table.item(i, 1)) == sorted(p.name for p in paths)

    # A different file with the same basename retains the existing copy2 behavior.
    paths[0].write_bytes(b"replacement")
    dialog.return_value = ([str(paths[0])], "")
    page.import_file()
    copy.assert_called_once()
    assert stored[0].read_bytes() == b"replacement"


def test_invalid_file_does_not_hide_later_success_or_enable_execution(home):
    page, _, messages = home
    folder = Path(page.artifact_dir)
    (folder / "Bad.mtp").write_bytes(b"bad")
    aml = write_module(folder, "Mint", [("Roll", 7, True, [])])
    package = write_package(aml)
    page.scan_artifact_dir()
    select(page, "Bad.mtp", package.name)
    assert [p.name for p in page.worker.mtp_results] == ["Mint"]
    assert page.worker.failed_files == [str(folder / "Bad.mtp")]
    assert not page.last_mtp_files
    select(page, aml.name, package.name)
    assert not page.worker.mtp_results and not page.last_mtp_files
    assert any("Duplicate module ID" in msg for msg in messages)


@pytest.mark.parametrize("description,label", [
    ("  Kept  ", "  Kept  "), (None, "S2"), ("", "S2"), ("   ", "S2"),
])
def test_package_inspection_and_step_labels(home, description, label, capsys):
    from frontend.MTPViewer import MTPViewer
    from frontend.SFCMonitor import SFCMonitor

    page, _, _ = home
    folder = Path(page.artifact_dir)
    aml = write_module(
        folder, "Mint", [("Roll", 7, True, [
            Signal("Length", "ProcedureParameter", "VOut", limits=(("VUnit", 1058),))])],
        config=[("Gain", "AnaServParam", {"VReq": 0, "VMin": 0, "VMax": "7.5", "VUnit": 1006}),
                ("Bias", "DIntServParam", {"VMin": None, "VMax": None, "VUnit": None})],
    )
    package = write_package(aml).rename(folder / "Module.MTP")
    recipe = write_recipe(folder, [(description, "Roll", f"Step {label.strip()} is Completed")],
                          [(1, "Mint/Length", "17", "minute")])
    page.scan_artifact_dir()
    viewer = MTPViewer(page.window())
    monitor = SFCMonitor(parent=page.window())
    page.data_ready_signal.connect(viewer.update_data)
    page.sfc_ready_signal.connect(monitor.update_data)
    select(page, package.name, recipe.name)
    assert page.last_run_has_aml
    assert monitor._get_selected_files() == ([str(package)], [str(recipe)])
    assert monitor.execute_button.isEnabled()
    assert viewer.combo_box.currentText() == "Mint"
    svc = viewer.tree_widget.topLevelItem(0)
    assert svc.childCount() == 3
    gain, bias, proc = [svc.child(i) for i in range(3)]
    assert [gain.text(i) for i in range(7)] == [
        "GainLink", uid("Mint/config/Gain"), "ConfigurationParameter", "0", "0.0", "7.5", "Minute"]
    assert not gain.flags() & Qt.ItemFlag.ItemIsEditable
    assert [bias.text(i) for i in range(3, 7)] == [""] * 4
    assert proc.text(2) == "Procedure"
    assert proc.child(0).text(0) == "Length"
    assert proc.child(0).text(2) == "ProcedureParameter"

    assert monitor.sfc_rows[2]["name"] == label
    assert monitor.sfc_rows[2]["procedure"] == "Roll"
    assert any(item.toPlainText().startswith(label.strip() + "\nProc: Roll")
               for item in monitor.scene.items() if isinstance(item, QGraphicsTextItem))
    plan, (pea,) = control.build_execution_procedure([recipe], [package])
    step = plan[2]
    assert step["bml"].getId() == "001:" + uid("Roll")
    assert step["inst"] is pea.getProcedure(uid("Roll"))
    assert [(p.id, v) for p, v in step["params"]] == [(uid("Mint/Length"), "17")]
    sequenz.drawSequenceDiagram(step, plan)
    assert label.strip() in capsys.readouterr().out
