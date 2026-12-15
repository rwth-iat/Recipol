import math
import operator
from asyncua import Client, ua
import time
from . import opcua_sessions as opc
from typing import Any
from . import mtpparser as mtp
from . import b2mmlparser as bml
from . import sequenz as seq

_log_cb = None


def _log(msg: str):
    print(msg)
    if _log_cb is not None:
        try:
            _log_cb(msg)
        except Exception:
            pass


def _wait_until(check_fn, timeout_s, description):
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


def getUaType(dtype:str) -> ua.VariantType:
    match(dtype):
        case "DWORD":
            return ua.VariantType.UInt32
        case "STRING":
            return ua.VariantType.String
        case "BOOL":
            return ua.VariantType.Boolean
        case "BYTE":
            return ua.VariantType.Byte
        case "REAL":
            return ua.VariantType.Int32
        case "INT":
            return ua.VariantType.Int16
        
def getStateByEncoding(code:int) -> str:
    match(code):
        case 1:
            return "Not used"
        case 2:
            return  "Not used"
        case 4:
            return "Stopped"
        case 8:
            return "Starting"
        case 16:
            return "Idle"
        case 32:
            return "Paused"
        case 64:
            return "Execute"
        case 128:
            return "Stopping"
        case 256:
            return "Aborting"
        case 512:
            return "Aborted"
        case 1024:
            return "Holding"
        case 2048:
            return "Held"
        case 4096:
            return "Unholding"
        case 8192:
            return "Pausing"
        case 16384:
            return "Resuming"
        case 32768:
            return "Resetting"
        case 65536:
            return "Completing"
        case 131072:
            return "Completed"
        case _:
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


def changeParameterValue(opcurl:str, mode:str, nsIndex:str, service:mtp.Service, param:mtp.Instance, value:Any) -> None:
    if mode == "op":
        # set source to operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=param.paramElem['StateOpOp']['ID'], value=1)
        # set value in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=param.paramElem['VOp']['ID'], value=value)
        # apply parameter changes
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=param.paramElem['ApplyOp']['ID'], value=1)
    elif mode == "aut":
        # set source to automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=param.paramElem['StateAutOp']['ID'], value=1)
        # set value in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=param.paramElem['VExt']['ID'], value=value)
        # apply parameter changes
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=param.paramElem['ApplyExt']['ID'], value=1)

def setProcedure(opcurl:str, mode:str, nsIndex:str, service:mtp.Service, procId:int) -> None:
    if mode == "op":
        # set value in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['ProcedureOp']['ID'], value=procId)
        # apply parameter changes
        #opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['ProcParamApplyOp']['ID'], value=1)
    elif mode == "aut":
        # set value in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['ProcedureExt']['ID'], value=procId)
        # apply parameter changes
        #opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['ProcParamApplyExt']['ID'], value=1)

def startService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=4)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=4)

def resetService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=2)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=2)

def stopService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=8)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=8)

def holdService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=16)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=16)

def unholdService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=32)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=32)

def pauseService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=64)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=64)

def resumeService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=128)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=128)

def abortService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=256)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=256)

def restartService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=512)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=512)

def completeService(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # run service in operator mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandOp']['ID'], value=1024)
    elif mode == "aut":
        # run service in automatic mode
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['CommandExt']['ID'], value=1024)

def setOperationMode(opcurl:str, mode:str, nsIndex:str, service:mtp.Service) -> None:
    if mode == "op":
        # set operation mode to operator
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['StateOpOp']['ID'], value=1)
    elif mode == "aut":
        # set operation mode to automatic
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['StateAutOp']['ID'], value=1)
        # set source to external
        opc.write(opcurl=opcurl, nsIndex=nsIndex, nodeAddress=service.paramElem['SrcExtOp']['ID'], value=1)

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
    node_id = service.paramElem["StateCur"]["ID"]

    def sample():
        state = checkCurrentState(module.url, idx, service)
        return state if state in targets else None

    _log(f"[EXEC] Waiting for {description}...")
    return _wait_until(sample, timeout, f"{description} on '{module.url}' ns={idx};s={node_id}")


def _start_step(step):
    module = step["mtp"]
    procedure = step["inst"]
    service = module.getService(procedure.serviceId)
    url = module.url
    idx = opc.namespace(url, module.ns)
    setOperationMode(url, "aut", idx, service)
    description = f"automatic mode on service '{service.name}'"
    _log(f"[EXEC] Waiting for {description}...")
    node_id = service.paramElem["StateAutAct"]["ID"]
    _wait_until(lambda: checkAutomaticMode(url, idx, service), opc.MODE_TIMEOUT,
                f"{description} on '{url}' ns={idx};s={node_id}")
    setProcedure(url, "aut", idx, service, procedure.procId)
    for param, value in step["params"]:
        changeParameterValue(url, "aut", idx, service, param, int(value))

    state = checkCurrentState(url, idx, service)
    if state == 16:
        startService(url, "aut", idx, service)
    elif state == 131072:
        resetService(url, "aut", idx, service)
        startService(url, "aut", idx, service)
    elif state in (4, 512):
        raise RuntimeError(f"Service '{service.name}' is {getStateByEncoding(state)}")
    time.sleep(0.5)  # Preserve the existing post-start delay independently of polling.


_COMPARISONS = {">=": operator.ge, ">": operator.gt, "==": operator.eq,
                "<=": operator.le, "<": operator.lt}


def _sensor_transition(module, sensor_name, comparison, value, active_step):
    if active_step is None:
        raise ValueError(f"Sensor transition '{sensor_name}' requires an active service")
    sensor = module.getInstanceByName(sensor_name)
    address = _sensor_address(sensor)
    idx = opc.namespace(module.url, module.ns)
    compare = _COMPARISONS[comparison]
    threshold = float(value)
    _wait_until(
        lambda: compare(opc.read(module.url, idx, address), threshold),
        opc.PROCESS_TIMEOUT,
        f"sensor '{sensor_name}' {comparison} {value} on '{module.url}' ns={idx};s={address}",
    )

    # The sensor can belong to a different PEA than the running service.
    owner = active_step["mtp"]
    procedure = active_step["inst"]
    service = owner.getService(procedure.serviceId)
    service_idx = opc.namespace(owner.url, owner.ns)
    command = stopService if procedure.compl else completeService
    command(owner.url, "aut", service_idx, service)
    _service_state_wait(owner, service_idx, service, (131072, 4), opc.STATE_TIMEOUT,
                        f"service '{service.name}' to complete/stop")
    resetService(owner.url, "aut", service_idx, service)


def _step_transition(proc, inst, value):
    step = next((s for s in _iter_proc_items(proc) if isinstance(s, dict)
                 and inst in (s["bml"].getName(), s["bml"].getId(), s["bml"].name)), None)
    if step is None:
        raise ValueError(f"Transition references unknown step '{inst}'")
    module = step["mtp"]
    service = module.getService(step["inst"].serviceId)
    idx = opc.namespace(module.url, module.ns)
    states = {"Idle": 16, "Paused": 32, "Held": 2048, "Completed": 131072,
              "Stopped": 4, "Aborted": 512}
    if value not in states:
        return
    targets = (131072, 4, 512) if value == "Completed" else (states[value],)
    timeout = opc.PROCESS_TIMEOUT if value in ("Completed", "Stopped", "Aborted") else opc.STATE_TIMEOUT
    state = _service_state_wait(module, idx, service, targets, timeout,
                                f"step '{inst}' (service '{service.name}') to become {value}")
    if value == "Completed":
        if state != 131072:
            observed = getStateByEncoding(state)
            if input(f"Step {inst} has {observed.upper()}. Reset? y/n").lower() == "y":
                resetService(module.url, "aut", idx, service)
            raise RuntimeError(f"Step '{inst}' reached {observed} while waiting for Completed")
        resetService(module.url, "aut", idx, service)


def main(proc, mtps):
    active_step = None
    with opc.communication_scope():
        for item in proc:
            if isinstance(item, list):
                continue  # Parallel execution is not implemented.
            element = item[0] if isinstance(item, tuple) else item
            seq.drawSequenceDiagram(element, proc)
            if isinstance(item, dict):
                name = (item["bml"].getName() or item["bml"].getId()) if item.get("bml") else "(unknown step)"
                if item["inst"] is None:
                    _log(f"[EXEC] Skipping step '{name}': no mapped MTP procedure (inst is None).")
                    continue
                if item.get("mtp") is None:
                    raise ConnectionError(f"OPC UA Connection Failed: no MTP mapping for step '{name}'.")
                source = getattr(item["mtp"], "source_file", "")
                _log(f"[EXEC] Running step '{name}' (procId='{item['inst'].id}'), source='{source}'.")
                try:
                    _start_step(item)
                except ConnectionError as exc:
                    raise ConnectionError(f"Step '{name}', service '{item['inst'].serviceId}': {exc}") from exc
                active_step = item
            else:
                cond = element.cond
                _log(f"[EXEC] Transition {cond}")
                if cond == "True":
                    continue
                if any(token in cond for token in ("AND", "OR", "NOT")):
                    raise ValueError(f"Unsupported compound transition '{cond}'")
                parts = cond.split(maxsplit=3)
                if parts[0] not in ("Level", "Temp", "Step"):
                    continue
                kind, inst, comparison, value = parts
                try:
                    if kind == "Step":
                        _step_transition(proc, inst, value)
                    else:
                        _sensor_transition(item[1], inst, comparison, value, active_step)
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
    if mtp_proc is None or bml_elem is None:
        return []
    params = []
    # Prefer recipe element parameters (from MasterRecipe) to ensure values are applied.
    bml_params = bml_elem.getParameter() if hasattr(bml_elem, "getParameter") else []
    for p in bml_params:
        if not p.id:
            continue
        pid = p.id.rsplit(":", 1)[-1] if ":" in p.id else p.id
        inst = mtp_proc.getParameter(pid)
        if inst is None:
            continue
        params.append((inst, p.value))
    return params


def _iter_proc_items(proc: list):
    for p in proc:
        if isinstance(p, list):
            for sub in p:
                yield sub
        else:
            yield p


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

    return proc, mtps


def _convert_element(elem, mtps, fallback_mtp, last_step_mtp):
    if elem.getType() == "Step":
        bml_proc = elem.acts[0] if elem.acts else None
        proc_id = _normalize_proc_id(bml_proc.id) if bml_proc else _normalize_proc_id(elem.getId())
        mtp_mod = _find_mtp_for_proc(mtps, proc_id)
        mtp_proc = mtp_mod.getProcedure(proc_id) if mtp_mod else None
        params = _map_params(mtp_proc, elem)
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
