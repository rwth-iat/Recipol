"""TC-09-11. Exercise real asyncua sessions."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

sync = pytest.importorskip("asyncua.sync")
from asyncua import ua

from synthetic_data import Signal, uid, write_module, write_recipe
from src.backend import control
from src.backend import opcua_sessions as opc
from src.backend.opcua_recording import OpcUaRecordingManager


def test_recording_and_monitor_snapshot_during_control_session(tmp_path, monkeypatch):
    namespace = "urn:recipol:loopback"
    server = sync.Server()
    server.set_endpoint("opc.tcp://127.0.0.1:0/")
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
    sessions = []
    internal = server.aio_obj.iserver
    create_session = internal.create_session

    def track_session(*args, **kwargs):
        session = create_session(*args, **kwargs)
        if session.external:
            sessions.append(session)
        return session

    monkeypatch.setattr(internal, "create_session", track_session)
    with server:
        endpoint = f"opc.tcp://127.0.0.1:{server.aio_obj.bserver.port}/"
        idx = server.register_namespace(namespace)
        node = server.nodes.objects.add_variable(ua.NodeId("Tank", idx), "Tank", 7,
                                                 ua.VariantType.UInt32)
        node.set_writable()
        server.nodes.objects.add_variable(ua.NodeId("StateCur", idx), "StateCur", 16,
                                          ua.VariantType.UInt32)
        module = write_module(
            tmp_path, "Sim", [("Dose", 1, True, [Signal("Volume", node="Tank", access=3)])],
            endpoint=endpoint, namespace=namespace, channels=["StateCur"],
            sensors=[Signal("Tank", node="Tank", access=3)],
        )
        recipe = write_recipe(tmp_path, [("Dose", "Dose", "Step Dose is Completed")])
        procedure, [pea] = control.build_execution_procedure([recipe], [module])
        output = tmp_path / "history.csv"
        recorder = OpcUaRecordingManager(procedure, [recipe], logger=None, output_path=output,
                                         sampling_interval_s=0.1)
        changed = Event()
        update_cache = recorder._update_cache

        def observe_change(key, entry):
            update_cache(key, entry)
            if entry.value == 9:
                changed.set()

        monkeypatch.setattr(recorder, "_update_cache", observe_change)
        recorder.start()
        try:
            with opc.communication_scope():
                assert opc.namespace(endpoint, namespace) == idx
                opc.write(endpoint, idx, "Tank", 9)
                assert opc.read(endpoint, idx, "Tank") == 9
                # Snapshot on another worker must own and close its own client.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    snapshot = pool.submit(control.statusMonitoring, [pea], "", "").result(timeout=10)
                assert snapshot[1] == {"Name": "Sim_Station", "ID": uid("Sim/Panel"), "Value": "Idle"}
                assert snapshot[2] == {"Name": "Sim_Tank", "ID": uid("Sim/Tank"), "Value": 9}
                assert changed.wait(timeout=5), "Recorder missed the data-change notification"
                assert len(sessions) == 3
                assert [s.is_activated() for s in sessions] == [True, True, False]
            assert [s.is_activated() for s in sessions] == [True, False, False]
        finally:
            result = recorder.stop("completed")
        assert result.status == "completed" and result.signal_count == 1
        assert result.snapshot_count >= 1 and output.is_file()
        assert all(s.state.name == "Closed" for s in sessions)
