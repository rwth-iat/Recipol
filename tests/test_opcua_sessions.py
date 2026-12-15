"""Issue 9. Run the recipe entry point with scripted clients and a monotonic test clock."""

import asyncio
from types import SimpleNamespace

import pytest
pytest.importorskip("asyncua.sync")
from asyncua import ua

from src.backend import control
from src.backend import opcua_sessions as opc
from src.backend.b2mmlparser import Element


URL = "opc.tcp://127.0.0.1:4841"
OTHER = "opc.tcp://127.0.0.1:4842"


class Clock:
    def __init__(self):
        self.now = 0.0
        self.pauses = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.pauses.append(seconds)
        self.now += seconds


def module(url=URL, ns="urn:a"):
    channels = ("StateAutOp", "SrcExtOp", "StateAutAct", "StateOpAct", "SrcExtAct", "StateCur",
                "ProcedureExt", "ProcedureReq", "ProcedureCur", "CommandEn", "CommandExt")
    service = SimpleNamespace(name="Mixer", refid="mix", paramElem={k: {"ID": k} for k in channels})
    sensor = SimpleNamespace(name="Tank", paramElem={"V": {"ID": "Level"}})
    return SimpleNamespace(name="Module", url=url, ns=ns, nsid=999, servs=[service],
                           sensacts=[], getService=lambda _: service, getInstanceByName=lambda _: sensor)


def step(pea, name="Mix", self_completing=False):
    elem = Element("Step", name)
    elem.setName(name)
    proc = SimpleNamespace(id="procedure", procId=1, serviceId="mix", compl=self_completing)
    return {"bml": elem, "mtp": pea, "inst": proc, "params": []}


def transition(condition, pea):
    elem = Element("Transition", "condition")
    elem.cond = condition
    return elem, pea


@pytest.fixture
def plant(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(control, "time", clock)
    # A Start stays pending for one simulated scan. Retain the issue 9 process
    # polling timeline, now driven by acknowledgement instead of a fixed delay.
    monkeypatch.setattr(opc, "COMMAND_POLL_INTERVAL", 0.5)
    pending = {}
    states = {}
    sim = SimpleNamespace(clients=[], reads=[], writes=[], lookups=[], connect_error=None,
                          queues={}, write_error=None, hang_connect=False, disconnect_error=None, clock=clock,
                          indexes={(URL, "urn:a"): 2, (URL, "urn:b"): 5, (OTHER, "urn:a"): 7})

    class Client:
        def __init__(self, url, timeout):
            assert url in (URL, OTHER)
            assert timeout == opc.REQUEST_TIMEOUT
            self.url = url
            self.closed = False
            self.loop = asyncio.get_running_loop()
            sim.clients.append(self)

        async def connect(self):
            if sim.hang_connect:
                await asyncio.Event().wait()
            if sim.connect_error:
                raise sim.connect_error

        async def disconnect(self):
            assert asyncio.get_running_loop() is self.loop
            assert not self.closed
            self.closed = True
            if self.url == sim.disconnect_error:
                raise OSError('disconnect failed')

        async def get_namespace_index(self, uri):
            sim.lookups.append((self.url, uri))
            return sim.indexes[self.url, uri]

        def get_node(self, node_id):
            assert not self.closed and self.loop is asyncio.get_running_loop()
            key = self.url, node_id

            async def read():
                sim.reads.append((key, clock.now))
                queue = sim.queues.get(key)
                if queue is None:
                    channel = node_id.split(";s=")[1]
                    if channel == "CommandExt":
                        return pending.pop(key, 0)
                    if channel == "StateCur":
                        return states.get(key, 16)
                    return {"StateAutAct": True, "StateOpAct": False, "SrcExtAct": True,
                            "ProcedureReq": 1, "ProcedureCur": 1, "CommandEn": 2046}[channel]
                value = queue.pop(0)
                if isinstance(value, BaseException):
                    raise value
                return value

            async def dtype():
                return ua.VariantType.UInt32

            async def write(data):
                assert data.Value.VariantType == ua.VariantType.UInt32
                sim.writes.append((key, data.Value.Value))
                if sim.write_error == node_id:
                    raise TimeoutError("write reply lost")
                if node_id.endswith("CommandExt"):
                    command = data.Value.Value
                    if command == 4:
                        pending[key] = command
                    state_key = self.url, node_id.replace("CommandExt", "StateCur")
                    # The default process completes within the acknowledgement scan.
                    states[state_key] = {4: 131072, 2: 16, 8: 4, 1024: 131072}[command]

            return SimpleNamespace(read_value=read, read_data_type_as_variant_type=dtype,
                                   set_data_value=write)

    monkeypatch.setattr(opc, "Client", Client)
    return sim


def test_reuse_endpoints_namespaces_and_new_run(plant):
    # TC-09-01/02/03/09/12. Even identical addresses/URIs can have different owners.
    peas = [module(), module(URL, "urn:b"), module(OTHER)]
    recipe = [step(p) for p in (*peas, peas[0])]
    for run in (1, 2):
        control.main(recipe, peas)
        assert len(plant.clients) == 2 * run
        assert all(c.closed and c.loop.is_closed() for c in plant.clients)
        for pea in peas:
            index = plant.indexes[pea.url, pea.ns]
            assert ((pea.url, f"ns={index};s=CommandExt"), 4) in plant.writes
            assert plant.lookups.count((pea.url, pea.ns)) == run
            assert pea.nsid == 999
        plant.indexes[URL, "urn:a"] += 1
        plant.writes.clear()


@pytest.mark.parametrize(("target", "code"), [("Completed", 131072), ("Stopped", 4), ("Aborted", 512)])
def test_named_step_wait_reads_once_per_poll_on_its_own_endpoint(plant, target, code):
    a, b = module(), module(OTHER)
    key = URL, "ns=2;s=StateCur"
    plant.queues[key] = [16, 16, 64, 64, 64, code] + ([131072, 16] if target == "Completed" else [])
    control.main([step(a), step(b, "Other"), transition(f"Step Mix is {target}", b)], [a, b])
    # Entry, pre-Start, effect. Then one read per process poll, plus Reset checks.
    reset_checks = [2, 2] if target == "Completed" else []
    assert [t for k, t in plant.reads if k == key] == [0, 0, 0.5, 1, 1.5, 2] + reset_checks
    resets = [k for k, value in plant.writes if value == 2]
    assert resets == ([(URL, "ns=2;s=CommandExt")] if target == "Completed" else [])


@pytest.mark.parametrize(("kind", "self_completing"), [("Level", True), ("Temp", False)])
@pytest.mark.parametrize(("comparison", "samples"), [
    (">", [5, 6]), (">=", [4, 5]), ("==", [6, 5]), ("<=", [6, 5]), ("<", [5, 4]),
])
def test_sensor_on_other_pea_polls_then_commands_active_service(plant, kind, self_completing,
                                                                comparison, samples):
    a, b = module(), module(OTHER)
    sensor_key = OTHER, "ns=7;s=Level"
    plant.queues[sensor_key] = samples.copy()
    end = 4 if self_completing else 131072
    plant.queues[URL, "ns=2;s=StateCur"] = [16, 16, 64, 64, 64, 64, end, end, 16]
    control.main([step(a, self_completing=self_completing),
                  transition(f"{kind} Tank {comparison} 5", b)], [a, b])
    assert [t for k, t in plant.reads if k == sensor_key] == [0.5, 1.0]
    assert plant.writes[-2:] == [((URL, "ns=2;s=CommandExt"), value)
                                 for value in (8 if self_completing else 1024, 2)]
    assert all(c.closed for c in plant.clients)


def test_process_wait_has_no_short_default_deadline(plant):
    pea = module()
    plant.queues[URL, "ns=2;s=StateCur"] = [16, 16, 64] + [64] * 240 + [131072, 131072, 16]
    control.main([step(pea), transition("Step Mix is Completed", pea)], [pea])
    assert plant.clock.now > 120


@pytest.mark.parametrize(("target", "setting"), [("Idle", "STATE_TIMEOUT"), ("Completed", "PROCESS_TIMEOUT")])
def test_timeout_stops_before_reset_or_next_step(plant, monkeypatch, target, setting):
    pea = module()
    monkeypatch.setattr(opc, setting, 1.25)
    plant.queues[URL, "ns=2;s=StateCur"] = [16, 16, 64, 64, 64, 64]
    with pytest.raises(TimeoutError, match=r"Mix.+127.0.0.1.+ns=2;s=StateCur"):
        control.main([step(pea), transition(f"Step Mix is {target}", pea), step(pea)], [pea])
    assert plant.clock.pauses == [0.5, 0.5, 0.5, 0.25]
    assert plant.writes[-1] == ((URL, "ns=2;s=CommandExt"), 4)
    assert len(plant.writes) == 4
    assert plant.clients[0].closed


@pytest.mark.parametrize("failure", ["connect", "read", "write", "interrupt"])
def test_failed_operation_never_replays_commands_and_closes_all(plant, monkeypatch, failure):
    a, b = module(), module(OTHER)
    if failure == "connect":
        plant.connect_error = ConnectionRefusedError()
    elif failure == "write":
        plant.write_error = "ns=7;s=CommandExt"
    elif failure == "interrupt":
        def interrupt_after_both_steps(delay):
            if len(plant.clients) == 2:
                raise KeyboardInterrupt()
        monkeypatch.setattr(plant.clock, "sleep", interrupt_after_both_steps)
    else:
        plant.queues[OTHER, "ns=7;s=StateCur"] = [ConnectionResetError("lost")]
    expected = KeyboardInterrupt if failure == "interrupt" else ConnectionError
    with pytest.raises(expected) as caught:
        control.main([step(a), step(b, "Other"), step(a)], [a, b])
    if failure != "interrupt":
        assert (URL if failure == "connect" else OTHER) in str(caught.value)
        assert ("Mix" if failure == "connect" else "Other") in str(caught.value)
        assert ("ns=0;i=2255" if failure == "connect" else "ns=7;s=") in str(caught.value)
    commands = [k for k, v in plant.writes if k[1].endswith("CommandExt")]
    assert len(commands) == len(set(commands))
    if failure == "write":
        assert commands[-1] == (OTHER, "ns=7;s=CommandExt")
    assert all(c.closed and c.loop.is_closed() for c in plant.clients)


@pytest.mark.parametrize("state", [4, 512])
def test_abnormal_state_during_completion_keeps_reset_choice_and_fails(plant, monkeypatch, state):
    pea = module()
    plant.queues[URL, "ns=2;s=StateCur"] = [16, 16, 64, state]
    prompts = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "n")
    with pytest.raises(RuntimeError, match="while waiting for Completed"):
        control.main([step(pea), transition("Step Mix is Completed", pea), step(pea)], [pea])
    assert len(prompts) == 1
    assert plant.writes[-1] == ((URL, "ns=2;s=CommandExt"), 4)
    assert plant.clients[0].closed


def test_handshake_deadline_closes_partial_connection(plant, monkeypatch):
    pea = module()
    plant.hang_connect = True
    monkeypatch.setattr(opc, "CONNECT_TIMEOUT", 0.02)
    with pytest.raises(ConnectionError, match="TimeoutError"):
        control.main([step(pea)], [pea])
    assert len(plant.clients) == 1 and plant.clients[0].closed
    assert plant.writes == []


def test_cleanup_failure_preserves_primary_error_and_closes_other_client(plant):
    a, b = module(), module(OTHER)
    plant.disconnect_error = URL
    plant.write_error = "ns=7;s=CommandExt"
    with pytest.raises(ConnectionError, match="write reply lost"):
        control.main([step(a), step(b)], [a, b])
    assert len(plant.clients) == 2 and all(c.closed for c in plant.clients)


def test_connection_lost_during_acknowledgement(plant):
    # TC-08-20. The write may have succeeded. Neither replay it nor run the next step.
    pea = module()
    plant.queues[URL, "ns=2;s=CommandExt"] = [0, 0, 0, 4, ConnectionResetError("lost ack")]
    with pytest.raises(ConnectionError, match="lost ack"):
        control.main([step(pea), step(module(OTHER))], [pea])
    assert [v for k, v in plant.writes if k[1].endswith("CommandExt")] == [4]
    assert len(plant.clients) == 1
    assert plant.clients[0].closed and plant.clients[0].loop.is_closed()


def test_worker_shutdown_error_does_not_replace_command_error(plant, monkeypatch):
    from asyncua.sync import ThreadLoop

    stop = ThreadLoop.stop

    def stop_with_error(loop):
        stop(loop)
        raise RuntimeError("secondary shutdown failure")

    monkeypatch.setattr(ThreadLoop, "stop", stop_with_error)
    plant.write_error = "ns=2;s=CommandExt"
    with pytest.raises(ConnectionError, match="write reply lost"):
        control.main([step(module())], [])
    assert plant.clients[0].closed and plant.clients[0].loop.is_closed()


def test_scoped_async_helpers_reuse_session_and_reject_wrong_loop(plant):
    async def run():
        async with opc.Sessions() as sessions:
            idx = await control.getNamespaceId(URL, "urn:a", sessions=sessions)
            await control.writeNodeValue(URL, idx, "Setpoint", 7, sessions=sessions)
            reads = await asyncio.gather(*[
                control.readNodeValue(URL, idx, "StateCur", sessions=sessions) for _ in range(2)
            ])
            assert reads == [16, 16]
            with pytest.raises(RuntimeError, match="different event loop"):
                await asyncio.to_thread(asyncio.run, control.getNamespaceId(URL, "urn:a", sessions=sessions))
    asyncio.run(run())
    assert len(plant.clients) == 1 and plant.clients[0].closed
