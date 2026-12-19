"""Run-scoped OPC UA clients for the synchronous recipe worker."""

import asyncio
from contextlib import contextmanager
from threading import local
from functools import partial
import logging

from asyncua import Client, ua


# Seconds. asyncua's default request timeout, plus a separate handshake budget.
REQUEST_TIMEOUT = 4.0 # Corresponds to the client default of the asyncua version in use. Limits namespace queries, reads, type queries and writes individually, as well as the disconnect attempt per client.
CONNECT_TIMEOUT = 10.0 # Total budget for TCP establishment, SecureChannel and activation. Multiple protocol steps are allocated more time collectively than a single request.
POLL_INTERVAL = 0.5 # Adopts the existing interval for throttled state queries. A maximum of two retry queries per second per waiting condition, plus UA runtime. 
COMMAND_POLL_INTERVAL = 0.05  # Short PEA handshakes, independent of process polling.
COMMAND_ENABLE_TIMEOUT = 30.0
COMMAND_ACK_TIMEOUT = 5.0
MODE_TIMEOUT = 30.0  # Mode, source and procedure feedback, per request.
STATE_TIMEOUT = 60.0  # Command effects and bounded recipe state transitions.
PROCESS_TIMEOUT = None # By default, there is no overall duration limit for waiting for the end of a process, an expected ‘Stopped’ or ‘Aborted’ status, or a sensor threshold. A project-specific value in seconds limits the individual wait condition. The communication limits still apply.

_current = local()


class Sessions:
    """Sequential operations on one asyncio loop, using anonymous clients."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.accept_requests = True
        self.clients = {}
        self.namespaces = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        try:
            async with self.lock:
                await self.close()
        except Exception:
            if exc_type is None:
                raise
            logging.getLogger(__name__).exception("OPC UA cleanup after execution failure")

    async def call(self, operation, *args, **kwargs):
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("OPC UA session belongs to a different event loop")
        async with self.lock:
            if not self.accept_requests:
                raise RuntimeError("OPC UA session scope has ended or failed")
            try:
                return await operation(self, *args, **kwargs)
            except BaseException:
                self.accept_requests = False
                raise

    async def client(self, endpoint):
        if endpoint not in self.clients:
            client = Client(url=endpoint, timeout=REQUEST_TIMEOUT)
            # Own the socket even if connect times out partway through activation.
            self.clients[endpoint] = client
            await asyncio.wait_for(client.connect(), CONNECT_TIMEOUT)
        return self.clients[endpoint]

    async def namespace(self, opcurl, ns):
        key = (opcurl, ns)
        if key not in self.namespaces:
            try:
                client = await self.client(opcurl)
                self.namespaces[key] = await asyncio.wait_for(
                    client.get_namespace_index(uri=ns), REQUEST_TIMEOUT
                )
            except Exception as exc:
                raise ConnectionError(
                    f"OPC UA namespace '{ns}' on '{opcurl}' (ns=0;i=2255): "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
        return self.namespaces[key]

    async def read(self, opcurl, nsIndex, nodeAddress, context=None, *, expected_type=None):
        node_id = f"ns={nsIndex};s={nodeAddress}"
        try:
            client = await self.client(opcurl)
            node = client.get_node(node_id)
            if expected_type is None:
                return await asyncio.wait_for(node.read_value(), REQUEST_TIMEOUT)
            data = await asyncio.wait_for(node.read_data_value(), REQUEST_TIMEOUT)
            if data.StatusCode is None or not data.StatusCode.is_good() or data.Value is None:
                raise ValueError(f"invalid data quality {data.StatusCode}")
            variant = data.Value
            if variant.is_array or variant.VariantType != expected_type:
                raise ValueError(f"expected scalar {expected_type.name}, got {variant.VariantType.name}")
            return variant.Value
        except Exception as exc:
            detail = f" ({context})" if context else ""
            raise ConnectionError(
                f"OPC UA read '{node_id}' on '{opcurl}'{detail}: {type(exc).__name__}: {exc}"
            ) from exc

    async def variant_type(self, opcurl, nsIndex, nodeAddress):
        node_id = f"ns={nsIndex};s={nodeAddress}"
        try:
            client = await self.client(opcurl)
            node = client.get_node(node_id)
            return await asyncio.wait_for(node.read_data_type_as_variant_type(), REQUEST_TIMEOUT)
        except Exception as exc:
            raise ConnectionError(f"OPC UA type query '{node_id}' on '{opcurl}': {exc}") from exc

    async def write(self, opcurl, nsIndex, nodeAddress, value, *, expected_type=None):
        node_id = f"ns={nsIndex};s={nodeAddress}"
        try:
            client = await self.client(opcurl)
            node = client.get_node(node_id)
            dtype = await asyncio.wait_for(node.read_data_type_as_variant_type(), REQUEST_TIMEOUT)
            if expected_type is not None and dtype != expected_type:
                raise ValueError(f"expected {expected_type.name}, got {dtype.name}")
            data = ua.DataValue(ua.Variant(value, dtype))
            await asyncio.wait_for(node.set_data_value(data), REQUEST_TIMEOUT)
        except Exception as exc:
            raise ConnectionError(
                f"OPC UA write '{node_id}' on '{opcurl}': {type(exc).__name__}: {exc}"
            ) from exc

    async def close(self):
        self.accept_requests = False
        failures = []
        for endpoint, client in self.clients.items():
            try:
                await asyncio.wait_for(client.disconnect(), REQUEST_TIMEOUT)
            except Exception as exc:
                failures.append(f"'{endpoint}': {type(exc).__name__}: {exc}")
        self.clients.clear()
        self.namespaces.clear()
        if failures:
            raise ConnectionError("OPC UA disconnect failed for " + ", ".join(failures))


class _Worker:
    def __init__(self):
        self.loop = None
        self.sessions = None
        self.pending = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.loop is not None:
            try:
                try:
                    self.loop.post(self._close(exc_type, exc, tb))
                finally:
                    self.loop.stop()
            except Exception:
                if exc_type is None:
                    raise
                logging.getLogger(__name__).exception("OPC UA worker cleanup after execution failure")

    async def _invoke(self, operation, args, kwargs):
        self.pending = asyncio.current_task()
        try:
            if self.sessions is None:
                self.sessions = await Sessions().__aenter__()
            return await self.sessions.call(operation, *args, **kwargs)
        finally:
            self.pending = None

    async def _close(self, exc_type, exc, tb):
        # A KeyboardInterrupt can interrupt the sync wait while a UA request
        # is still in flight. Finish cancellation before closing the session.
        task = self.pending
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.sessions is not None:
            await self.sessions.__aexit__(exc_type, exc, tb)

    def call(self, operation, *args, **kwargs):
        if self.loop is None:
            from asyncua.sync import ThreadLoop

            # Each wire operation has an asyncio deadline. Keep the loop alive
            # during GUI input and process waits so asyncua can renew the channel.
            self.loop = ThreadLoop(timeout=None)
            self.loop.start()
        return self.loop.post(self._invoke(operation, args, kwargs))


@contextmanager
def communication_scope():
    """Private to the calling worker. Nested status snapshots reuse its clients."""
    if hasattr(_current, "worker"):
        yield
        return
    with _Worker() as worker:
        _current.worker = worker
        try:
            yield
        finally:
            del _current.worker


def _call(operation, *args, **kwargs):
    with communication_scope():
        return _current.worker.call(operation, *args, **kwargs)


namespace = partial(_call, Sessions.namespace)
variant_type = partial(_call, Sessions.variant_type)
read = partial(_call, Sessions.read)
write = partial(_call, Sessions.write)


async def async_call(operation, *args, sessions=None):
    """Async callers can explicitly supply their own loop-local Sessions scope."""
    if sessions is not None:
        return await sessions.call(operation, *args)
    async with Sessions() as temporary:
        return await temporary.call(operation, *args)
