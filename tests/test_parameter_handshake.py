"""Single writer, deterministic PEA clock shared with the service command tests."""

from dataclasses import replace

import pytest

from test_service_handshake import URL, plant
from src.backend import control, opcua_sessions as opc


@pytest.fixture
def bench(plant, monkeypatch):
    for setting in ("MODE_TIMEOUT", "COMMAND_ACK_TIMEOUT", "COMMAND_ENABLE_TIMEOUT", "STATE_TIMEOUT"):
        monkeypatch.setattr(opc, setting, 1)
    plant.step_data = plant.step()
    plant.parameter = plant.step_data["params"][0].parameter
    return plant


def set_flags(bench, **kwargs):
    bench.values.update({"duration." + k: v for k, v in kwargs.items()})


def writes(bench):
    return [(k.split(".")[-1], v) for k, v, *_ in bench.writes if k.startswith("duration.")]


@pytest.mark.parametrize("initial", ["ready", "operator", "internal", "sync", "logic"])
def test_mode_and_source(bench, initial):
    if initial in ("operator", "sync", "logic"):
        set_flags(bench, StateAutAct=False, StateOpAct=True, Sync=initial == "sync",
                  StateChannel=initial == "logic")
        bench.schedule(.15, **{"duration.StateAutAct": True, "duration.StateOpAct": False,
                               "duration.StateAutOp": False})
    if initial != "ready":
        set_flags(bench, SrcExtAct=False, SrcIntAct=True, SrcChannel=initial == "logic")
        bench.schedule(.35, **{"duration.SrcIntAct": False, "duration.SrcExtAct": True,
                               "duration.SrcExtOp": False})
    control._start_step(bench.step_data)
    expected = [("StateAutOp", True)] if initial == "operator" else []
    if initial not in ("ready", "logic"):
        expected.append(("SrcExtOp", True))
    assert writes(bench) == expected + [("VExt", 15), ("ApplyExt", True)]
    for key, _, t, _ in bench.writes:
        if key == "duration.SrcExtOp" and initial != "internal":
            assert t >= .15
        if key == "duration.VExt" and initial != "ready":
            assert t >= .35
    assert bench.commands == [("CommandExt", 4)]


def test_operator_parameter(bench):
    bench.schedule(.1, **{"duration.StateOpAct": True, "duration.StateAutAct": False,
                          "duration.StateOpOp": False})
    control.changeParameterValue(URL, "op", 2, bench.service, bench.parameter, 7)
    assert writes(bench) == [("StateOpOp", True), ("VOp", 7), ("ApplyOp", True)]
    assert bench.values["duration.VOut"] == 7


@pytest.mark.parametrize("initial, match", [
    ({"StateAutAct": False, "Sync": True}, "parameter mode"),
    ({"StateAutAct": False}, "StateAutOp acknowledgement"),
    ({"SrcExtAct": False}, "SrcExtOp acknowledgement"),
    ({"SrcExtAct": False, "SrcChannel": True}, "SrcExtAct"),
    ({"StateOffAct": True, "StateChannel": True}, "parameter mode"),
    ({"SrcIntAct": True, "SrcChannel": True}, "SrcExtAct"),
    ({"Sync": 1}, "invalid Boolean"),
    ({"ApplyExt": True}, "free ApplyExt"),
    ({"ApplyEn": False}, "ApplyEn"),
])
def test_unconfirmed_preconditions(bench, initial, match):
    set_flags(bench, **initial)
    with pytest.raises((ValueError, TimeoutError), match=match):
        control._start_step(bench.step_data)
    assert not bench.commands
    assert not any(key in ("Sync", "ApplyExt") for key, _ in writes(bench))


@pytest.mark.parametrize("key, field, invalid", [
    ("Sync", "ID", None), ("VReq", "ID", " "), ("VOut", "Access", 2),
    ("ApplyExt", "Access", 2), ("VExt", "Access", 1), ("VExt", "ID", "duration.VOut"),
    ("SrcExtOp", "Access", 1), ("SrcChannel", "ID", None),
])
def test_invalid_channels(bench, key, field, invalid):
    if key.startswith("Src"):
        set_flags(bench, SrcExtAct=False)
    bench.parameter.paramElem[key][field] = invalid
    with pytest.raises(ValueError, match=key):
        control._start_step(bench.step_data)
    assert not bench.commands and not writes(bench)


@pytest.mark.parametrize("change", ["ApplyEn", "StateAutAct", "SrcExtAct", "Sync", "ApplyExt"])
def test_preconditions_withdrawn_before_apply(bench, change, monkeypatch):
    def read(*args, **kwargs):
        result = bench.read(*args, **kwargs)
        if args[2] == "duration.ApplyEn":
            bench.values["duration." + change] = change in ("Sync", "ApplyExt")
        return result

    monkeypatch.setattr(opc, "read", read)
    with pytest.raises(RuntimeError, match="withdrawn|changed"):
        control._start_step(bench.step_data)
    assert writes(bench) == [("VExt", 15)]
    assert not bench.commands


def test_delayed_free_enable_ack_and_effect(bench):
    set_flags(bench, ApplyExt=True, ApplyEn=False)
    bench.schedule(.1, **{"duration.ApplyExt": False})
    bench.schedule(.3, **{"duration.ApplyEn": True})

    def delayed(prefix, key, value):
        bench.schedule(.2, **{"duration.ApplyExt": False, "duration.VReq": value})
        bench.schedule(.4, **{"duration.VOut": value})

    bench.apply = delayed
    control._start_step(bench.step_data)
    times = {key: t for key, _, t, _ in bench.writes}
    assert times["duration.VExt"] >= .1
    assert times["duration.ApplyExt"] >= .3
    assert times["CommandExt"] >= .7
    assert writes(bench) == [("VExt", 15), ("ApplyExt", True)]


@pytest.mark.parametrize("ack, requested, output", [
    (False, 15, 15), (True, 0, 0), (True, 15, 0), (True, 0, 15),
    (True, 15, 14), (True, 15, True), (True, None, 15), (True, 15, float("nan")),
])
def test_ack_is_not_effect(bench, ack, requested, output):
    def apply(prefix, key, target):
        set_flags(bench, ApplyExt=not ack, VReq=requested, VOut=output)

    bench.apply = apply
    with pytest.raises((TimeoutError, ValueError), match="VReq|VOut|acknowledgement"):
        control._start_step(bench.step_data)
    assert writes(bench) == [("VExt", 15), ("ApplyExt", True)]
    assert not bench.commands


def test_equal_previous_value_still_requires_ack(bench):
    set_flags(bench, VOut=15, VReq=15)
    bench.apply = lambda *_: bench.schedule(.2, **{"duration.ApplyExt": False})
    control._start_step(bench.step_data)
    assert bench.now >= .2
    assert writes(bench) == [("VExt", 15), ("ApplyExt", True)]


def test_previous_cycle_cannot_confirm_new_value(bench):
    def apply(prefix, key, target):
        set_flags(bench, ApplyExt=False, VReq=target, VOut=15)

    bench.apply = apply
    with pytest.raises(TimeoutError, match="VOut"):
        control.main(bench.double(), [bench.module])
    assert bench.cycles == [2]
    assert bench.commands == [("CommandExt", 4), ("CommandExt", 2)]


@pytest.mark.parametrize("point", ["SrcExtOp", "VExt", "ApplyExt"])
def test_uncertain_write_not_retried(bench, monkeypatch, point):
    if point == "SrcExtOp":
        set_flags(bench, SrcExtAct=False)

    def write(*args, **kwargs):
        bench.write(*args, **kwargs)
        if args[2] == "duration." + point:
            raise ConnectionError("lost response")

    monkeypatch.setattr(opc, "write", write)
    with pytest.raises(ConnectionError, match="lost response"):
        control._start_step(bench.step_data)
    assert sum(k == point for k, _ in writes(bench)) == 1
    assert not bench.commands


@pytest.mark.parametrize("lower, upper, unit, error", [
    (0, 15, 1007, None), (16, 20, 1007, "VMin"), (0, 14, 1007, "VMax"),
    (False, 15, 1007, "VMin"), (0, 15, 1006, "VUnit"), (0, 15, 9999, "VUnit"),
    (0, 15, True, "VUnit"), (0, 15, 1007, "access"),
])
def test_dynamic_metadata(bench, lower, upper, unit, error):
    for key in ("VMin", "VMax", "VUnit"):
        bench.parameter.paramElem[key]["ID"] = "duration." + key
    if error == "access":
        bench.parameter.paramElem["VMin"]["Access"] = 2
    set_flags(bench, VMin=lower, VMax=upper, VUnit=unit)
    assignment, = bench.step_data["params"]
    bench.step_data["params"] = [replace(assignment, unit="Sekunde")]
    if error:
        with pytest.raises(ValueError, match=error):
            control._start_step(bench.step_data)
        assert not writes(bench) and not bench.commands
    else:
        control._start_step(bench.step_data)
        assert bench.commands == [("CommandExt", 4)]


def test_unreadable_live_only_unit_blocks_start(bench):
    bench.parameter.paramElem["VUnit"].update(ID="duration.VUnit", Access=2)
    assignment, = bench.step_data["params"]
    bench.step_data["params"] = [replace(assignment, unit="Sekunde")]
    with pytest.raises(ValueError, match="VUnit unavailable"):
        control._start_step(bench.step_data)
    assert not writes(bench) and not bench.commands


def test_same_label_changed_live_unit_blocks_start(bench):
    bench.parameter.unitval = 1007
    bench.parameter.paramElem["VUnit"]["ID"] = "duration.VUnit"
    set_flags(bench, VUnit=1054)
    assignment, = bench.step_data["params"]
    bench.step_data["params"] = [replace(assignment, unit="Sekunde")]
    with pytest.raises(ValueError, match="1007.*1054"):
        control._start_step(bench.step_data)
    assert not writes(bench) and not bench.commands


def test_recheck_limits_after_enable_wait(bench):
    bench.parameter.paramElem["VMax"]["ID"] = "duration.VMax"
    set_flags(bench, VMax=15, ApplyEn=False)
    bench.schedule(.1, **{"duration.VMax": 14, "duration.ApplyEn": True})
    with pytest.raises(ValueError, match="VMax"):
        control._start_step(bench.step_data)
    assert writes(bench) == [("VExt", 15)]
    assert not bench.commands


def test_recheck_parameters_after_start_interlock(bench):
    bench.values["CommandEn"] = 0
    bench.schedule(.2, CommandEn=4, **{"duration.VOut": 14})
    with pytest.raises(RuntimeError, match="before Start"):
        control._start_step(bench.step_data)
    assert not bench.commands


@pytest.mark.parametrize("delay", [.15, None])
def test_staged_value_publication(bench, monkeypatch, delay):
    bench.parameter.paramElem["VExt"]["Access"] = 3

    def read(*args, **kwargs):
        if args[2] == "duration.VExt" and (delay is None or bench.now < delay):
            return 0
        return bench.read(*args, **kwargs)

    monkeypatch.setattr(opc, "read", read)
    if delay is None:
        with pytest.raises(TimeoutError, match="VExt readback"):
            control._start_step(bench.step_data)
        assert writes(bench) == [("VExt", 15)]
        assert not bench.commands
    else:
        control._start_step(bench.step_data)
        assert writes(bench) == [("VExt", 15), ("ApplyExt", True)]
        assert next(t for k, _, t, _ in bench.writes if k == "duration.ApplyExt") >= delay


def test_staged_value_changed_during_interlock(bench):
    bench.parameter.paramElem["VExt"]["Access"] = 3
    set_flags(bench, ApplyEn=False)
    bench.schedule(.15, **{"duration.VExt": 8, "duration.ApplyEn": True})
    with pytest.raises(RuntimeError, match="VExt changed"):
        control._start_step(bench.step_data)
    assert writes(bench) == [("VExt", 15)]
    assert not bench.commands


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), 1.2000001668930054])
def test_invalid_or_adjacent_float_cannot_confirm(bench, bad):
    bench.parameter.data_assembly_path = "AnaServParam"
    element = bench.step_data["bml"]
    element.params[0].value = "1.2"
    element.params[0].dtype = "float"
    bench.step_data["params"] = control._map_params(bench.step_data["inst"], element)

    def apply(prefix, key, target):
        set_flags(bench, ApplyExt=False, VReq=target, VOut=bad)

    bench.apply = apply
    with pytest.raises((ValueError, TimeoutError), match="VOut"):
        control._start_step(bench.step_data)
    assert not bench.commands


def test_acknowledged_source_without_effect(bench):
    set_flags(bench, SrcIntAct=True, SrcExtAct=False)
    bench.schedule(.1, **{"duration.SrcExtOp": False})
    with pytest.raises(TimeoutError, match="SrcExtAct"):
        control._start_step(bench.step_data)
    assert writes(bench) == [("SrcExtOp", True)]
    assert not bench.commands
