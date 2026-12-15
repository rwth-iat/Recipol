"""Issue 8, TC-08-20/21. Real OPC UA transport, delayed PEA and recorder."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

sync = pytest.importorskip("asyncua.sync")
from asyncua import ua

from src.backend import control, opcua_recording
from src.backend import opcua_sessions as opc
from src.backend.b2mmlparser import Element


def _recipe(endpoint, namespace, nodes):
    service = SimpleNamespace(name="Mixer", paramElem={k: {"ID": k} for k in nodes})
    module = SimpleNamespace(name="Sim", ns=namespace, url=endpoint, getService=lambda _: service)
    signal = SimpleNamespace(id="state", name="State", parameter_type="ProcessValueOut",
                             paramElem={"V": {"ID": "StateCur", "Access": 1}})
    procedure = SimpleNamespace(id="mix", procId=2, params=[signal], serviceId="mixer", compl=True)
    steps = []
    for name in ("First", "Second"):
        step = Element("Step", name)
        step.setName(name)
        transition = Element("Transition", "done")
        transition.cond = f"Step {name} is Completed"
        steps.extend([dict(mtp=module, inst=procedure, bml=step, params=[]), (transition, module)])
    return steps, [module]


def _simulate(nodes, failure):
    def wait_for(key):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            value = nodes[key].read_value()
            if value:
                return value
            sleep(0.01)
        raise TimeoutError(f"No {key} received")

    def publish(key, value):
        nodes[key].write_value(value, ua.VariantType.UInt32)

    cycles = []
    for _ in range(2):
        assert wait_for("ProcedureExt") == 2
        publish("ProcedureReq", 2)
        sleep(0.06)
        assert not nodes["CommandExt"].read_value()
        publish("CommandEn", 4)
        assert wait_for("CommandExt") == 4
        publish("CommandEn", 0)
        sleep(0.12)
        if failure:
            nodes["CommandExt"].write_value(ua.DataValue(
                StatusCode_=ua.StatusCode(ua.StatusCodes.BadCommunicationError)))
            return cycles
        publish("CommandExt", 0)
        sleep(0.08)
        publish("ProcedureCur", 2)
        publish("ProcedureExt", 0)
        publish("StateCur", 8)
        sleep(0.08)
        publish("StateCur", 64)
        cycles.append(nodes["ProcedureCur"].read_value())
        sleep(0.25)
        publish("StateCur", 131072)
        publish("CommandEn", 2)
        assert wait_for("CommandExt") == 2
        publish("CommandEn", 0)
        sleep(0.08)
        publish("CommandExt", 0)
        sleep(0.08)
        publish("StateCur", 32768)
        sleep(0.1)
        assert nodes["ProcedureExt"].read_value() == 0
        assert nodes["CommandExt"].read_value() == 0
        publish("ProcedureReq", 0)
        publish("StateCur", 16)
    return cycles


@pytest.mark.parametrize("failure", [False, True])
def test_service_execution_with_recording(tmp_path, monkeypatch, failure):
    server = sync.Server()
    server.set_endpoint("opc.tcp://127.0.0.1:0/")
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
    sessions = []
    internal = server.aio_obj.iserver
    create_session = internal.create_session

    def track(*args, **kwargs):
        session = create_session(*args, **kwargs)
        if session.external:
            sessions.append(session)
        return session

    monkeypatch.setattr(internal, "create_session", track)
    for setting in ("PROCESS_TIMEOUT", "MODE_TIMEOUT", "COMMAND_ENABLE_TIMEOUT", "STATE_TIMEOUT"):
        monkeypatch.setattr(opc, setting, 8)
    with server:
        endpoint = f"opc.tcp://127.0.0.1:{server.aio_obj.bserver.port}/"
        namespace = "urn:recipol:handshake"
        idx = server.register_namespace(namespace)
        nodes = {}
        for key, value in dict(StateAutOp=False, SrcExtOp=False, StateAutAct=True,
                               StateOpAct=False, SrcExtAct=True, StateCur=16, ProcedureReq=0,
                               ProcedureExt=0, ProcedureCur=0, CommandEn=0, CommandExt=0).items():
            dtype = ua.VariantType.Boolean if type(value) is bool else ua.VariantType.UInt32
            node = server.nodes.objects.add_variable(ua.NodeId(key, idx), key, value, dtype)
            if key in ("StateAutOp", "SrcExtOp", "ProcedureExt", "CommandExt"):
                node.set_writable()
            nodes[key] = node

        recipe = _recipe(endpoint, namespace, nodes)
        monkeypatch.setattr(control, "build_execution_procedure", lambda **_: recipe)
        recorder = opcua_recording.OpcUaRecordingManager
        output = tmp_path / "history.csv"

        def create_recorder(**kwargs):
            kwargs.update(output_path=output, sampling_interval_s=0.05)
            return recorder(**kwargs)

        monkeypatch.setattr(opcua_recording, "OpcUaRecordingManager", create_recorder)
        logs = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            simulation = pool.submit(_simulate, nodes, failure)
            if failure:
                with pytest.raises(ConnectionError, match="BadCommunicationError"):
                    control.run_from_files(logger=logs.append, recording_enabled=True)
                assert not any("Running step 'Second'" in line for line in logs)
            else:
                control.run_from_files(logger=logs.append, recording_enabled=True)
            assert simulation.result(timeout=10) == ([] if failure else [2, 2])

        assert len(sessions) == 2  # one recipe client, one recorder
        assert all(session.state.name == "Closed" for session in sessions)
        data = output.read_text(encoding="utf-8-sig")
        if failure:
            assert "recipe_status;failed" in data
            assert "recording_status;partial" in data
            assert "BadCommunicationError" in data
        else:
            assert "recipe_status;completed" in data
            assert "recording_status;completed" in data
            assert ";64;" in data
            assert sum("acknowledged (CommandExt=0)" in line for line in logs) == 4
