from synthetic_data import catalog_files, uid

from src.backend.control import build_execution_procedure
from src.backend.opcua_recording import (
    OpcUaRecordingManager,
    _recipe_metadata,
)


def test_recipe_selects_only_its_executable_procedure_signals(tmp_path):
    recipe, mtp_files = catalog_files(tmp_path, extended=True)
    recipe_files = [recipe]
    procedure, mtps = build_execution_procedure(
        recipe_files=recipe_files,
        mtp_files=mtp_files,
    )
    executable_steps = [
        step
        for step in procedure
        if isinstance(step, dict)
        and step.get("mtp") is not None
        and step.get("inst") is not None
    ]

    assert len(mtps) == 3
    assert len(executable_steps) == 6
    assert len({id(step["mtp"]) for step in executable_steps}) == 3
    assert {step["mtp"].name for step in executable_steps} == {
        "Lumen",
        "Opal",
        "Kite",
    }
    assert sum(len(step["inst"].params) for step in executable_steps) == 34

    manager = OpcUaRecordingManager(
        procedure=procedure,
        recipe_files=recipe_files,
        logger=lambda _message: None,
        output_path=tmp_path / "lastRecord.csv",
    )

    signals, executable_step_count = manager._build_signal_catalog()

    assert executable_step_count == 6
    assert len(signals) == 30
    manager.signals = signals
    assert len(manager._history_header()) == 32
    assert len({signal.key for signal in signals}) == 30
    assert [signal.signal_id for signal in signals] == [
        f"S{index:03d}" for index in range(1, 31)
    ]
    assert len({signal.column_name for signal in signals}) == 30
    assert {signal.module_name for signal in signals} == {
        "Lumen",
        "Opal",
        "Kite",
    }
    assert {(signal.signal_type, signal.channel) for signal in signals} == {
        ("ProcessValueOut", "V"),
        ("ProcessValueOut", "Text"),
        ("ProcedureParameter", "VOut"),
        ("ProcessValueIn", "V"),
    }
    assert all(signal.access in {"1", "3"} for signal in signals)

    allowed_nodes = set()
    for step in executable_steps:
        mtp = step["mtp"]
        for parameter in step["inst"].params:
            parameter_type = parameter.parameter_type
            if parameter_type == "ProcessValueOut":
                text = parameter.paramElem["Text"]
                channel = "Text" if text["ID"] else "V"
            elif parameter_type == "ProcedureParameter":
                channel = "VOut"
            elif parameter_type == "ProcessValueIn":
                channel = "V"
            else:
                continue

            descriptor = parameter.paramElem[channel]
            if descriptor["ID"] and str(descriptor["Access"]) in {"1", "3"}:
                allowed_nodes.add((mtp.url, mtp.ns, descriptor["ID"]))

    assert {signal.key for signal in signals} == allowed_nodes

    assert [step["inst"].name for step in executable_steps] == [
        "Prime", "Polish", "Dry", "Sort", "Pack", "Ship"
    ]
    assert [step["inst"].procId for step in executable_steps] == [7, 8, 7, 7, 8, 9]
    assert not {"Unselected", "Blind"} & {s.signal_name for s in signals}
    note = next(s for s in signals if s.signal_name == "RunNote")
    assert note.step_ids == {"001", "002"}
    assert note.procedure_ids == {uid("Prime"), uid("Polish")}
    assert next(s for s in signals if s.signal_name == "Quality").step_ids == {"004", "005", "006"}
    assert {s.module_name for s in signals if s.node_address == "Bench.Probe.V"} == {"Opal", "Kite"}
    assert {s.namespace for s in signals} == {"urn:example:Lumen", "urn:example:Opal", "urn:example:Kite"}

    assert _recipe_metadata(recipe_files) == {
        "recipe_id": "TrialIndigo",
        "recipe_version": "3.7",
        "product_id": "IndigoSample",
    }


def test_compact_recipe_catalog_contains_runtime_signals_and_recipe_parameters(
    tmp_path,
):
    recipe, mtp_files = catalog_files(tmp_path)
    recipe_files = [recipe]
    procedure, mtps = build_execution_procedure(
        recipe_files=recipe_files,
        mtp_files=mtp_files,
    )
    manager = OpcUaRecordingManager(
        procedure=procedure,
        recipe_files=recipe_files,
        logger=lambda _message: None,
        output_path=tmp_path / "lastRecord.csv",
    )

    signals, executable_step_count = manager._build_signal_catalog()
    manager.signals = signals
    parameters = manager._build_procedure_parameters()

    assert len(mtps) == 2
    assert executable_step_count == 3
    assert len(signals) == 26
    assert len(manager._history_header()) == 28
    assert [signal.signal_id for signal in signals] == [
        f"S{index:03d}" for index in range(1, 27)
    ]
    assert len(parameters) == 6
    assert {parameter.step_id for parameter in parameters} == {"001", "002", "003"}
    assert all(parameter.procedure_id for parameter in parameters)
    assert all(parameter.procedure_number for parameter in parameters)

    set_temperature = next(
        parameter
        for parameter in parameters
        if parameter.parameter_name == "AirTarget"
    )
    assert set_temperature.step_id == "003"
    assert set_temperature.module_name == "Opal"
    assert set_temperature.configured_value == "37"
    assert set_temperature.unit == "degC"
    assert all(
        parameter.parameter_name != "Unassigned"
        for parameter in parameters
    )

    assert any(s.signal_name == "Unassigned" for s in signals)
    temperature_signal = next(
        signal for signal in signals if signal.signal_name == "Probe"
    )
    assert temperature_signal.step_ids == {"003"}
    assert temperature_signal.procedure_ids == {
        uid("Dry")
    }
