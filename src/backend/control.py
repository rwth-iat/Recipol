from datetime import datetime
from enum import IntEnum
import math
import operator
import re
from asyncua import Client, ua
import time
from . import opcua_sessions as opc
from typing import Any
from . import mtpparser as mtp
from . import b2mmlparser as bml
from . import sequenz as seq
from . import parameters
from . import mtp_units

_log_cb = None


def _log(msg: str):
    print(msg)
    if _log_cb is not None:
        try:
            _log_cb(msg)
        except Exception:
            pass


def _wait_until(check_fn, timeout_s, description, *, interval=None):
    if interval is None:
        interval = opc.POLL_INTERVAL
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("OPC UA polling interval must be finite and positive")
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while deadline is None or time.monotonic() < deadline:
        matched = check_fn()
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            break
        if matched:
            return matched
        delay = interval if remaining is None else min(interval, remaining)
        time.sleep(delay)
    raise TimeoutError(f"[EXEC] Timeout waiting for {description} ({timeout_s} s).")


class _State(IntEnum):
    Stopped = 4
    Starting = 8
    Idle = 16
    Paused = 32
    Execute = 64
    Stopping = 128
    Aborting = 256
    Aborted = 512
    Holding = 1024
    Held = 2048
    Unholding = 4096
    Pausing = 8192
    Resuming = 16384
    Resetting = 32768
    Completing = 65536
    Completed = 131072


def getStateByEncoding(code: int) -> str:
    if code in (1, 2):
        return "Not used"
    try:
        return _State(code).name
    except ValueError:
        return "Illegal state"


async def getNamespaceId(opcurl: str, ns: str, *, sessions=None) -> int:
    return await opc.async_call(opc.Sessions.namespace, opcurl, ns, sessions=sessions)

async def getNamespace(opcurl:str) -> str:
    async with Client(url=opcurl) as client:
            ns = None
            res = await client.get_namespace_array()
            nsarray = [entry for entry in res if entry.startswith("urn")]
            print("Following namespaces detected:")
            for i in range(len(nsarray)):
                print(f"{i}: {nsarray[i]}")
            while ns is None:
                ns = input("Please enter the number of the namespace to be used.")
                if not ns.isdecimal():
                    print("Not a valid number.")
                    ns = None 
            nsid = await client.get_namespace_index(uri=nsarray[int(ns)])
            return nsid
    
async def writeNodeValue(opcurl: str, nsIndex: str, nodeAddress: str, value: Any, *, sessions=None) -> None:
    await opc.async_call(opc.Sessions.write, opcurl, nsIndex, nodeAddress, value, sessions=sessions)


async def readNodeValue(opcurl: str, nsIndex: str, nodeAddress: str, context: str | None = None, *, sessions=None) -> Any:
    return await opc.async_call(opc.Sessions.read, opcurl, nsIndex, nodeAddress, context, sessions=sessions)


_LEVEL_1 = {_State.Execute, _State.Pausing, _State.Paused, _State.Resuming}
_LEVEL_2 = _LEVEL_1 | {_State.Starting, _State.Completing, _State.Unholding}
_LEVEL_3 = _LEVEL_2 | {_State.Holding, _State.Held}
_LEVEL_4 = _LEVEL_3 | {_State.Stopping, _State.Stopped}
_FINISHED = {_State.Completed, _State.Stopped, _State.Aborted}
_RUNNING = {_State.Execute, _State.Completing, _State.Completed}

# name, admissible source states, confirmed effects
_COMMANDS = {
    2: ("Reset", _FINISHED, {_State.Idle}),
    4: ("Start", {_State.Idle}, _RUNNING),
    8: ("Stop", _LEVEL_3, {_State.Stopped}),
    16: ("Hold", _LEVEL_2, {_State.Held}),
    32: ("Unhold", {_State.Held}, _RUNNING),
    64: ("Pause", {_State.Execute}, {_State.Paused}),
    128: ("Resume", {_State.Paused}, _RUNNING),
    256: ("Abort", _LEVEL_4, {_State.Aborted}),
    512: ("Restart", {_State.Execute}, _RUNNING),
    1024: ("Complete", _LEVEL_1, {_State.Completed}),
}
_COMMAND_MASK = sum(_COMMANDS)


def _trace(message):
    _log(f"[EXEC] {datetime.now().astimezone().isoformat(timespec='milliseconds')} {message}")


def _address(service, key, access=1):
    descriptor = service.paramElem.get(key)
    address = descriptor.get("ID") if isinstance(descriptor, dict) else None
    if not isinstance(address, str) or not address.strip():
        raise ValueError(f"{service.name}: missing or invalid {key} node")
    rights = descriptor.get("Access")
    if rights is not None and (type(rights) is not int or rights < 0 or rights & access != access):
        raise ValueError(f"{service.name}: insufficient {key} access ({rights!r})")
    return address


def _word(value, key):
    if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"Invalid {key} DWORD: {value!r}")
    return value


def _handshake_wait(check, timeout, description):
    if timeout is None or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Service handshake requires a finite, non-negative timeout")
    return _wait_until(check, timeout, description, interval=opc.COMMAND_POLL_INTERVAL)


class _ParameterControl:
    """One explicit, individually acknowledged Apply."""

    def __init__(self, url, mode, idx, param, value, unit):
        if mode not in ("aut", "op"):
            raise ValueError(f"Unsupported parameter mode {mode!r}")
        self.url, self.idx, self.param = url, idx, param
        self.automatic = mode == "aut"
        self.channel = "VExt" if self.automatic else "VOp"
        self.apply = "ApplyExt" if self.automatic else "ApplyOp"
        self.variant = parameters.TYPES[parameters.assembly_of(param)][1]
        if self.variant == ua.VariantType.Float and type(value) is float:
            value = parameters.binary32(value)
        self.value = parameters.check_scalar(value, self.variant)
        self.unit = unit
        self.label = f"{param.name} ({param.id})"
        self.sync = None
        self.feedback = None

    def read(self, key, variant=ua.VariantType.Boolean):
        value = opc.read(self.url, self.idx, _address(self.param, key), context=key,
                         expected_type=variant)
        try:
            return parameters.check_scalar(value, variant)
        except ValueError as exc:
            raise ValueError(f"{self.label} {key}: {exc}") from exc

    def write(self, key, value, variant=ua.VariantType.Boolean):
        address = _address(self.param, key, access=2)
        for other, descriptor in self.param.paramElem.items():
            if other != key and descriptor.get("ID") == address:
                raise ValueError(f"{self.label}: {key} aliases {other}")
        opc.write(self.url, self.idx, address, value, expected_type=variant)
        _trace(f"{self.label} wrote {key}={value!r} ({variant.name})")

    def select_wire_type(self):
        # A signed Int16 interface is lossless only for a proven, restricted
        # DINT domain. Require matching live limits and feedback on that wire.
        p = self.param
        if (self.variant == ua.VariantType.Int32 and p.min is not None and p.max is not None
                and -32768 <= p.min <= self.value <= p.max <= 32767
                and p.paramElem["VMin"]["ID"] and p.paramElem["VMax"]["ID"]):
            actual = opc.variant_type(self.url, self.idx, _address(p, self.channel, access=2))
            if actual == ua.VariantType.Int16:
                # Reject a mixed interface before staging or applying any value.
                for key in ("VMin", "VMax", "VReq", "VOut"):
                    linked = opc.variant_type(self.url, self.idx, _address(p, key))
                    if linked != actual:
                        raise ValueError(f"{self.label}: {self.channel} is Int16, "
                                         f"but {key} is {linked.name}")
                self.variant = actual
                _trace(f"{self.label} bounded DINT [{p.min}, {p.max}] via signed Int16")

    def limits(self):
        if self.variant == ua.VariantType.Boolean:
            return
        param = self.param
        parameters.check_bounds(self.value, param.min, param.max)
        mtp_units.check_parameter_unit(self.unit, param)

        # A linked limit is live even when the AML carries no DefaultValue.
        def live(key):
            if param.paramElem[key]["ID"] is not None:
                return self.read(key, self.variant)
            return None

        parameters.check_bounds(self.value, live("VMin"), live("VMax"))
        if param.paramElem["VUnit"]["ID"] is not None:
            code = self.read("VUnit", ua.VariantType.Int16)
            mtp_units.check_unit(self.unit, None, code, imported_code=param.unitval)

    def mode_active(self):
        return (self.read("StateAutAct") == self.automatic
                and self.read("StateOpAct") != self.automatic
                and not self.read("StateOffAct"))

    def external(self):
        return self.read("SrcExtAct") and not self.read("SrcIntAct")

    def require_mode(self):
        if (self.read("Sync") != self.sync or not self.mode_active()
                or (self.automatic and not self.external())):
            raise RuntimeError(f"{self.label}: parameter Sync/mode/source changed")

    def request(self, key, selector):
        # *Aut belongs to PEA logic. POL can only pulse *Op on channel 0.
        if self.read(selector):
            return
        _address(self.param, key, access=3)
        if self.read(key) or self.read("Sync") != self.sync or self.read(selector):
            raise RuntimeError(f"{self.label}: {key} busy or control channel changed")
        self.write(key, True)
        _handshake_wait(lambda: not self.read(key), opc.COMMAND_ACK_TIMEOUT,
                        f"{self.label} {key} acknowledgement")

    def prepare(self):
        self.sync = self.read("Sync")
        if not self.sync and not self.mode_active():
            self.request("StateAutOp" if self.automatic else "StateOpOp", "StateChannel")
        _handshake_wait(self.mode_active, opc.MODE_TIMEOUT, f"{self.label} parameter mode")
        # Sync follows ServiceOperationMode. Source remains a separate feedback.
        if self.automatic and not self.external():
            self.request("SrcExtOp", "SrcChannel")
            _handshake_wait(self.external, opc.MODE_TIMEOUT, f"{self.label} SrcExtAct")
        self.require_mode()
        mode = "Automatic External" if self.automatic else "Operator"
        _trace(f"{self.label} Sync={self.sync}, {mode} confirmed")

    def matches(self):
        self.feedback = (self.read("VReq", self.variant), self.read("VOut", self.variant))
        return self.feedback == (self.value, self.value)

    def transfer(self):
        _address(self.param, self.apply, access=3)
        _address(self.param, self.channel, access=2)
        for key in ("ApplyEn", "VReq", "VOut"):
            _address(self.param, key)
        if self.param.invalid_limits:
            raise ValueError(f"{self.label} invalid AML metadata {self.param.invalid_limits}")
        if (self.variant != ua.VariantType.Boolean and self.param.unit is None
                and self.param.unitval is None and not self.param.paramElem["VUnit"]["ID"]):
            _trace(f"{self.label} VUnit unavailable, unit {self.unit!r} unverified")
        self.select_wire_type()
        self.limits()
        self.prepare()
        _handshake_wait(lambda: not self.read(self.apply), opc.COMMAND_ACK_TIMEOUT,
                        f"{self.label} free {self.apply}")
        self.require_mode()
        self.write(self.channel, self.value, self.variant)
        # A successful UA Write can precede publication by one or more PEA cycles.
        access = self.param.paramElem[self.channel].get("Access")
        readable = access is not None and access & 1
        if readable:
            _handshake_wait(lambda: self.read(self.channel, self.variant) == self.value,
                            opc.COMMAND_ACK_TIMEOUT, f"{self.label} {self.channel} readback")
        _handshake_wait(lambda: self.read("ApplyEn"), opc.COMMAND_ENABLE_TIMEOUT,
                        f"{self.label} ApplyEn")
        _trace(f"{self.label} ApplyEn confirmed")
        self.limits()
        # If readable, reject a staged value changed while waiting for enable.
        if readable and self.read(self.channel, self.variant) != self.value:
            raise RuntimeError(f"{self.label}: {self.channel} changed before {self.apply}")
        self.require_mode()
        if self.read(self.apply) or not self.read("ApplyEn"):
            raise RuntimeError(f"{self.label}: {self.apply} busy or ApplyEn withdrawn")
        self.write(self.apply, True)
        _handshake_wait(lambda: not self.read(self.apply), opc.COMMAND_ACK_TIMEOUT,
                        f"{self.label} {self.apply} acknowledgement")
        _trace(f"{self.label} {self.apply} acknowledged by PEA")
        try:
            _handshake_wait(self.matches, opc.STATE_TIMEOUT, f"{self.label} VReq and VOut")
        except TimeoutError as exc:
            raise TimeoutError(f"{exc} Expected {self.value!r}, last (VReq, VOut)={self.feedback}") from exc
        self.require_mode()
        _trace(f"{self.label} confirmed VReq={self.feedback[0]!r}, VOut={self.feedback[1]!r}")

    def confirm_before_start(self):
        self.require_mode()
        if self.read(self.apply) or not self.matches():
            raise RuntimeError(f"{self.label}: before Start, {self.apply} pending or "
                               f"(VReq, VOut)={self.feedback}, expected {self.value!r}")


def changeParameterValue(opcurl, mode, nsIndex, service, param, value, *, unit=None):
    """Apply a typed scalar. The PEA owns all acknowledgement edges."""
    with opc.communication_scope():
        if unit is None:
            unit = param.unit or ""
        transfer = _ParameterControl(opcurl, mode, nsIndex, param, value, unit)
        transfer.transfer()
        return transfer


class _ServiceControl:
    """One MTP service on the worker's existing OPC UA session."""

    def __init__(self, url, mode, idx, service):
        if mode not in ("op", "aut"):
            raise ValueError(f"Unsupported service mode {mode!r}")
        self.url = url
        self.idx = idx
        self.service = service
        self.automatic = mode == "aut"
        self.channel = "CommandExt" if self.automatic else "CommandOp"
        self.label = f"{service.name} on '{url}' ns={idx}"
        self.last_state = None
        self.last_enable = None

    def read(self, key):
        return opc.read(self.url, self.idx, _address(self.service, key))

    def write(self, key, value):
        address = _address(self.service, key, access=2)
        # A mis-mapped input must never turn a request into a feedback write.
        for other, descriptor in self.service.paramElem.items():
            if other != key and isinstance(descriptor, dict) and descriptor.get("ID") == address:
                raise ValueError(f"{self.label}: {key} aliases {other}")
        opc.write(self.url, self.idx, address, value)

    def word(self, key):
        return _word(self.read(key), key)

    def flag(self, key):
        value = self.read(key)
        if type(value) not in (int, bool) or value not in (0, 1):
            raise ValueError(f"{self.label}: invalid {key} flag {value!r}")
        return bool(value)

    def mode_active(self):
        return (self.flag("StateAutAct") == self.automatic
                and self.flag("StateOpAct") != self.automatic)

    def require_mode(self):
        if not self.mode_active() or (self.automatic and not self.flag("SrcExtAct")):
            raise RuntimeError(f"{self.label}: mode/source for {self.channel} is not active")
        internal = self.service.paramElem.get("SrcIntAct")
        if self.automatic and internal and internal.get("ID") and self.flag("SrcIntAct"):
            raise RuntimeError(f"{self.label}: contradictory source feedback")

    def state(self):
        value = self.word("StateCur")
        try:
            state = _State(value)
        except ValueError as exc:
            raise ValueError(f"{self.label}: invalid StateCur={value}") from exc
        if state != self.last_state:
            _trace(f"{self.label} StateCur={state.name} ({value})")
            self.last_state = state
        return state

    def wait_clear(self, description, expected, observe=None):
        def cleared():
            value = self.word(self.channel)
            if value not in (0, expected):
                raise RuntimeError(f"{description}: unexpected {self.channel}={value}")
            if observe is not None:
                observe()
            return value == 0

        _handshake_wait(cleared, opc.COMMAND_ACK_TIMEOUT, f"{description} {self.channel}=0")

    def wait_previous(self, *, starting=False):
        pending = self.word(self.channel)
        if pending:
            if pending not in _COMMANDS:
                raise ValueError(f"{self.label}: invalid pending {self.channel}={pending}")
            self.wait_clear(f"{self.label} prior command", pending)
            if starting and pending in (4, 512):
                raise RuntimeError(f"{self.label}: unresolved previous Start/Restart")
        return pending

    def prepare_idle(self):
        pending = self.wait_previous(starting=True)
        state = self.state()
        if state == _State.Resetting or pending == 2:
            _handshake_wait(lambda: self.state() == _State.Idle, opc.STATE_TIMEOUT,
                            f"{self.label} Idle after Reset")
        elif state == _State.Completed:
            self.command(2)
        elif state != _State.Idle:
            raise RuntimeError(f"{self.label}: cannot start from {state.name}")

    def enabled(self, code):
        mask = self.word("CommandEn")
        if mask & ~_COMMAND_MASK:
            raise ValueError(f"{self.label}: invalid CommandEn={mask}")
        if mask != self.last_enable:
            _trace(f"{self.label} CommandEn={mask}")
            self.last_enable = mask
        return bool(mask & code)

    def command(self, code, procedure=None, *, parameters_to_check=()):
        if type(code) is not int or code not in _COMMANDS:
            raise ValueError(f"Invalid service command {code!r}")
        name, sources, targets = _COMMANDS[code]
        label = f"{self.label} {name} ({code})"
        _trace(f"{label} requested via {self.channel}")
        _address(self.service, self.channel, access=3)
        _address(self.service, "CommandEn")
        self.require_mode()
        pending = self.wait_previous(starting=code in (4, 512))
        if pending == 2 and code == 2:
            _handshake_wait(lambda: self.state() == _State.Idle, opc.STATE_TIMEOUT,
                            f"{label} Idle after pending Reset")
            return
        _handshake_wait(lambda: self.enabled(code), opc.COMMAND_ENABLE_TIMEOUT, f"{label} CommandEn")

        for transfer in parameters_to_check:
            transfer.confirm_before_start()

        # Revalidate after potentially long interlocks. OPC UA does not make
        # these reads and the following write atomic. One writer must own the service.
        self.require_mode()
        previous = None
        if code in (4, 512):
            requested = self.word("ProcedureReq")
            if not requested or (procedure is not None and requested != procedure):
                raise RuntimeError(f"{label}: ProcedureReq={requested}, expected {procedure}")
            procedure = requested
            previous = self.word("ProcedureCur")  # May still describe the previous run.
        initial = self.state()
        if initial not in sources:
            raise RuntimeError(f"{label}: invalid source state {initial.name}")
        if self.word(self.channel) or not self.enabled(code):
            raise RuntimeError(f"{label}: command pending or enable withdrawn")
        self.write(self.channel, code)  # Never retry, even if the response is lost.
        _trace(f"{label} OPC UA write succeeded")

        # Execute -> Starting -> Execute can look like no change at all.
        # Sample also while Restart is still pending, before the PEA clears it.
        restarting = False

        def observe_restart():
            nonlocal restarting
            if self.state() == _State.Starting:
                restarting = True

        self.wait_clear(f"{label} acknowledgement", code, observe_restart if code == 512 else None)
        _trace(f"{label} acknowledged ({self.channel}=0)")

        def effect():
            nonlocal restarting
            state = self.state()
            if state in targets:
                if procedure is not None:
                    current = self.word("ProcedureCur")
                    if current != procedure:
                        raise RuntimeError(f"{label}: ProcedureCur={current}, expected {procedure}")
                    if code == 512 and not restarting and previous == current:
                        return False
                    _trace(f"{label} ProcedureCur={current}")
                return True
            if state == _State.Starting:
                restarting = True
            if state != initial and state in _FINISHED | {_State.Idle}:
                raise RuntimeError(f"{label}: unexpected {state.name}")
            return False

        _handshake_wait(effect, opc.STATE_TIMEOUT, f"{label} state transition")


def setOperationMode(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    with opc.communication_scope():
        svc = _ServiceControl(opcurl, mode, nsIndex, service)
        svc.write("StateAutOp" if svc.automatic else "StateOpOp", True)
        _handshake_wait(svc.mode_active, opc.MODE_TIMEOUT, f"{svc.label} mode {mode}")
        if svc.automatic:
            svc.write("SrcExtOp", True)
            _handshake_wait(lambda: svc.flag("SrcExtAct"), opc.MODE_TIMEOUT, f"{svc.label} SrcExtAct")
        svc.require_mode()


def setProcedure(opcurl: str, mode: str, nsIndex: str, service: mtp.Service, procId: int) -> None:
    if not _word(procId, "ProcedureID"):
        raise ValueError("ProcedureID 0 cannot be started")
    with opc.communication_scope():
        svc = _ServiceControl(opcurl, mode, nsIndex, service)
        svc.require_mode()
        svc.write("ProcedureExt" if svc.automatic else "ProcedureOp", procId)
        _handshake_wait(lambda: svc.word("ProcedureReq") == procId, opc.MODE_TIMEOUT,
                        f"{svc.label} ProcedureReq={procId}")
        _trace(f"{svc.label} ProcedureReq={procId} confirmed")


def _command(opcurl, mode, nsIndex, service, code, procedure=None):
    with opc.communication_scope():
        _ServiceControl(opcurl, mode, nsIndex, service).command(code, procedure)


def resetService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 2)


def startService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service,
                 *, procedure: int | None = None) -> None:
    _command(opcurl, mode, nsIndex, service, 4, procedure)


def stopService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 8)


def holdService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 16)


def unholdService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 32)


def pauseService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 64)


def resumeService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 128)


def abortService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 256)


def restartService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 512)


def completeService(opcurl: str, mode: str, nsIndex: str, service: mtp.Service) -> None:
    _command(opcurl, mode, nsIndex, service, 1024)


def setOSLevel(opcurl:str, nsIndex:str, service:mtp.Service) -> None:
    # set os level to 1
    opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['OSLevel']['ID'], value=1)

def checkAutomaticMode(opcurl:str, nsIndex:str, service:mtp.Service) -> bool:
    # return the value
    return opc.read(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['StateAutAct']['ID'])

def checkOperatorMode(opcurl:str, nsIndex:str, service:mtp.Service) -> bool:
    # return the value
    return opc.read(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['StateOpAct']['ID'])

def checkCurrentState(opcurl: str, nsIndex: str, service: mtp.Service, context: str | None = None) -> int:
    # return the value
    return opc.read(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['StateCur']['ID'], context=context)

def _sensor_address(sensor):
    for channel in ("V", "VOut", "Pos", "Ctrl"):
        address = sensor.paramElem[channel]["ID"]
        if address is not None:
            return address
    raise ValueError(f"No readable channel mapped for sensor '{sensor.name}'")


def readSensorValue(opcurl: str, nsIndex: str, sensor: mtp.Instance) -> Any:
    return opc.read(opcurl, nsIndex, _sensor_address(sensor))


def statusMonitoring(peas:list[mtp.Pea], url:str, idx:str) -> list[dict]:
    with opc.communication_scope():
        return _status_snapshot(peas)


def _status_snapshot(peas):
    # gives an overview of the statuses of the services, sensors and actuators of the current pea
    statuses = [{"Name": "Time", "Value": time.localtime()}]

    for pea in peas:
        url = pea.url
        idx = opc.namespace(url, pea.ns)
        for s in pea.servs:
            s: mtp.Service
            statuses.append({"Name": f"{pea.name}_{s.name}", "ID": s.refid, "Value": getStateByEncoding(code=checkCurrentState(opcurl=url, nsIndex=idx, service=s, context=f"PEA='{pea.name}', Service='{s.name}', Param='StateCur'"))})

        for sa in pea.sensacts:
            sa: mtp.Instance
            if sa.paramElem["V"]["ID"] is not None:
                nodeAddress = sa.paramElem["V"]["ID"]
                statuses.append({"Name": f"{pea.name}_{sa.name}", "ID": sa.id, "Value": opc.read(opcurl=url, nsIndex=idx, nodeAddress=nodeAddress, context=f"PEA='{pea.name}', SA='{sa.name}', Param='V'")})
            elif sa.paramElem["VOut"]["ID"] is not None:
                nodeAddress = sa.paramElem["VOut"]["ID"]
                statuses.append({"Name": f"{pea.name}_{sa.name}", "ID": sa.id, "Value": opc.read(opcurl=url, nsIndex=idx, nodeAddress=nodeAddress, context=f"PEA='{pea.name}', SA='{sa.name}', Param='VOut'")})
            elif sa.paramElem["Pos"]["ID"] is not None:
                nodeAddress = sa.paramElem["Pos"]["ID"]
                statuses.append({"Name": f"{pea.name}_{sa.name}", "ID": sa.id, "Value": opc.read(opcurl=url, nsIndex=idx, nodeAddress=nodeAddress, context=f"PEA='{pea.name}', SA='{sa.name}', Param='Pos'")})
            elif sa.paramElem["Ctrl"]["ID"] is not None:
                nodeAddress = sa.paramElem["Ctrl"]["ID"]
                statuses.append({"Name": f"{pea.name}_{sa.name}", "ID": sa.id, "Value": opc.read(opcurl=url, nsIndex=idx, nodeAddress=nodeAddress, context=f"PEA='{pea.name}', SA='{sa.name}', Param='Ctrl'")})
            elif sa.paramElem["FwdCtrl"]["ID"] is not None:
                fwd_nodeAddress = sa.paramElem["FwdCtrl"]["ID"]
                rev_nodeAddress = sa.paramElem["RevCtrl"]["ID"]
                fwdval = opc.read(opcurl=url, nsIndex=idx, nodeAddress=fwd_nodeAddress, context=f"PEA='{pea.name}', SA='{sa.name}', Param='FwdCtrl'")
                revval = opc.read(opcurl=url, nsIndex=idx, nodeAddress=rev_nodeAddress, context=f"PEA='{pea.name}', SA='{sa.name}', Param='RevCtrl'")
                if fwdval == True or fwdval == 1:
                    statuses.append({"Name": f"{pea.name}_{sa.name}", "ID": sa.id, "Value": "1"})
                elif revval == True or revval == 1:
                    statuses.append({"Name": f"{pea.name}_{sa.name}", "ID": sa.id, "Value": "-1"})
                else:
                    statuses.append({"Name": f"{pea.name}_{sa.name}", "ID": sa.id, "Value": "0"})

    return statuses


def _service_state_wait(module, idx, service, targets, timeout, description):
    svc = _ServiceControl(module.url, "aut", idx, service)
    node_id = _address(service, "StateCur")

    # A long Execute is legitimate. A stalled terminal transition has its
    # own deadline, independent of how long the process has already run.
    changing_since = None

    def sample():
        nonlocal changing_since
        previous = svc.last_state
        state = svc.state()
        if state in targets:
            return state
        if state in _FINISHED or state == _State.Idle or (
                state == _State.Resetting and _State.Idle not in targets):
            raise RuntimeError(f"{description}: unexpected {state.name}")
        if state in (_State.Completing, _State.Aborting, _State.Stopping):
            if previous != state:
                changing_since = time.monotonic()
            elif time.monotonic() - changing_since >= opc.STATE_TIMEOUT:
                raise TimeoutError(f"{description}: {svc.label} stuck in {state.name}")
        return None

    _log(f"[EXEC] Waiting for {description}...")
    return _wait_until(sample, timeout, f"{description} on '{module.url}' ns={idx};s={node_id}")


def _start_step(step):
    module = step["mtp"]
    procedure = step["inst"]
    service = module.getService(procedure.serviceId)
    if service is None:
        raise ValueError(f"Unknown MTP service '{procedure.serviceId}' on '{module.name}'")
    url = module.url
    with opc.communication_scope():
        idx = opc.namespace(url, module.ns)
        svc = _ServiceControl(url, "aut", idx, service)
        for key in ("StateCur", "StateAutAct", "StateOpAct", "SrcExtAct",
                    "ProcedureReq", "ProcedureCur", "CommandEn"):
            _address(service, key)
        _address(service, "CommandExt", access=3)
        setOperationMode(url, "aut", idx, service)
        svc.prepare_idle()
        setProcedure(url, "aut", idx, service, procedure.procId)
        confirmed = []
        for assignment in step["params"]:
            param = assignment.parameter
            label = (f"Recipe {getattr(step['bml'], 'recipe_id', None)!r} "
                     f"Step {assignment.step_id} PEA={module.name} procedure={procedure.id} "
                     f"parameter={param.name} ({param.id}) ref={assignment.recipe_parameter_id} "
                     f"ValueString={assignment.raw!r} "
                     f"{assignment.dtype} -> {assignment.assembly}/{assignment.mtp_type} "
                     f"value={assignment.value!r} unit={assignment.unit!r}")
            _trace(label)
            try:
                confirmed.append(changeParameterValue(url, "aut", idx, service, param,
                                                      assignment.value, unit=assignment.unit))
            except Exception as exc:
                _trace(f"{label} failed: {exc}. Previously confirmed: {[p.label for p in confirmed]}")
                raise
        svc.command(4, procedure.procId, parameters_to_check=confirmed)


_COMPARISONS = {">=": operator.ge, ">": operator.gt, "==": operator.eq,
                "<=": operator.le, "<": operator.lt}


def _sensor_threshold(sensor_name, value):
    try:
        threshold = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid threshold for sensor '{sensor_name}': {value!r}") from exc
    if not math.isfinite(threshold):
        raise ValueError(f"Invalid threshold for sensor '{sensor_name}': {value!r}")
    return threshold


def _sensor_transition(module, sensor_name, comparison, value, active_step):
    if active_step is None:
        raise ValueError(f"Sensor transition '{sensor_name}' requires an active service")
    sensor = module.getInstanceByName(sensor_name)
    address = _sensor_address(sensor)
    idx = opc.namespace(module.url, module.ns)
    compare = _COMPARISONS[comparison]
    threshold = _sensor_threshold(sensor_name, value)

    # The sensor can belong to a different PEA than the running service.
    owner = active_step["mtp"]
    procedure = active_step["inst"]
    service = owner.getService(procedure.serviceId)
    service_idx = opc.namespace(owner.url, owner.ns)
    svc = _ServiceControl(owner.url, "aut", service_idx, service)
    # AML supplies lexical booleans. In Python even the string "false" is truthy.
    completing = str(procedure.compl).strip().lower()
    if completing not in ("true", "1", "false", "0"):
        raise ValueError(f"{svc.label}: invalid IsSelfCompleting={procedure.compl!r}")
    self_completing = completing in ("true", "1")

    def reached():
        reading = opc.read(module.url, idx, address)
        if type(reading) not in (int, float) or not math.isfinite(reading):
            raise ValueError(f"Invalid reading for sensor '{sensor_name}' on '{module.name}': {reading!r}")
        matched = compare(reading, threshold)
        state = svc.state()
        if state in (_State.Stopped, _State.Aborted, _State.Idle, _State.Resetting) or (
                not self_completing and state in (_State.Completing, _State.Completed)):
            raise RuntimeError(f"{svc.label}: unexpected {state.name} waiting for sensor")
        return state if matched else None

    state = _wait_until(
        reached, opc.PROCESS_TIMEOUT,
        f"sensor '{sensor_name}' {comparison} {value} on '{module.url}' ns={idx};s={address}",
    )
    if self_completing and state in (_State.Completing, _State.Completed):
        # The service may already have finished when the sensor is sampled.
        if state == _State.Completing:
            _service_state_wait(owner, service_idx, service, {_State.Completed}, opc.STATE_TIMEOUT,
                                f"service '{service.name}' to complete")
    elif self_completing:
        stopService(owner.url, "aut", service_idx, service)
    else:
        completeService(owner.url, "aut", service_idx, service)
    resetService(owner.url, "aut", service_idx, service)


def _step_transition(started, inst, value):
    # Only the most recent confirmed invocation per service can own its StateCur.
    matches = [s for s in started.values() if inst in (s["bml"].getName(), s["bml"].getId())]
    if len(matches) != 1:
        raise ValueError(f"Transition requires a unique started step '{inst}'")
    step = matches[0]
    module = step["mtp"]
    service = module.getService(step["inst"].serviceId)
    idx = opc.namespace(module.url, module.ns)
    if value not in ("Idle", "Paused", "Held", "Completed", "Stopped", "Aborted"):
        raise ValueError(f"Unsupported step state '{value}'")
    target = _State[value]
    targets = _FINISHED if target == _State.Completed else {target}
    timeout = opc.PROCESS_TIMEOUT if target in _FINISHED else opc.STATE_TIMEOUT
    state = _service_state_wait(module, idx, service, targets, timeout,
                                f"step '{inst}' (service '{service.name}') to become {value}")
    if target == _State.Completed:
        if state != target:
            if input(f"Step {inst} has {state.name.upper()}. Reset? y/n").lower() == "y":
                resetService(module.url, "aut", idx, service)
            raise RuntimeError(f"Step '{inst}' reached {state.name} while waiting for Completed")
        resetService(module.url, "aut", idx, service)
        return step


def _service_key(step):
    module = step["mtp"]
    service = module.getService(step["inst"].serviceId)
    return module.url, module.ns, _address(service, "StateCur")


def _check_transitions(procedure):
    """Reject compound conditions and invalid sensor thresholds before starting services."""
    for item in procedure:
        if isinstance(item, list):
            _check_transitions(item)
        elif not isinstance(item, dict):
            element = item[0] if isinstance(item, tuple) else item
            condition = element.cond or ""
            if re.search(r"\b(?:AND|OR|NOT)\b", condition, re.IGNORECASE):
                raise ValueError(f"Unsupported compound transition '{condition}'")
            parts = condition.split(maxsplit=3)
            if parts and parts[0] in ("Level", "Temp"):
                if len(parts) != 4 or parts[2] not in _COMPARISONS:
                    raise ValueError(f"Invalid sensor transition '{condition}'")
                _sensor_threshold(parts[1], parts[3])


def main(proc, mtps):
    # Direct callers may supply an iterable without using build_execution_procedure.
    proc = list(proc)
    _check_transitions(proc)
    active_step = None
    started = {}
    with opc.communication_scope():
        for item in proc:
            if isinstance(item, list):
                continue  # Parallel execution is not implemented.
            element = item[0] if isinstance(item, tuple) else item
            seq.drawSequenceDiagram(element, proc)
            if isinstance(item, dict):
                name = (item["bml"].getName() or item["bml"].getId()) if item.get("bml") else "(unknown step)"
                if item["inst"] is None:
                    if getattr(item["bml"], "acts", None) or getattr(item["bml"], "retype", None) == "Operation":
                        raise ValueError(f"Step '{name}' has no mapped MTP procedure")
                    active_step = None
                    _log(f"[EXEC] Skipping step '{name}': no mapped MTP procedure (inst is None).")
                    continue
                if item.get("mtp") is None:
                    raise ConnectionError(f"OPC UA Connection Failed: no MTP mapping for step '{name}'.")
                source = getattr(item["mtp"], "source_file", "")
                _log(f"[EXEC] Running step '{name}' (procId='{item['inst'].id}'), source='{source}'.")
                try:
                    _trace(f"Step '{name}' PEA={item['mtp'].name} procedure={item['inst'].procId}")
                    _start_step(item)
                    started[_service_key(item)] = item
                except ConnectionError as exc:
                    raise ConnectionError(f"Step '{name}', service '{item['inst'].serviceId}': {exc}") from exc
                active_step = item
            else:
                cond = element.cond
                _log(f"[EXEC] Transition {cond}")
                if cond == "True":
                    continue
                parts = cond.split(maxsplit=3)
                if parts[0] not in ("Level", "Temp", "Step"):
                    continue
                kind, inst, comparison, value = parts
                try:
                    if kind == "Step":
                        finished = _step_transition(started, inst, value)
                    else:
                        _sensor_transition(item[1], inst, comparison, value, active_step)
                        finished = active_step
                    if finished is not None:
                        del started[_service_key(finished)]
                        if finished is active_step:
                            active_step = None
                except ConnectionError as exc:
                    raise ConnectionError(f"Transition '{cond}': {exc}") from exc


def _normalize_proc_id(proc_id: str) -> str:
    if ":" in proc_id:
        return proc_id.rsplit(":", 1)[-1]
    return proc_id


def _find_mtp_for_proc(mtps, proc_id: str):
    for module in mtps:
        if module.getProcedure(proc_id) is not None:
            return module
    return None


def _find_mtp_for_condition(mtps, cond: str | None, fallback):
    if not cond or cond == "True":
        return fallback
    parts = cond.split()
    if len(parts) >= 2:
        inst = parts[1]
        for module in mtps:
            if module.getInstanceByName(inst) is not None:
                return module
    return fallback


def _map_params(mtp_proc, bml_elem):
    return parameters.assign(mtp_proc, bml_elem)


def _check_parameter_channels(module, assignments):
    """Reject ambiguous targets before any step runs, including aliases to other assemblies."""
    for assignment in assignments:
        p = assignment.parameter
        for key in ("Sync", "StateAutAct", "StateOpAct", "StateOffAct", "SrcExtAct",
                    "SrcIntAct", "ApplyEn", "VReq", "VOut"):
            _address(p, key)
        _address(p, "ApplyExt", access=3)
        _address(p, "VExt", access=2)
        for key in ("VMin", "VMax", "VUnit"):
            if p.paramElem[key]["ID"] is not None:
                _address(p, key)
        if any(config.id == p.id for service in module.servs for config in service.config_params):
            raise ValueError(f"{p.name} ({p.id}) also linked as ConfigurationParameter")
        # A VReq alias must never stand in for independent VOut feedback.
        used = {p.paramElem[key]["ID"]: key for key in
                ("StateAutOp", "SrcExtOp", "VExt", "ApplyExt", "VReq", "VOut")
                if p.paramElem[key]["ID"]}
        for other in module.insts:
            for key, channel in other.paramElem.items():
                target = used.get(channel["ID"])
                if target and (other.id != p.id or key != target):
                    raise ValueError(f"{p.name}.{target} aliases {other.name}.{key}")


def build_execution_procedure(recipe_files=None, mtp_files=None):
    mtps = mtp.getMtps(input_files=mtp_files) if mtp_files else mtp.getMtps()
    proc = []
    files = recipe_files or [None]
    fallback_mtp = mtps[0] if mtps else None
    last_step_mtp = fallback_mtp

    for recipe_file in files:
        ordered = bml.main(input_file=recipe_file, validate_schema=False)
        for item in ordered:
            if isinstance(item, list):
                group = []
                for elem in item:
                    converted = _convert_element(elem, mtps, fallback_mtp, last_step_mtp)
                    group.append(converted)
                    if isinstance(converted, dict) and converted.get("mtp"):
                        last_step_mtp = converted["mtp"]
                proc.append(group)
            else:
                converted = _convert_element(item, mtps, fallback_mtp, last_step_mtp)
                proc.append(converted)
                if isinstance(converted, dict) and converted.get("mtp"):
                    last_step_mtp = converted["mtp"]

    _check_transitions(proc)  # Reject before run_from_files starts the recorder.
    return proc, mtps


def _convert_element(elem, mtps, fallback_mtp, last_step_mtp):
    if elem.getType() == "Step":
        bml_proc = elem.acts[0] if elem.acts else None
        proc_id = _normalize_proc_id(bml_proc.id) if bml_proc else _normalize_proc_id(elem.getId())
        mtp_mod = _find_mtp_for_proc(mtps, proc_id)
        mtp_proc = mtp_mod.getProcedure(proc_id) if mtp_mod else None
        try:
            params = _map_params(mtp_proc, elem)
            _check_parameter_channels(mtp_mod, params)
        except ValueError as exc:
            raise ValueError(f"MasterRecipe {getattr(elem, 'recipe_id', None)!r}, "
                             f"procedure {proc_id!r}: {exc}") from exc
        return {
            "bml": elem,
            "mtp": mtp_mod,
            "inst": mtp_proc,
            "params": params,
        }
    else:
        cond = elem.cond
        mtp_mod = _find_mtp_for_condition(mtps, cond, last_step_mtp or fallback_mtp)
        return (elem, mtp_mod)


def run_from_files(mtp_files=None, recipe_files=None, logger=None, recording_enabled=False):
    global _log_cb
    _log_cb = logger
    procedure, mtps = build_execution_procedure(recipe_files=recipe_files, mtp_files=mtp_files)

    recorder = None
    recording_start_error = None
    recipe_status = "completed"
    recipe_error = None

    if recording_enabled:
        try:
            from .opcua_recording import OpcUaRecordingManager

            recorder = OpcUaRecordingManager(
                procedure=procedure,
                recipe_files=recipe_files or [],
                logger=_log,
                sampling_interval_s=1.0,
            )
            recorder.start()
        except Exception as exc:
            recording_start_error = exc
            _log(f"[HIST] Warning: {type(exc).__name__}: {exc}; recipe execution continues.")

    try:
        main(procedure, mtps)
    except BaseException as exc:
        recipe_status = "failed"
        recipe_error = exc
        _trace(f"Recipe failed: {type(exc).__name__}: {exc}")
        raise
    finally:
        if recorder is not None:
            try:
                recorder.stop(
                    recipe_status=recipe_status,
                    error=recipe_error or recording_start_error,
                )
            except Exception as exc:
                _log(f"[HIST] Warning: {type(exc).__name__}: {exc}; recipe execution continues.")
### main
if __name__ == "__main__":
    run_from_files()
