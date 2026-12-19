"""Real OPC UA transport, delayed PEA and recorder."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest

sync = pytest.importorskip("asyncua.sync")
from asyncua import ua

from synthetic_data import PARAM_FLAGS, Signal, write_module, write_package, write_recipe
from src.backend import control, opcua_recording
from src.backend import opcua_sessions as opc


def _simulate(nodes, failure, before_start=None):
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
    for cycle in range(2):
        assert wait_for("ProcedureExt") == 2
        publish("ProcedureReq", 2)
        sleep(0.06)
        assert not nodes["CommandExt"].read_value()
        publish("CommandEn", 4)
        if before_start is not None and not before_start(cycle, wait_for):
            return cycles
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

        module = write_module(
            tmp_path, "Arc", [("Spin", 2, True, [Signal("State", node="StateCur")])],
            endpoint=endpoint, namespace=namespace, channels=nodes,
        )
        recipe = write_recipe(tmp_path, [
            ("First", "Spin", "Step First is Completed"),
            ("Second", "Spin", "Step Second is Completed"),
        ])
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
                    control.run_from_files([module], [recipe], logger=logs.append, recording_enabled=True)
                assert not any("Running step 'Second'" in line for line in logs)
            else:
                control.run_from_files([module], [recipe], logger=logs.append, recording_enabled=True)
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



class ParameterServer:
    def __init__(self, server, name, spec, tmp_path, monkeypatch):
        self.nodes = {}
        self.sessions = []
        self.spec = spec
        internal = server.aio_obj.iserver
        create = internal.create_session

        def track(*args, **kwargs):
            session = create(*args, **kwargs)
            if session.external:
                self.sessions.append(session)
            return session

        monkeypatch.setattr(internal, "create_session", track)
        self.endpoint = f"opc.tcp://127.0.0.1:{server.aio_obj.bserver.port}/"
        self.namespace = "urn:example:" + name
        self.idx = server.register_namespace(self.namespace)

        def add(key, initial, dtype):
            node = server.nodes.objects.add_variable(ua.NodeId(key, self.idx), key, initial, dtype)
            if key.endswith(("Op", "Ext")):
                node.set_writable()
            self.nodes[key] = node

        service = dict(StateAutOp=False, SrcExtOp=False, StateAutAct=True, StateOpAct=False,
                       SrcExtAct=True, StateCur=16, ProcedureReq=0, ProcedureExt=0,
                       ProcedureCur=0, CommandEn=0, CommandExt=0)
        for key, value in service.items():
            add(key, value, ua.VariantType.Boolean if type(value) is bool else ua.VariantType.UInt32)
        signals = []
        for label, (assembly, dtype, initial, _) in spec.items():
            prefix = f"Bench.{label}."
            for key in PARAM_FLAGS:
                add(prefix + key, key in ("StateOpAct", "SrcIntAct"), ua.VariantType.Boolean)
            for key in ("VExt", "VReq", "VOut"):
                add(prefix + key, initial, dtype)
            signals.append(Signal(label, "ProcedureParameter", "VOut", assembly=assembly))
        self.module = write_package(write_module(
            tmp_path, name, [(name + "Run", 2, True, signals)], endpoint=self.endpoint,
            namespace=self.namespace, channels=service,
        ))

    def simulate(self, fail_last=False):
        def parameters(cycle, wait_for):
            for label, (_, dtype, _, expected) in self.spec.items():
                prefix = "Bench." + label + "."
                nodes = self.nodes
                if cycle == 0:
                    assert wait_for(prefix + "StateAutOp") is True
                    sleep(.06)
                    for key in ("StateOpAct", "StateAutOp"):
                        nodes[prefix + key].write_value(False)
                    nodes[prefix + "StateAutAct"].write_value(True)
                    assert wait_for(prefix + "SrcExtOp") is True
                    sleep(.06)
                    nodes[prefix + "SrcExtOp"].write_value(False)
                    nodes[prefix + "SrcIntAct"].write_value(False)
                    nodes[prefix + "SrcExtAct"].write_value(True)
                sleep(.08)
                assert nodes[prefix + "ApplyExt"].read_value() is False
                nodes[prefix + "ApplyEn"].write_value(True)
                assert wait_for(prefix + "ApplyExt") is True
                data = nodes[prefix + "VExt"].read_data_value().Value
                assert data.VariantType == dtype
                assert type(data.Value) is type(expected[cycle])
                assert data.Value == expected[cycle]
                nodes[prefix + "ApplyEn"].write_value(False)
                sleep(.06)
                nodes[prefix + "ApplyExt"].write_value(False)
                nodes[prefix + "VReq"].write_value(data.Value, dtype)
                sleep(.08)
                assert nodes["CommandExt"].read_value() == 0
                if fail_last and label == "Fast":
                    return False
                nodes[prefix + "VOut"].write_value(data.Value, dtype)
            return True

        return _simulate(self.nodes, False, parameters)


def _local_server():
    server = sync.Server()
    server.set_endpoint("opc.tcp://127.0.0.1:0/")
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
    return server


def _record_to(tmp_path, monkeypatch):
    recorder = opcua_recording.OpcUaRecordingManager
    output = tmp_path / "typed.csv"

    def record(**kwargs):
        return recorder(output_path=output, **kwargs)

    monkeypatch.setattr(opcua_recording, "OpcUaRecordingManager", record)
    return output


def test_typed_repeated_and_cross_module(tmp_path, monkeypatch):
    with _local_server() as first, _local_server() as second:
        left = ParameterServer(first, "Left", {
            "Count": ("DIntServParam", ua.VariantType.Int32, 0, [7, -3]),
        }, tmp_path, monkeypatch)
        right = ParameterServer(second, "Right", {
            "Level": ("AnaServParam", ua.VariantType.Float, 0.0, [1.2000000476837158, 5.5]),
            "Fast": ("BinServParam", ua.VariantType.Boolean, False, [True, False]),
        }, tmp_path, monkeypatch)
        steps = [(f"Run{i}", name + "Run", f"Step Run{i} is Completed")
                 for i, name in enumerate(["Left", "Right"] * 2, 1)]
        recipe = write_recipe(tmp_path, steps, [
            (1, "Left/Count", "7", ""), (2, "Right/Level", "1.2", "", "float"),
            (2, "Right/Fast", "true", "", "boolean"), (3, "Left/Count", "-3", ""),
            (4, "Right/Level", "5.5", "", "decimal"), (4, "Right/Fast", "false", "", "boolean"),
        ])
        output = _record_to(tmp_path, monkeypatch)
        logs = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = [pool.submit(pea.simulate) for pea in (left, right)]
            control.run_from_files([left.module, right.module], [recipe], logger=logs.append,
                                   recording_enabled=True)
            assert [run.result(timeout=10) for run in runs] == [[2, 2], [2, 2]]
        for pea in (left, right):
            assert len(pea.sessions) == 2  # one persistent control client plus recorder
            assert all(s.state.name == "Closed" for s in pea.sessions)
        assert sum("ApplyExt acknowledged" in line for line in logs) == 6
        assert sum("confirmed VReq" in line for line in logs) == 6
        assert sum("acknowledged (CommandExt=0)" in line for line in logs) == 8
        data = output.read_text(encoding="utf-8-sig")
        assert "recipe_status;completed" in data and "recording_status;completed" in data
        assert ";Level;1.2;" in data and ";Fast;false;" in data


def test_last_parameter_fails_with_recording(tmp_path, monkeypatch):
    with _local_server() as server:
        pea = ParameterServer(server, "Pair", {
            "Count": ("DIntServParam", ua.VariantType.Int32, 0, [7]),
            "Fast": ("BinServParam", ua.VariantType.Boolean, False, [True]),
        }, tmp_path, monkeypatch)
        recipe = write_recipe(tmp_path, [("One", "PairRun", "Step One is Completed")], [
            (1, "Pair/Count", "7", ""), (1, "Pair/Fast", "true", "", "boolean"),
        ])
        output = _record_to(tmp_path, monkeypatch)
        logs = []
        monkeypatch.setattr(opc, "STATE_TIMEOUT", .6)
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(pea.simulate, True)
            with pytest.raises(TimeoutError, match="Fast.*VOut"):
                control.run_from_files([pea.module], [recipe], logger=logs.append,
                                       recording_enabled=True)
            assert run.result(timeout=10) == []
        assert pea.nodes["CommandExt"].read_value() == 0
        assert pea.nodes["Bench.Count.VOut"].read_value() == 7
        assert pea.nodes["Bench.Fast.VReq"].read_value() is True
        assert pea.nodes["Bench.Fast.VOut"].read_value() is False
        assert any("Previously confirmed" in line and "Count" in line for line in logs)
        assert len(pea.sessions) == 2 and all(s.state.name == "Closed" for s in pea.sessions)
        data = output.read_text(encoding="utf-8-sig")
        assert "recipe_status;failed" in data and "recording_status;partial" in data


def test_wrong_node_type_and_bad_quality(tmp_path, monkeypatch):
    with _local_server() as server:
        pea = ParameterServer(server, "Mismatch", {
            "Level": ("AnaServParam", ua.VariantType.Int32, 0, []),
        }, tmp_path, monkeypatch)
        recipe = write_recipe(tmp_path, [("One", "MismatchRun", "True")],
                              [(1, "Mismatch/Level", "5.5", "", "float")])
        for key in ("StateAutAct", "SrcExtAct", "ApplyEn"):
            pea.nodes["Bench.Level." + key].write_value(True)
        for key in ("StateOpAct", "SrcIntAct"):
            pea.nodes["Bench.Level." + key].write_value(False)
        pea.nodes["ProcedureReq"].write_value(2, ua.VariantType.UInt32)
        with pytest.raises(ConnectionError, match="VExt.*expected Float, got Int32"):
            control.run_from_files([pea.module], [recipe])
        assert pea.nodes["Bench.Level.VExt"].read_value() == 0
        assert pea.nodes["Bench.Level.ApplyExt"].read_value() is False
        assert pea.nodes["CommandExt"].read_value() == 0
        key = "Bench.Level.VOut"
        with pytest.raises(ConnectionError, match="expected scalar Float"):
            opc.read(pea.endpoint, pea.idx, key, expected_type=ua.VariantType.Float)
        for status in (ua.StatusCodes.Uncertain, ua.StatusCodes.BadCommunicationError):
            data = ua.DataValue(ua.Variant(5, ua.VariantType.Int32), ua.StatusCode(status))
            pea.nodes[key].write_value(data)
            with pytest.raises(ConnectionError, match="quality|Uncertain|BadCommunicationError"):
                opc.read(pea.endpoint, pea.idx, key, expected_type=ua.VariantType.Int32)
        assert all(s.state.name == "Closed" for s in pea.sessions)


def test_int16_only_for_proven_small_dint_domain(tmp_path, monkeypatch):
    with _local_server() as server:
        pea = ParameterServer(server, "Short", {
            "Count": ("DIntServParam", ua.VariantType.Int16, 0, [7, 8]),
        }, tmp_path, monkeypatch)
        module, = control.mtp.getMtps(input_files=[pea.module])
        param, = module.procs[0].params
        service, = module.servs
        for key, value in (("VMin", 0), ("VMax", 60)):
            address = "Bench.Count." + key
            server.nodes.objects.add_variable(ua.NodeId(address, pea.idx), address,
                                              value, ua.VariantType.Int16)
            param.paramElem[key]["ID"] = address
        for low, high in ((None, 60), (0, 32768), (-32769, 60)):
            param.min, param.max = low, high
            with pytest.raises(ConnectionError, match="expected scalar Int32, got Int16"):
                control.changeParameterValue(pea.endpoint, "aut", pea.idx, service, param, 7)
            assert pea.nodes["Bench.Count.VExt"].read_value() == 0
        param.min, param.max = 0, 60
        server.nodes.objects.add_variable(ua.NodeId("Wide", pea.idx), "Wide", 7,
                                          ua.VariantType.Int32)
        for key in ("VExt", "VReq", "VOut", "VMin", "VMax"):
            descriptor = param.paramElem[key]
            original = descriptor["ID"]
            descriptor["ID"] = "Wide"
            with pytest.raises((ConnectionError, ValueError), match="Int16"):
                control.changeParameterValue(pea.endpoint, "aut", pea.idx, service, param, 7)
            descriptor["ID"] = original
            assert pea.nodes["Bench.Count.VExt"].read_value() == 0
            assert pea.nodes["Bench.Count.ApplyExt"].read_value() is False
        for key in ("VMin", "VMax"):
            descriptor = param.paramElem[key]
            original = descriptor["ID"]
            descriptor["ID"] = None
            with pytest.raises(ConnectionError, match="expected scalar Int32, got Int16"):
                control.changeParameterValue(pea.endpoint, "aut", pea.idx, service, param, 7)
            descriptor["ID"] = original
        for low, high in ((0.5, 60), (60, 0), (0, float("nan")), (0, float("inf"))):
            param.min, param.max = low, high
            with pytest.raises(ValueError, match="VMin|VMax"):
                control.changeParameterValue(pea.endpoint, "aut", pea.idx, service, param, 7)
        param.min, param.max = 0, 60
        for key, value in dict(StateOpAct=False, StateAutAct=True, SrcIntAct=False,
                               SrcExtAct=True, ApplyEn=True).items():
            pea.nodes["Bench.Count." + key].write_value(value)

        def acknowledge():
            deadline = monotonic() + 5
            while not pea.nodes["Bench.Count.ApplyExt"].read_value():
                assert monotonic() < deadline
                sleep(.01)
            target = pea.nodes["Bench.Count.VExt"].read_data_value().Value
            assert target.VariantType == ua.VariantType.Int16 and target.Value == 7
            for key in ("VReq", "VOut"):
                pea.nodes["Bench.Count." + key].write_value(7, ua.VariantType.Int16)
            pea.nodes["Bench.Count.ApplyExt"].write_value(False)

        with ThreadPoolExecutor(max_workers=1) as pool:
            ack = pool.submit(acknowledge)
            control.changeParameterValue(pea.endpoint, "aut", pea.idx, service, param, 7)
            ack.result(timeout=5)
        assert all(s.state.name == "Closed" for s in pea.sessions)
