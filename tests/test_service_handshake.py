"""A single-writer PEA driven by a deterministic monotonic test clock."""

from types import SimpleNamespace

import pytest

from synthetic_data import PARAM_FLAGS, Signal, write_module, write_package, write_recipe
from src.backend import control
from src.backend import opcua_sessions as opc
from src.backend.b2mmlparser import Element, Parameter
from src.backend.mtp_models import Instance


URL = "opc.tcp://127.0.0.1:4841"
OTHER = "opc.tcp://127.0.0.1:49114/"
IDLE, STARTING, EXECUTE, COMPLETED, RESETTING = 16, 8, 64, 131072, 32768
CHANNELS = (
    "StateAutOp StateOpOp StateAutAct StateOpAct SrcExtOp SrcExtAct StateCur CommandEn "
    "CommandExt CommandOp ProcedureExt ProcedureOp ProcedureReq ProcedureCur"
).split()


class Plant:
    def __init__(self):
        self.now = 0.0
        self.events = []
        self.writes = []
        self.history = []
        self.cycles = []
        self.ack = 0.1
        self.reset = (0.4, 0.1)
        self.start = 0.15
        self.starting_duration = 0.01
        self.duration = 0.7
        self.enable_delay = 0.0
        self.request_delay = 0.0
        self.current = None
        self.values = dict.fromkeys(CHANNELS, 0)
        self.add_parameter("duration")
        self.add_parameter("Bench.Turns")
        self.values.update(StateAutAct=True, SrcExtAct=True, StateOpAct=False,
                           ProcedureReq=2, ProcedureCur=2, StateCur=IDLE, CommandEn=4)
        self.service = SimpleNamespace(name="Mixer", paramElem={k: {"ID": k} for k in CHANNELS})
        self.module = SimpleNamespace(name="Sim", ns="urn:test", url=URL,
                                      getService=lambda _: self.service)
        self.effects = {8: 4, 16: 2048, 32: 64, 64: 32, 128: 64, 256: 512, 1024: COMPLETED}

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds
        assert self.now < 500, "unbounded wait in test"
        self.process()

    def schedule(self, delay, **changes):
        if delay is not None:
            self.events.append((self.now + delay, changes))

    def process(self):
        for event in sorted(self.events.copy(), key=lambda e: e[0]):
            when, changes = event
            if when > self.now:
                break
            self.events.remove(event)
            self.values.update(changes)
            if "StateCur" in changes:
                self.history.append(changes["StateCur"])
                if changes["StateCur"] == EXECUTE:
                    self.cycles.append(self.values["ProcedureCur"])

    def add_parameter(self, prefix, initial=0):
        state = dict.fromkeys(PARAM_FLAGS, False)
        state.update(StateAutAct=True, SrcExtAct=True, ApplyEn=True, VOut=initial, VReq=initial)
        self.values.update({prefix + "." + k: v for k, v in state.items()})

    def read(self, opcurl, nsIndex, nodeAddress, context=None, *, expected_type=None):
        assert (opcurl, nsIndex) == (URL, 2)
        self.process()
        return self.values[nodeAddress]

    def write(self, opcurl, nsIndex, nodeAddress, value, *, expected_type=None):
        assert (opcurl, nsIndex) == (URL, 2)
        self.process()
        self.writes.append((nodeAddress, value, self.now, self.values["StateCur"]))
        self.values[nodeAddress] = value
        if nodeAddress.endswith((".ApplyExt", ".ApplyOp")):
            prefix, key = nodeAddress.rsplit(".", 1)
            target = self.values[prefix + (".VExt" if key == "ApplyExt" else ".VOp")]
            self.apply(prefix, key, target)
        if nodeAddress in ("ProcedureExt", "ProcedureOp"):
            self.schedule(self.request_delay, ProcedureReq=value)
        if nodeAddress not in ("CommandExt", "CommandOp"):
            return
        self.schedule(self.ack, **{nodeAddress: 0})
        if not self.values["CommandEn"] & value:
            return  # PEA can acknowledge a discarded command.
        self.values["CommandEn"] = 0
        if value == 2:
            delay, duration = self.reset
            self.schedule(delay, StateCur=RESETTING)
            self.schedule(delay + duration, StateCur=IDLE)
            self.schedule(delay + duration + self.enable_delay, CommandEn=4)
        elif value in (4, 512):
            if self.start is None:
                return
            proc = self.values["ProcedureReq"] if self.current is None else self.current
            self.schedule(self.start, StateCur=STARTING, ProcedureCur=proc)
            self.schedule(self.start + self.starting_duration, StateCur=EXECUTE, CommandEn=8 | 1024)
            self.schedule(self.start + self.duration, StateCur=COMPLETED, CommandEn=2)
        else:
            self.schedule(0.2, StateCur=self.effects[value], CommandEn=2)

    def apply(self, prefix, key, target):
        self.schedule(0, **{prefix + "." + key: False, prefix + ".VOut": target,
                            prefix + ".VReq": target})

    @property
    def commands(self):
        return [(node, value) for node, value, *_ in self.writes if node.startswith("Command")]

    def step(self, name="Mix", procedure=2, duration=15):
        elem = Element("Step", name)
        elem.setName(name)
        inst = SimpleNamespace(id="procedure", procId=procedure, serviceId="mix", compl=True)
        param = Instance("Duration", "duration")
        param.parameter_type = "ProcedureParameter"
        param.data_assembly_path = "DIntServParam"
        for key in [*PARAM_FLAGS, "VExt", "VOp", "VReq", "VOut"]:
            param.paramElem[key]["ID"] = "duration." + key
        inst.params = [param]
        elem.addParameter(Parameter(param.id, str(duration), "integer", ""))
        return {"bml": elem, "mtp": self.module, "inst": inst,
                "params": control._map_params(inst, elem)}

    def transition(self, name="Mix"):
        elem = Element("Transition", "condition")
        elem.cond = f"Step {name} is Completed"
        return elem, self.module

    def double(self, second=2):
        return [self.step(), self.transition(), self.step("Again", second, 5),
                self.transition("Again")]


@pytest.fixture
def plant(monkeypatch):
    sim = Plant()
    monkeypatch.setattr(control, "time", sim)
    monkeypatch.setattr(control.seq, "drawSequenceDiagram", lambda *_: None)
    monkeypatch.setattr(opc, "namespace", lambda *_: 2)
    monkeypatch.setattr(opc, "read", sim.read)
    monkeypatch.setattr(opc, "write", sim.write)
    monkeypatch.setattr(opc, "PROCESS_TIMEOUT", 10)
    return sim


def test_packaged_module_with_descriptionless_step_and_service_setting(tmp_path, plant):
    module = write_module(
        tmp_path, "Arc", [("Spin", 2, True, [Signal("Turns", "ProcedureParameter", "VOut")])],
        endpoint=URL, channels=CHANNELS,
        config=[("Offset", "DIntServParam", {"VExt": 8, "ApplyExt": None, "StateAutOp": None})],
    )
    recipe = write_recipe(tmp_path, [(None, "Spin", "Step S2 is Completed")],
                          [(1, "Arc/Turns", "13", "count"), (1, "Arc/Offset", "77", "count")])
    with pytest.raises(ValueError, match="expected one ProcedureParameter"):
        control.run_from_files([write_package(module)], [recipe])
    assert not plant.writes
    recipe = write_recipe(tmp_path, [(None, "Spin", "Step S2 is Completed")],
                          [(1, "Arc/Turns", "13", "count")])
    control.run_from_files([write_package(module)], [recipe])
    assert plant.cycles == [2]
    assert plant.history == [STARTING, EXECUTE, COMPLETED, RESETTING, IDLE]
    assert plant.commands == [("CommandExt", 4), ("CommandExt", 2)]
    assert plant.values["Bench.Turns.VExt"] == 13
    assert plant.values["Bench.Turns.VOut"] == 13
    assert plant.values["Bench.Turns.ApplyExt"] is False
    assert not any(node.startswith("Config.") for node, *_ in plant.writes)


def test_unresolved_step_reference_stops_execution(tmp_path, plant):
    module = write_module(tmp_path, "Arc", [("Spin", 2, True, [])], endpoint=URL, channels=CHANNELS)
    recipe = write_recipe(tmp_path, [(None, "Spin", "Step Missing is Completed"),
                                     ("Later", "Spin", "True")])
    with pytest.raises(ValueError, match="unique started step 'Missing'"):
        control.run_from_files([write_package(module)], [recipe])
    assert plant.cycles == [2]


@pytest.mark.parametrize("reset", [(0.01, 0.039), (0.4, 0.1)])
@pytest.mark.parametrize("second", [2, 3])
def test_two_independent_cycles(plant, reset, second):
    # TC-08-08/09. Parameter changes belong to the next Idle, never Resetting.
    plant.reset = reset
    plant.enable_delay = 0.15
    plant.request_delay = 0.08
    control.main(plant.double(second), [plant.module])
    assert plant.cycles == [2, second]
    assert plant.history == [STARTING, EXECUTE, COMPLETED, RESETTING, IDLE] * 2
    assert plant.commands == [("CommandExt", 4), ("CommandExt", 2)] * 2
    assert [(v, s) for n, v, _, s in plant.writes if n == "duration.VExt"] == [
        (15, IDLE), (5, IDLE)
    ]
    assert [(v, s) for n, v, _, s in plant.writes if n == "ProcedureExt"] == [
        (2, IDLE), (second, IDLE)
    ]


def test_old_completed_is_not_a_new_cycle(plant):
    # TC-08-12/13. Acknowledged but ignored start, same procedure as last run.
    plant.values.update(StateCur=COMPLETED, CommandEn=2)
    plant.reset = (1.0, 0.1)
    plant.start = None
    with pytest.raises(TimeoutError, match="Start"):
        control.main(plant.double(), [plant.module])
    assert plant.commands == [("CommandExt", 2), ("CommandExt", 4)]
    assert plant.cycles == []


def test_no_silent_fallthrough_while_resetting(plant):
    # TC-08-10
    plant.values.update(StateCur=RESETTING, CommandEn=0)
    plant.schedule(0.3, StateCur=IDLE, CommandEn=4)
    control._start_step(plant.step())
    assert plant.cycles == [2]
    assert all(t >= 0.3 for n, _, t, _ in plant.writes if n.startswith("duration"))


def test_previous_completion_cannot_finish_recipe(plant):
    plant.values.update(StateCur=COMPLETED, CommandEn=2)
    plant.reset = (1.0, 0.1)
    plant.start = None
    with pytest.raises(TimeoutError, match="Start"):
        control.main([plant.step(), plant.transition()], [plant.module])
    assert plant.cycles == []


@pytest.mark.parametrize("mode,channel", [("aut", "CommandExt"), ("op", "CommandOp")])
@pytest.mark.parametrize("name,code,initial,target", [
    ("reset", 2, COMPLETED, IDLE), ("start", 4, IDLE, EXECUTE),
    ("stop", 8, EXECUTE, 4), ("hold", 16, EXECUTE, 2048),
    ("unhold", 32, 2048, EXECUTE), ("pause", 64, EXECUTE, 32),
    ("resume", 128, 32, EXECUTE), ("abort", 256, EXECUTE, 512),
    ("restart", 512, EXECUTE, EXECUTE), ("complete", 1024, EXECUTE, COMPLETED),
])
def test_command(plant, mode, channel, name, code, initial, target):
    # TC-08-01/02/05/07. Pending word, enable, receipt and effect are independent.
    plant.values.update(StateCur=initial, StateAutAct=mode == "aut", StateOpAct=mode == "op")
    plant.values[channel] = 8
    plant.values["CommandEn"] = 256 if code != 256 else 8
    plant.schedule(0.2, **{channel: 0})
    plant.schedule(0.4, CommandEn=256 | 8 | code)
    plant.ack = 0.3
    if code == 512:
        plant.starting_duration = 0.12
    getattr(control, name + "Service")(URL, mode, 2, plant.service)
    assert plant.commands == [(channel, code)]
    assert plant.writes[0][2] >= 0.4
    assert plant.values[channel] == 0
    assert plant.values["StateCur"] == target


@pytest.mark.parametrize("bad", [None, False, "4", 4.0, -1, 2**32 + 4, 5])
def test_invalid_enable(plant, bad):
    # TC-08-04
    plant.values["CommandEn"] = bad
    with pytest.raises(ValueError, match="CommandEn"):
        control._start_step(plant.step())
    assert not plant.commands


@pytest.mark.parametrize("channel", ["StateCur", "CommandEn", "CommandExt", "SrcExtAct",
                                     "StateAutAct", "StateOpAct", "ProcedureReq", "ProcedureCur"])
def test_missing_channel(plant, channel):
    del plant.service.paramElem[channel]
    with pytest.raises(ValueError, match=channel):
        control._start_step(plant.step())
    assert not plant.commands


@pytest.mark.parametrize("channel,value", [
    ("CommandEn", 8), ("CommandExt", 4), ("StateCur", RESETTING),
    ("StateAutAct", False), ("SrcExtAct", False), ("StateOpAct", True),
])
def test_permanent_block(plant, channel, value):
    # TC-08-03/07/11/16
    plant.values[channel] = value
    with pytest.raises(TimeoutError):
        control.main(plant.double(), [plant.module])
    assert not plant.commands


def test_missing_ack_even_after_service_completed(plant):
    # TC-08-06
    plant.ack = None
    with pytest.raises(TimeoutError, match="acknowledg"):
        control.main(plant.double(), [plant.module])
    assert plant.commands == [("CommandExt", 4)]
    assert plant.cycles == [2]


def test_short_service(plant):
    # TC-08-14. Neither transient state is visible after the acknowledgement.
    plant.start = 0
    plant.duration = 0.02
    control.main(plant.double(), [plant.module])
    assert plant.cycles == [2, 2]


@pytest.mark.parametrize("state", [4, 512, 8, 64, 32, 0, 80, True])
def test_wrong_entry_state(plant, state):
    # TC-08-15
    plant.values["StateCur"] = state
    with pytest.raises((RuntimeError, ValueError)):
        control.main(plant.double(), [plant.module])
    assert not plant.commands
    assert not any(n.startswith(("Procedure", "duration.")) for n, *_ in plant.writes)


@pytest.mark.parametrize("before", [True, False])
def test_wrong_procedure(plant, before):
    # TC-08-17
    if before:
        plant.request_delay = None
        plant.values["ProcedureReq"] = 1
    else:
        plant.current = 1
    with pytest.raises((TimeoutError, RuntimeError), match="ProcedureReq|ProcedureCur"):
        control.main(plant.double(), [plant.module])
    assert plant.commands == ([] if before else [("CommandExt", 4)])


def test_duration_is_not_state_timeout(plant, monkeypatch):
    # TC-08-22
    monkeypatch.setattr(opc, "PROCESS_TIMEOUT", None)
    plant.duration = 180.0
    control.main([plant.step(), plant.transition()], [plant.module])
    assert plant.now > 180.0


@pytest.mark.parametrize("code", [0, 1, 6, 2048, True, 4.0, "4"])
def test_invalid_command_never_reaches_service(plant, code):
    with pytest.raises(ValueError, match="command"):
        control._command(URL, "aut", 2, plant.service, code)
    assert not plant.writes


def test_reject_alias_and_unreadable_feedback(plant):
    plant.service.paramElem["CommandEn"]["Access"] = 2
    with pytest.raises(ValueError, match="CommandEn"):
        control._start_step(plant.step())
    plant.service.paramElem["CommandEn"]["Access"] = 1
    plant.service.paramElem["ProcedureExt"]["ID"] = "CommandEn"
    with pytest.raises(ValueError, match="aliases"):
        control._start_step(plant.step())
    assert not plant.commands


def test_operator_request_and_procedure(plant):
    plant.values.update(StateAutAct=False, StateOpAct=True, SrcExtAct=False)
    control.setOperationMode(URL, "op", 2, plant.service)
    control.setProcedure(URL, "op", 2, plant.service, 3)
    assert [n for n, *_ in plant.writes] == ["StateOpOp", "ProcedureOp"]
    assert plant.values["ProcedureReq"] == 3
    assert plant.values["ProcedureCur"] == 2
    with pytest.raises(ValueError, match="mode"):
        control.startService(URL, "int", 2, plant.service)
    with pytest.raises(RuntimeError, match="mode/source"):
        control.startService(URL, "aut", 2, plant.service)
    assert not plant.commands


def test_source_request_only_after_mode_feedback(plant):
    plant.values.update(StateAutAct=False, StateOpAct=True, SrcExtAct=False)
    plant.schedule(0.2, StateAutAct=True, StateOpAct=False)
    plant.schedule(0.4, SrcExtAct=True)
    control._start_step(plant.step())
    times = {key: when for key, _, when, _ in plant.writes}
    assert times["SrcExtOp"] >= 0.2
    assert times["ProcedureExt"] >= 0.4


@pytest.mark.parametrize("change", [{"ProcedureReq": 1}, {"SrcExtAct": False}, {"StateCur": COMPLETED}])
def test_preconditions_are_rechecked_after_interlock(plant, change):
    plant.values.update(CommandEn=0)
    plant.schedule(0.2, **change)
    plant.schedule(0.4, CommandEn=4)
    with pytest.raises(RuntimeError):
        control._start_step(plant.step())
    assert not plant.commands


def test_prior_reset_is_not_repeated(plant):
    plant.values.update(CommandExt=2, StateCur=COMPLETED, CommandEn=0)
    plant.schedule(0.1, CommandExt=0)
    plant.schedule(0.3, StateCur=RESETTING)
    plant.schedule(0.4, StateCur=IDLE, CommandEn=4)
    control._start_step(plant.step())
    assert plant.commands == [("CommandExt", 4)]
    assert plant.writes[-1][2] >= 0.4


def test_do_not_replay_pending_start_or_reset(plant):
    plant.values.update(CommandExt=4)
    plant.schedule(0.1, CommandExt=0)
    with pytest.raises(RuntimeError, match="unresolved"):
        control.startService(URL, "aut", 2, plant.service)
    plant.values.update(CommandExt=2, StateCur=COMPLETED, CommandEn=2)
    plant.schedule(0.1, CommandExt=0)
    plant.schedule(0.5, StateCur=IDLE, CommandEn=4)
    control.resetService(URL, "aut", 2, plant.service)
    assert plant.values["StateCur"] == IDLE
    assert not plant.commands


def test_conflicting_internal_and_external_feedback(plant):
    plant.service.paramElem["SrcIntAct"] = {"ID": "SrcIntAct"}
    plant.values["SrcIntAct"] = True
    with pytest.raises(RuntimeError, match="contradictory"):
        control._start_step(plant.step())
    assert not plant.commands


def test_ambiguous_restart_cannot_be_proved_by_execute(plant):
    plant.values.update(StateCur=EXECUTE, CommandEn=512)
    plant.start = None
    with pytest.raises(TimeoutError, match="Restart"):
        control.restartService(URL, "aut", 2, plant.service)
    assert plant.commands == [("CommandExt", 512)]


def test_no_transition_for_unstarted_or_consumed_step(plant):
    plant.values.update(StateCur=COMPLETED, CommandEn=2)
    with pytest.raises(ValueError, match="started step"):
        control.main([plant.transition(), plant.step()], [plant.module])
    assert not plant.commands
    with pytest.raises(ValueError, match="started step"):
        control.main([plant.step(), plant.transition(), plant.transition()], [plant.module])
    assert plant.commands == [("CommandExt", 2), ("CommandExt", 4), ("CommandExt", 2)]


def test_missing_operation_is_an_execution_error(plant):
    step = plant.step()
    step["inst"] = None
    step["bml"].setRecipeElementType("Operation")
    with pytest.raises(ValueError, match="no mapped"):
        control.main([step, plant.step("Next")], [plant.module])
    assert not plant.commands


def test_stalled_completing_after_long_process(plant, monkeypatch):
    monkeypatch.setattr(opc, "PROCESS_TIMEOUT", None)
    plant.duration = 450
    plant.schedule(120, StateCur=65536)
    with pytest.raises(TimeoutError, match="Completing"):
        control.main(plant.double(), [plant.module])
    assert 180 <= plant.now < 181
    assert plant.commands == [("CommandExt", 4)]


@pytest.mark.parametrize("flag,command", [("true", 8), ("false", 1024)])
@pytest.mark.parametrize("missing_ack", [False, True])
def test_sensor_command_feedback(plant, flag, command, missing_ack):
    # TC-08-18. Use the same lexical IsSelfCompleting values as the AML parser.
    step = plant.step()
    step["inst"].compl = flag
    plant.module.getInstanceByName = lambda _: SimpleNamespace(paramElem={"V": {"ID": "level"}})
    plant.values.update(level=5)
    plant.duration = 20
    control._start_step(step)
    plant.ack = None if missing_ack else 0.35
    if missing_ack:
        with pytest.raises(TimeoutError, match="acknowledgement"):
            control._sensor_transition(plant.module, "Tank", ">=", 5, step)
        assert plant.commands == [("CommandExt", 4), ("CommandExt", command)]
    else:
        control._sensor_transition(plant.module, "Tank", ">=", 5, step)
        assert plant.commands == [("CommandExt", v) for v in (4, command, 2)]
        assert plant.writes[-1][2] >= plant.writes[-2][2] + 0.35
        assert plant.values["StateCur"] == IDLE


def sensor_recipe(tmp_path, *, timed=True, remote=False, condition="Level Gauge >= 12"):
    """Build the real execution plan. The sensor is never a service parameter."""
    sensor = Signal("Gauge", node="Gauge.Reading")
    modules = [write_module(
        tmp_path, "Arc", [("Spin", 2, timed, [])], endpoint=URL, channels=CHANNELS,
        sensors=[] if remote else [sensor],
    )]
    if remote:
        modules.append(write_module(
            tmp_path, "Echo", [], endpoint=OTHER, sensors=[sensor],
        ))
    recipe = write_recipe(tmp_path, [("Turn", "Spin", condition)])
    return recipe, modules


def simulate_sensor(monkeypatch, plant, samples, *, remote=False, blocked=0):
    """Retain the last measurement and record when and where each sample was taken."""
    reads = []
    indexes = {(URL, "urn:example:Arc"): 2, (OTHER, "urn:example:Echo"): 7}

    def read(opcurl, nsIndex, nodeAddress, context=None):
        if nodeAddress == "Gauge.Reading":
            assert (opcurl, nsIndex) == ((OTHER, 7) if remote else (URL, 2))
            value = samples[min(len(reads), len(samples) - 1)]
            reads.append((plant.now, plant.values["StateCur"], value))
            if isinstance(value, Exception):
                raise value
            return value
        value = plant.read(opcurl, nsIndex, nodeAddress)
        return value & ~blocked if nodeAddress == "CommandEn" else value

    monkeypatch.setattr(opc, "namespace", lambda url, ns: indexes[url, ns])
    monkeypatch.setattr(opc, "read", read)
    return reads


@pytest.mark.parametrize("timed,command,terminal", [(True, 8, 4), (False, 1024, COMPLETED)])
@pytest.mark.parametrize("samples", [[12], [7, 11, 13]])
@pytest.mark.parametrize("remote", [False, True])
def test_sensor_termination_from_execute(plant, tmp_path, monkeypatch, timed, command,
                                         terminal, samples, remote):
    recipe, modules = sensor_recipe(tmp_path, timed=timed, remote=remote)
    plant.duration = 100
    reads = simulate_sensor(monkeypatch, plant, samples, remote=remote)
    control.run_from_files(modules, [recipe])

    assert [(state, value) for _, state, value in reads] == [(EXECUTE, v) for v in samples]
    assert plant.commands == [("CommandExt", c) for c in (4, command, 2)]
    writes = [(t, state) for key, _, t, state in plant.writes if key == "CommandExt"]
    assert writes[1] == (reads[-1][0], EXECUTE)
    assert writes[2][1] == terminal
    assert plant.history == [STARTING, EXECUTE, terminal, RESETTING, IDLE]


def test_natural_completion_waits_for_later_sensor_reading(plant, tmp_path, monkeypatch):
    recipe, modules = sensor_recipe(tmp_path, remote=True)
    reads = simulate_sensor(monkeypatch, plant, [7, 9, 10, 12], remote=True)
    control.run_from_files(modules, [recipe])

    assert [(state, value) for _, state, value in reads] == [
        (EXECUTE, 7), (EXECUTE, 9), (COMPLETED, 10), (COMPLETED, 12)
    ]
    assert plant.commands == [("CommandExt", 4), ("CommandExt", 2)]
    assert plant.writes[-1][2:] == (reads[-1][0], COMPLETED)
    assert plant.history == [STARTING, EXECUTE, COMPLETED, RESETTING, IDLE]


def test_sensor_reached_while_completing_waits_for_completed(plant, tmp_path, monkeypatch):
    recipe, modules = sensor_recipe(tmp_path)
    plant.schedule(0.55, StateCur=65536, CommandEn=0)
    reads = simulate_sensor(monkeypatch, plant, [7, 12])
    control.run_from_files(modules, [recipe])

    assert [state for _, state, _ in reads] == [EXECUTE, 65536]
    assert plant.commands == [("CommandExt", 4), ("CommandExt", 2)]
    assert plant.writes[-1][3] == COMPLETED
    assert plant.history == [STARTING, EXECUTE, 65536, COMPLETED, RESETTING, IDLE]


@pytest.mark.parametrize("timed", [True, False])
def test_sensor_timeout_does_not_consume_completion(plant, tmp_path, monkeypatch, timed):
    recipe, modules = sensor_recipe(tmp_path, timed=timed)
    plant.duration = 0.7 if timed else 100
    reads = simulate_sensor(monkeypatch, plant, [9])
    monkeypatch.setattr(opc, "PROCESS_TIMEOUT", 2.0)
    with pytest.raises(TimeoutError, match="Gauge"):
        control.run_from_files(modules, [recipe])
    assert len(reads) == 4
    assert reads[-1][1] == (COMPLETED if timed else EXECUTE)
    assert plant.commands == [("CommandExt", 4)]
    assert plant.history == [STARTING, EXECUTE] + ([COMPLETED] if timed else [])


@pytest.mark.parametrize("sample", [
    None, "18", True, float("nan"), float("inf"), float("-inf"), ConnectionError("lost sensor"),
])
def test_bad_sensor_reading_stops_execution(plant, tmp_path, monkeypatch, sample):
    recipe, modules = sensor_recipe(tmp_path, remote=True)
    simulate_sensor(monkeypatch, plant, [7, sample], remote=True)
    expected = ConnectionError if isinstance(sample, ConnectionError) else ValueError
    with pytest.raises(expected, match="Gauge|lost sensor"):
        control.run_from_files(modules, [recipe])
    assert plant.commands == [("CommandExt", 4)]


@pytest.mark.parametrize("timed,blocked,expected", [
    (True, 8, [4]), (False, 1024, [4]), (True, 2, [4, 8]), (False, 2, [4, 1024]),
])
def test_sensor_interlock_does_not_skip_commands(plant, tmp_path, monkeypatch, timed,
                                                 blocked, expected):
    recipe, modules = sensor_recipe(tmp_path, timed=timed)
    simulate_sensor(monkeypatch, plant, [12], blocked=blocked)
    plant.duration = 100
    monkeypatch.setattr(opc, "COMMAND_ENABLE_TIMEOUT", 0.4)
    with pytest.raises(TimeoutError, match="CommandEn"):
        control.run_from_files(modules, [recipe])
    assert plant.commands == [("CommandExt", value) for value in expected]
    terminal = [4 if timed else COMPLETED] if blocked == 2 else []
    assert plant.history == [STARTING, EXECUTE] + terminal


def test_sensor_reset_requires_ack_even_after_idle(plant, tmp_path, monkeypatch):
    recipe, modules = sensor_recipe(tmp_path, timed=False)
    simulate_sensor(monkeypatch, plant, [12])
    plant.duration = 100

    def write(opcurl, nsIndex, nodeAddress, value):
        if nodeAddress == "CommandExt" and value == 2:
            plant.ack = None
        plant.write(opcurl, nsIndex, nodeAddress, value)

    monkeypatch.setattr(opc, "write", write)
    with pytest.raises(TimeoutError, match="Reset.*acknowledgement"):
        control.run_from_files(modules, [recipe])
    assert plant.commands == [("CommandExt", c) for c in (4, 1024, 2)]
    assert plant.history == [STARTING, EXECUTE, COMPLETED, RESETTING, IDLE]


@pytest.mark.parametrize("condition", [
    "Level Gauge >= 12 AND Temp Probe > 3", "True OR True", "NOT (Level Gauge >= 12)",
    "Level Gauge >= 12 and True", "True or False", "not(True)",
])
def test_compound_transition_rejected_before_first_write(plant, tmp_path, condition):
    recipe, modules = sensor_recipe(tmp_path, condition=condition)
    with pytest.raises(ValueError, match="Unsupported compound transition"):
        control.run_from_files(modules, [recipe])
    assert plant.writes == []


@pytest.mark.parametrize("threshold", ["NaN", "inf", "-inf", "unknown"])
def test_invalid_sensor_threshold_rejected_before_start(plant, tmp_path, threshold):
    recipe, modules = sensor_recipe(tmp_path, condition=f"Level Gauge >= {threshold}")
    with pytest.raises(ValueError, match="Invalid threshold.*Gauge"):
        control.run_from_files(modules, [recipe])
    assert plant.writes == []


@pytest.mark.parametrize("condition", ["Level Gauge >=", "Temp Gauge != 3"])
def test_malformed_sensor_condition_rejected_before_start(plant, tmp_path, condition):
    recipe, modules = sensor_recipe(tmp_path, condition=condition)
    with pytest.raises(ValueError, match="Invalid sensor transition"):
        control.run_from_files(modules, [recipe])
    assert plant.writes == []


def test_later_recipe_rejected_before_recording(plant, tmp_path, monkeypatch):
    from src.backend import opcua_recording

    def unexpected_recorder(**kwargs):
        pytest.fail("A rejected plan must not start recording")

    monkeypatch.setattr(opcua_recording, "OpcUaRecordingManager", unexpected_recorder)
    first, modules = sensor_recipe(tmp_path)
    first = first.rename(tmp_path / "first.xml")
    second = write_recipe(tmp_path, [("Next", "Spin", "True OR False")])
    with pytest.raises(ValueError, match="Unsupported compound transition"):
        control.run_from_files(modules, [first, second], recording_enabled=True)
    assert plant.writes == []


def test_direct_execution_prechecks_later_transitions(plant):
    plan = plant.double()
    plan[-1][0].cond = "NOT True"
    with pytest.raises(ValueError, match="Unsupported compound transition"):
        control.main(plan, [plant.module])
    assert plant.writes == []


def test_operator_substrings_in_identifiers_are_not_boolean_expressions(plant):
    label = "SENSOR_BAND_NOTICE"
    control.main(iter([plant.step(label), plant.transition(label)]), [plant.module])
    assert plant.history == [STARTING, EXECUTE, COMPLETED, RESETTING, IDLE]
