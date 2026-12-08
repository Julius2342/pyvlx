"""Module for sending get state requests to API in regular periods."""
import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

from .api import GetState
from .exception import PyVLXException
from .log import PYVLXLOG
from .opening_device import Blind, DualRollerShutter, OpeningDevice

if TYPE_CHECKING:
    from pyvlx import PyVLX


class Heartbeat:
    """Class for sending heartbeats to API."""

    def __init__(
        self,
        pyvlx: "PyVLX",
        interval: int = 30,
        load_all_states: bool = True,
        max_failed_pulses: int = 2,
    ):
        """Initialize Heartbeat object.

        max_failed_pulses: number of consecutive failed pulses on an
        established connection after which the connection is considered
        stale and closed, so that the next pulse reconnects. 0 disables this.
        """
        PYVLXLOG.debug("Heartbeat: initialize")
        self.pyvlx = pyvlx
        self.interval = interval
        self.load_all_states = load_all_states
        self.max_failed_pulses = max_failed_pulses
        self.failed_pulses = 0
        self.heartbeat_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def _run(self) -> None:
        PYVLXLOG.debug("Heartbeat: started")
        while True:
            PYVLXLOG.debug("Heartbeat: sleeping")
            await asyncio.sleep(self.interval)
            PYVLXLOG.debug("Heartbeat: pulsing")
            try:
                await self.pulse()
            except (OSError, PyVLXException) as e:
                PYVLXLOG.debug("Heartbeat: pulsing failed: %s", e)
                self._handle_failed_pulse()
            else:
                self.failed_pulses = 0

    def _handle_failed_pulse(self) -> None:
        """Close a connection that is open but no longer answering.

        If the KLF 200 stops responding (e.g. it rebooted, lost power or its API
        froze) without the TCP connection being closed, the socket stays
        half-open until the OS gives up on it, which can take minutes. During
        that time pyvlx reports the gateway as connected, although every call
        times out. Closing the connection lets the next pulse reconnect and
        notifies listeners that the connection is gone.
        """
        if not self.pyvlx.connection.connected:
            # Failure happened while (re)connecting, nothing stale to close.
            self.failed_pulses = 0
            return
        self.failed_pulses += 1
        if self.max_failed_pulses <= 0 or self.failed_pulses < self.max_failed_pulses:
            return
        PYVLXLOG.warning(
            "Heartbeat: KLF 200 did not answer %s consecutive heartbeats, closing connection to force a reconnect",
            self.failed_pulses,
        )
        self.failed_pulses = 0
        self.pyvlx.connection.disconnect()

    async def start(self) -> None:
        """Start heartbeat. Does nothing if already running."""
        async with self._lock:
            if self.heartbeat_task is not None and not self.heartbeat_task.done():
                PYVLXLOG.debug("Heartbeat: already running")
                return
            if self.heartbeat_task is not None and self.heartbeat_task.done() and not self.heartbeat_task.cancelled():
                exc = self.heartbeat_task.exception()
                if exc is not None:
                    PYVLXLOG.warning("Heartbeat: previous task died: %s", exc)
            PYVLXLOG.debug("Heartbeat: starting")
            self.heartbeat_task = asyncio.create_task(self._run())

    @property
    def stopped(self) -> bool:
        """Return Heartbeat running state."""
        return self.heartbeat_task is None or self.heartbeat_task.done()

    async def stop(self) -> None:
        """Stop heartbeat."""
        async with self._lock:
            task = self.heartbeat_task
            self.heartbeat_task = None
        if task is None:
            PYVLXLOG.debug("Heartbeat: was not running")
            return

        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        PYVLXLOG.debug("Heartbeat: stopped")

    async def pulse(self) -> None:
        """Send get state request to API to keep the connection alive."""
        PYVLXLOG.debug("Heartbeat: pulse")
        get_state = GetState(pyvlx=self.pyvlx)
        await get_state.do_api_call()
        if not get_state.success:
            raise PyVLXException("Unable to send get state.")

        # If nodes contain Blind or DualRollerShutter device, refresh orientation or upper/lower curtain positions because House Monitoring
        # delivers wrong values for FP1, FP2 and FP3 parameter
        for node in self.pyvlx.nodes:
            # A StatusRequest issued to a node mid-travel can make the
            # KLF200 emit a run_status = EXECUTION_COMPLETED notification
            # for the currently active command — sometimes with
            # status_reply = COMMAND_OVERRULED. Downstream consumers
            # cannot distinguish that from a genuine end-of-travel
            # completion, and on some actuators (gates, garage doors) the
            # gateway can additionally interrupt the motion. Skip polling
            # nodes that are currently moving; House Monitoring delivers
            # the in-flight position updates anyway.
            if isinstance(node, OpeningDevice) and (
                node.is_opening or node.is_closing
            ):
                PYVLXLOG.debug(
                    "Heartbeat: skipping node %s (id=%s) while it is in motion",
                    node.name,
                    node.node_id
                )
                continue
            if isinstance(node, (Blind, DualRollerShutter)) or self.load_all_states:
                await node.update_status()
                # give user requests a chance
                await asyncio.sleep(0.5)
