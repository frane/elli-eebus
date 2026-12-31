"""Elli Charger over EEBUS.

Elli Charger 2 (current firmware) offers power limitation (LPC) and power
monitoring (MPC). The first generation (Elli Charger Connect/Pro) offers the
EV charging use cases with per phase current limits (OPEV, EVCEM, EVCC).
:class:`ElliEebus` hides the difference and works around known firmware bugs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from pyeebus.service import EebusService
from pyeebus.ship import Identity, RemoteAbortError, ShipError, TrustStore, normalize_ski
from pyeebus.spine import Change, Event, EventType, RemoteDevice, RemoteEntity, Role
from pyeebus.spine.device import FN_DETAILED_DISCOVERY, partial_filter
from pyeebus.spine.model import scaled_number, scaled_value
from pyeebus.usecases import (
    EVCC,
    EVCEM,
    EVSECC,
    LPC,
    MPC,
    OPEV,
    OSCEV,
    ClientFeature,
    DataNotAvailable,
    LoadLimit,
    PhaseLimit,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 4711  # the Elli's SHIP port
NOMINAL_VOLTAGE = 230.0
# First generation: seconds after a connection at which the wallbox's description is read
# again while it shows no vehicle. A car plugged in before the connection was not always
# reported (ha-elli #5); a later read may show it.
REDISCOVER_AFTER = (10.0, 30.0, 60.0)
REDISCOVER_SETTLE = 5.0  # s to wait for the last reply


class ElliError(Exception):
    """The wallbox is not connected or does not support the request."""


@dataclass(frozen=True)
class ElliStatus:
    """A snapshot of what the wallbox reported over EEBUS. ``None`` = not reported."""

    connected: bool = False
    profile: str | None = None  # "lpc" (Elli Charger 2) or "opev" (first generation)
    brand: str | None = None
    model: str | None = None
    serial: str | None = None
    software: str | None = None
    operating_state: str | None = None  # normalOperation, standby, failure, ...
    error_code: str | None = None
    power: float | None = None  # W, total
    currents: tuple[float, ...] | None = None  # A per phase
    voltages: tuple[float, ...] | None = None  # V per phase
    energy: float | None = None  # Wh (meter or this session, see energy_scope)
    energy_scope: str | None = None  # "total" or "session"
    power_limit: float | None = None  # W (LPC)
    power_limit_active: bool | None = None
    power_limit_until: float | None = None  # epoch seconds, set by this client
    current_limits: tuple[float, ...] | None = None  # A per phase (OPEV)
    failsafe_power: float | None = None  # W
    failsafe_duration: float | None = None  # s
    nominal_max_power: float | None = None  # W
    min_power: float | None = None  # W, lowest power the wallbox can charge with
    max_power: float | None = None  # W
    min_current: float | None = None  # A per phase
    max_current: float | None = None  # A per phase
    # The wallboxes report the EV only while a car is plugged in. None: no car seen yet on an
    # Elli Charger 2 (it shows no EV without a car).
    vehicle_connected: bool | None = None
    charge_state: str | None = None  # active, paused, finished, error, unplugged, unknown
    # Current is flowing. "active" comes already while the car waits for authorization.
    charging: bool | None = None
    heartbeat_ok: bool | None = None  # the wallbox is alive (EEBUS heartbeat)
    # First generation: the limit (W) this client applies on every plug-in, None = unrestricted.
    # It is kept while no vehicle is connected, when the wallbox has nowhere to take it.
    wanted_power_limit: float | None = None


Listener = Callable[[ElliStatus], None]


@dataclass
class _State:
    """Persisted between restarts (state.json)."""

    limit_until: float | None = None
    # First generation: the current limit (A per phase) the user wants, None = unrestricted.
    # Its limits live on the EV entity, which the wallbox recreates on every plug-in.
    current_limit: float | None = None
    # First generation: [min, max] A per phase, reported only while a car is plugged in.
    current_range: list[float | None] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class ElliEebus:
    """Connection to one Elli wallbox as EEBUS energy manager.

        elli = ElliEebus("<SKI of the wallbox>", state_dir="~/.config/elli-eebus", host="192.168.1.50")
        await elli.start()                 # pair "elli-eebus" in the wallbox UI the first time
        await elli.wait_connected()
        print(elli.status())
        await elli.set_power_limit(4200, duration=3600)
        await elli.clear_power_limit()
        await elli.stop()
    """

    def __init__(
        self,
        ski: str,
        *,
        state_dir: str | Path,
        host: str | None = None,
        port: int = DEFAULT_PORT,
        local_port: int = 4712,
        name: str = "elli-eebus",
        zeroconf: Any = None,
        announce: bool = True,
    ) -> None:
        self.remote_ski = normalize_ski(ski)
        self.host, self.port = host, port
        self.state_dir = Path(state_dir).expanduser()
        identity = Identity.load_or_create(self.state_dir, name)
        trust = TrustStore.load(self.state_dir / "trust.json")
        self.service = EebusService(
            identity, brand=name, model=name, serial=identity.ski[:8], ship_id=f"{name}-{identity.ski[:8]}",
            port=local_port, trust=trust, auto_connect=host is None, zeroconf=zeroconf,
            announce=announce, discover=host is None)
        cem = self.service.entities[0]
        self._evsecc = EVSECC(cem, self._on_event).setup()
        self._evcc = EVCC(cem, self._on_event).setup()
        self._ev_seen = False  # the wallbox has shown an EV entity: no EV = unplugged
        self._ev_this_connection = False  # an EV was shown since the connection came up
        self._ev_checked = False  # first generation: the description was read again, no EV
        self._rediscover_task: asyncio.Task | None = None
        self._evcem = EVCEM(cem, self._on_event).setup()
        self._opev = OPEV(cem, self._on_event).setup()
        self._lpc = LPC(cem, self._on_event).setup()
        self._mpc = MPC(cem, self._on_event).setup()
        # The Elli expects an energy manager to offer self-consumption (OSCEV) and cost-optimized
        # charging (CEVC). Without them it logs 0x401029/0x40102A and refuses power limits below
        # its minimum, so it can't be paused with a 0 W limit.
        self._oscev = OSCEV(cem, self._on_event).setup()
        cem.add_use_case("CEM", "coordinatedEvCharging", "1.0.1", [1, 2, 3, 4, 5, 6, 7, 8])
        self._listeners: list[Listener] = []
        self._connected = asyncio.Event()
        self._dialer: asyncio.Task | None = None
        self._release: asyncio.Task | None = None
        self._state = self._load_state()
        self._state_lock = threading.Lock()
        self._state_seq = self._state_written = 0
        self._reapply = False  # first generation: write the wanted limit once the EV is readable
        self._reapply_task: asyncio.Task | None = None
        self._last_status: ElliStatus | None = None
        self.service.device.subscribe_events(self._on_spine_event)
        self.service.node.on_connected = self._wrap_connected(self.service.node.on_connected)
        self.service.node.on_disconnected = self._wrap_disconnected(self.service.node.on_disconnected)

    # --- lifecycle ------------------------------------------------------------------------

    @property
    def our_ski(self) -> str:
        """Our SKI, to find "elli-eebus" in the wallbox UI when pairing."""
        return self.service.ski

    @property
    def connected(self) -> bool:
        return self._device() is not None

    async def start(self) -> None:
        await self.service.start()
        self.service.trust(self.remote_ski)
        self._resume_release()
        if self.host:
            self._dialer = asyncio.create_task(self._dial_loop())

    async def stop(self) -> None:
        for task in (self._dialer, self._release, self._reapply_task, self._rediscover_task):
            if task is not None:
                task.cancel()
        await self.service.stop()

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def wait_connected(self, timeout: float | None = None) -> None:
        """Wait until the wallbox has described itself (SPINE discovery done)."""
        async def ready() -> None:
            while self._evse() is None:
                await asyncio.sleep(0.1)
        await asyncio.wait_for(ready(), timeout)

    def add_listener(self, listener: Listener) -> Callable[[], None]:
        """Called with a new :class:`ElliStatus` whenever the wallbox reports something."""
        self._listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)
        return remove

    async def _dial_loop(self) -> None:
        delay = 5.0
        while True:
            if self.remote_ski in self.service.node.connections:
                await self.service.node.connections[self.remote_ski].wait_closed()
                delay = 5.0
            try:
                conn = await self.service.node.connect(self.host, self.port, self.remote_ski)
                delay = 5.0
                await conn.wait_closed()
            except RemoteAbortError:
                _LOGGER.info("wallbox rejected us: pair %s (SKI %s) in its UI", self.service.device.brand, self.our_ski)
                delay = 15.0
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - network, TLS, SHIP: retry
                _LOGGER.debug("connecting to the wallbox failed: %r", err)
                delay = min(delay * 2, 60.0)
            await asyncio.sleep(delay)

    def _wrap_connected(self, inner):
        def on_connected(conn):
            result = inner(conn)
            self._connected.set()
            return result
        return on_connected

    def _wrap_disconnected(self, inner):
        def on_disconnected(ski):
            inner(ski)
            self._connected.clear()
            self._ev_this_connection = False
            self._ev_checked = False
            if self._rediscover_task is not None:
                self._rediscover_task.cancel()
                self._rediscover_task = None
            _LOGGER.debug("wallbox disconnected")
            self._notify()
        return on_disconnected

    async def _rediscover(self) -> None:
        """First generation: read the wallbox's description again while it shows no vehicle
        (ha-elli #5). An EV in a later reply counts as a plug-in: the limit is written."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            for n, at in enumerate(REDISCOVER_AFTER, 1):
                await asyncio.sleep(max(0.0, start + at - loop.time()))
                device = self._device()
                if device is None or self._ev() is not None:
                    return
                _LOGGER.debug("no vehicle reported %.0f s after connecting: reading the wallbox's "
                              "description again (%d/%d)", at, n, len(REDISCOVER_AFTER))
                self.service.device.node_management.read(device.node_management, FN_DETAILED_DISCOVERY)
            await asyncio.sleep(REDISCOVER_SETTLE)
            if self._device() is not None and self._ev() is None:
                _LOGGER.debug("still no vehicle after %d reads of the description: unplugged",
                              len(REDISCOVER_AFTER))
                self._ev_checked = True
                self._notify()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - best effort, the plug-in event still works
            _LOGGER.debug("reading the description again failed: %r", err)
            self._ev_checked = True
            self._notify()

    # --- entities ---------------------------------------------------------------------------

    def _device(self) -> RemoteDevice | None:
        return self.service.remote_devices.get(self.remote_ski)

    def _evse(self) -> RemoteEntity | None:
        device = self._device()
        return next((e for e in device.entities if e.type == "EVSE"), None) if device else None

    def _ev(self) -> RemoteEntity | None:
        device = self._device()
        return next((e for e in device.entities if e.type == "EV"), None) if device else None

    def _require_evse(self) -> RemoteEntity:
        evse = self._evse()
        if evse is None:
            raise ElliError("wallbox not connected")
        return evse

    @property
    def profile(self) -> str | None:
        """"lpc" if the wallbox offers power limitation (Elli Charger 2), "opev" if it
        offers per phase current limits for the EV (first generation), else None."""
        evse, ev = self._evse(), self._ev()
        if evse is not None and evse.feature("LoadControl", Role.SERVER) is not None:
            return "lpc"
        if ev is not None and ev.feature("LoadControl", Role.SERVER) is not None:
            return "opev"
        device = self._device()
        if device is not None and any(
                info.get("actor") == "EV" and any(s.get("useCaseName") == OPEV.name
                                                  for s in info.get("useCaseSupport") or [])
                for info in device.use_cases()):
            return "opev"
        if evse is not None:
            # The EVSE's features arrive with it: no LoadControl there means the limits live
            # on the EV entity, which only exists while a vehicle is plugged in (ha-elli #3).
            return "opev"
        return None

    # --- status -------------------------------------------------------------------------------

    def _on_event(self, _ski: str, _entity: RemoteEntity | None, _event: str) -> None:
        self._notify()

    def _on_spine_event(self, event: Event) -> None:
        # The use cases do not read the EVSE's permitted values (power/current
        # range); do it here.
        if event.type == EventType.ENTITY and event.change == Change.ADD and event.entity is not None \
                and event.entity.type == "EVSE":
            f = ClientFeature.find("ElectricalConnection", self.service.entities[0], event.entity)
            if f is not None:
                f.request("electricalConnectionParameterDescriptionListData",
                          "electricalConnectionPermittedValueSetListData")
        elif event.type == EventType.DATA and event.function and event.function.startswith("electricalConnection"):
            self._notify()
        if event.type == EventType.ENTITY and event.change == Change.ADD and event.entity is not None \
                and event.entity.type == "EVSE" and self.profile == "opev" and self._ev() is None \
                and (self._rediscover_task is None or self._rediscover_task.done()):
            self._ev_checked = False
            self._rediscover_task = asyncio.create_task(self._rediscover())
        if event.type == EventType.ENTITY and event.change == Change.ADD and event.entity is not None \
                and event.entity.type == "EV":
            _LOGGER.debug("vehicle reported by the wallbox%s", "" if self._rediscover_task is None
                          or self._rediscover_task.done() else " (in a repeated read of its description)")
            self._reapply = True
            self._ev_seen = True
            self._ev_this_connection = True
        if event.type == EventType.ENTITY and event.change == Change.REMOVE and event.entity is not None \
                and event.entity.type == "EV":
            _LOGGER.debug("vehicle removed by the wallbox (unplugged)")
        if self._reapply and event.type == EventType.DATA and event.entity is not None \
                and event.entity.type == "EV" and event.function in (
                    "loadControlLimitListData", "electricalConnectionPermittedValueSetListData") \
                and (self._reapply_task is None or self._reapply_task.done()):
            self._reapply_task = asyncio.create_task(self._apply_current_limit())

    async def _apply_current_limit(self) -> None:
        """First generation: after a plug-in or reconnect the wallbox starts the EV at its
        minimum current until an energy manager writes a limit (ha-elli #3). Write the
        wanted limit, or the maximum (unrestricted)."""
        ev = self._ev()
        if ev is None or self.profile != "opev":
            return
        wanted = self._state.current_limit
        try:
            self._opev.load_control_limits(ev)
            high = self._known_max(ev)
        except DataNotAvailable:
            return  # not all read yet: the next data event tries again
        if wanted is None and high is None:
            return  # the maximum is not known (yet): leave the wallbox alone (ha-elli #4)
        self._reapply = False
        _LOGGER.debug("vehicle plugged in: writing %s", f"{wanted:g} A per phase" if wanted is not None
                      else f"the maximum {max(high):g} A (no limit)")
        values = [wanted] * 3 if wanted is not None else high
        try:
            await self._opev.write_load_control_limits(ev, [PhaseLimit(p, v) for p, v in zip("abc", values)])
        except Exception as err:  # noqa: BLE001 - retried on the next plug-in
            _LOGGER.warning("could not set the charging current after plug-in: %s", err)

    def _known_max(self, ev) -> list[float] | None:
        """The per phase maximum current, or None while the wallbox has not said it.

        "Unrestricted" is written as an active limit at this maximum, so it must never be
        guessed: the 1st gen Elli sends empty permitted values right after plug-in, and
        writing those as 0 A stopped charging (ha-elli #4).
        """
        try:
            _low, high, _default = self._opev.current_limits(ev)
        except DataNotAvailable:
            return None
        if len(high) != 3 or min(high) < 6:  # below the IEC 61851 minimum: not a real maximum
            return None
        return high

    def _notify(self) -> None:
        status = self.status()
        if status == self._last_status:
            return
        self._last_status = status
        for listener in list(self._listeners):
            try:
                listener(status)
            except Exception:
                _LOGGER.exception("status listener failed")

    def status(self) -> ElliStatus:
        evse, ev = self._evse(), self._ev()
        if evse is None:
            return ElliStatus(connected=False)
        values: dict[str, Any] = {"connected": True, "profile": self.profile}

        def get(fn, *args):
            try:
                return fn(*args)
            except (DataNotAvailable, KeyError, IndexError, TypeError, ValueError):
                return None

        if (m := get(self._evsecc.manufacturer_data, evse)) is not None:
            values.update(brand=m.get("brandName") or m.get("vendorName"), model=m.get("deviceName"),
                          serial=m.get("serialNumber"), software=m.get("softwareRevision") or None)
        if (s := get(self._evsecc.operating_state, evse)) is not None:
            values.update(operating_state=s[0], error_code=s[1] or None)
        if (v := get(self._mpc.power, evse)) is not None:
            values["power"] = v
        if v := get(self._mpc.current_per_phase, evse):
            values["currents"] = tuple(v)
        if v := get(self._mpc.voltage_per_phase, evse):
            values["voltages"] = tuple(v)
        if (v := get(self._mpc.energy_consumed, evse)) is not None:
            values.update(energy=v, energy_scope="total")
        if (lim := get(self._lpc.consumption_limit, evse)) is not None:
            values.update(power_limit=lim.value, power_limit_active=lim.is_active)
            if lim.is_active and self._state.limit_until:
                values["power_limit_until"] = self._state.limit_until
        if (v := get(self._lpc.failsafe_consumption_limit, evse)) is not None:
            values["failsafe_power"] = v
        if (v := get(self._lpc.failsafe_duration_minimum, evse)) is not None:
            values["failsafe_duration"] = v
        if (v := get(self._lpc.consumption_nominal_max, evse)) is not None:
            values["nominal_max_power"] = v
        if (rng := get(self._power_range, evse)) is not None:
            values.update(min_power=rng[0], max_power=rng[1])
        if (rng := get(self._current_range, evse)) is not None:
            values.update(min_current=rng[0], max_current=rng[1])
        diagnosis = evse.feature("DeviceDiagnosis", Role.SERVER)
        # The first generation serves the heartbeat function but never fills it: unknown.
        values["heartbeat_ok"] = self._lpc.is_heartbeat_within(evse) if diagnosis is not None \
            and (diagnosis.data.get("deviceDiagnosisHeartbeatData") or {}) else None

        if ev is not None:
            values["vehicle_connected"] = True
            values["charge_state"] = self._evcc.charge_state(ev)
            if (v := get(self._evcem.current_per_phase, ev)) and "currents" not in values:
                values["currents"] = tuple(v)
            if (v := get(self._evcem.power_per_phase, ev)) and "power" not in values:
                values["power"] = sum(v)
            if (v := get(self._evcem.energy_charged, ev)) is not None and "energy" not in values:
                values.update(energy=v, energy_scope="session")
            lims = get(self._opev.load_control_limits, ev)
            rng = get(self._opev.current_limits, ev)
            if lims is not None:
                values["current_limits"] = tuple(lim.value for lim in lims)
            if rng is not None and "min_current" not in values:
                values.update(min_current=min(rng[0]), max_current=max(rng[1]))
            if lims and rng is not None and "power_limit" not in values:
                # First generation: the per phase current limit as power. An active limit at
                # the maximum restricts nothing (that is how "unrestricted" is written).
                amps = min(lim.value for lim in lims)
                values["power_limit"] = amps * NOMINAL_VOLTAGE * len(lims)
                values["power_limit_active"] = any(
                    lim.is_active and lim.value < high - 0.05 for lim, high in zip(lims, rng[1]))
        elif self.profile == "opev" and not self._ev_this_connection and not self._ev_checked:
            # First generation right after connecting: a car plugged in before may not be
            # reported yet (ha-elli #5). Unknown until a repeated read shows no vehicle.
            values.update(vehicle_connected=None, charge_state="unknown")
        elif self.profile == "opev" or self._ev_seen:
            values.update(vehicle_connected=False, charge_state="unplugged")
        if values.get("vehicle_connected") is False:
            values["charging"] = False
        elif values.get("currents") is not None:
            values["charging"] = max(values["currents"]) >= 1.0
        elif values.get("vehicle_connected"):
            values["charging"] = False  # no current reported (yet)
        if values.get("profile") == "opev":
            # The first generation reports its current range only on the EV entity, i.e. while a
            # car is plugged in. Remember it, and give it as power too (ha-elli #5: 11 kW boxes).
            known = self._state.current_range
            if (values.get("max_current") or 0) >= 6:  # below the IEC 61851 minimum: not real
                seen = [values.get("min_current"), values["max_current"]]
                if seen != known:
                    self._state.current_range = seen
                    self._save_state()
            elif known:
                values.update(min_current=known[0], max_current=known[1])
            if "max_power" not in values and values.get("max_current"):
                phases = self._phases()
                values["max_power"] = round(values["max_current"] * NOMINAL_VOLTAGE * phases, 1)
                if values.get("min_current"):
                    values["min_power"] = round(values["min_current"] * NOMINAL_VOLTAGE * phases, 1)
        if values.get("profile") == "opev" and self._state.current_limit is not None:
            values["wanted_power_limit"] = round(self._state.current_limit * NOMINAL_VOLTAGE * self._phases(), 1)
        if "power" not in values and values.get("currents"):
            # The first generation reports currents but no power (evcc computes it the same way).
            voltages = values.get("voltages") or ()
            values["power"] = round(sum(
                amps * (voltages[i] if i < len(voltages) and voltages[i] else NOMINAL_VOLTAGE)
                for i, amps in enumerate(values["currents"])), 1)
        return ElliStatus(**values)

    def _parameters(self, evse: RemoteEntity) -> tuple[ClientFeature, list[dict], list[dict]]:
        f = ClientFeature("ElectricalConnection", self.service.entities[0], evse)
        params = f.items("electricalConnectionParameterDescriptionListData",
                         "electricalConnectionParameterDescriptionData")
        sets = f.items("electricalConnectionPermittedValueSetListData", "electricalConnectionPermittedValueSetData")
        return f, params, sets

    def _range(self, sets: list[dict], parameter_id: Any) -> tuple[float, float] | None:
        for item in sets:
            if item.get("parameterId") != parameter_id:
                continue
            for value_set in item.get("permittedValueSet") or []:
                for rng in value_set.get("range") or []:
                    low, high = scaled_value(rng.get("min")), scaled_value(rng.get("max"))
                    if low is not None and high is not None:
                        return low, high
        return None

    def _power_range(self, evse: RemoteEntity) -> tuple[float, float] | None:
        _f, params, sets = self._parameters(evse)
        for p in params:
            if p.get("scopeType") in ("acPowerTotal",) and (rng := self._range(sets, p.get("parameterId"))):
                return rng
        return None

    def _current_range(self, evse: RemoteEntity) -> tuple[float, float] | None:
        _f, _params, sets = self._parameters(evse)
        for item in sets:
            rng = self._range(sets, item.get("parameterId"))
            if rng and rng[1] <= 80:  # amps, not watts
                return rng
        return None

    # --- control ------------------------------------------------------------------------------

    async def set_power_limit(self, watts: float, duration: float | None = None) -> None:
        """Limit the charging power (W); 0 pauses charging. With ``duration`` (s) the limit is lifted afterwards.

        Elli firmware ignores limits that carry a duration, so the limit is sent
        without one and lifted by this client when the time is up (also after a
        restart). If this client is gone, the wallbox falls back to its failsafe
        limit after missing heartbeats.
        """
        evse = self._require_evse()
        if self.profile == "opev":
            await self.set_current_limit(watts / NOMINAL_VOLTAGE / max(self._phases(), 1), duration)
            return
        await self._lpc.write_consumption_limit(evse, LoadLimit(watts, True))
        self._schedule_release(duration)

    async def clear_power_limit(self) -> None:
        """Lift the limit (charge with the maximum power)."""
        evse = self._require_evse()
        self._schedule_release(None)
        if self.profile == "opev":
            self._state.current_limit = None
            self._save_state()
            ev = self._ev()
            if ev is not None and (high := self._known_max(ev)) is not None:
                # Written as an active limit at the maximum: an inactive limit lets the first
                # generation fall back to its minimum current (ha-elli #3).
                await self._opev.write_load_control_limits(ev, [PhaseLimit(p, h) for p, h in zip("abc", high)])
            elif ev is not None:
                self._reapply = True  # written once the wallbox reports its maximum
            return
        # Elli firmware rejects isLimitActive=false unless the value is 0
        desc = self._lpc._limit_description(evse)
        feature = ClientFeature("LoadControl", self.service.entities[0], evse)
        await feature.write("loadControlLimitListData", {"loadControlLimitData": [
            {"limitId": desc["limitId"], "isLimitActive": False, "value": scaled_number(0)}]},
            [partial_filter()])

    async def set_current_limit(self, amps: float, duration: float | None = None) -> None:
        """Limit the charging current per phase (A).

        First generation: per phase current limits (OPEV). Without a vehicle the limit is
        remembered and written on the next plug-in.
        Elli Charger 2: converted to a power limit (A x 230 V x phases).
        """
        if self.profile == "opev":
            self._state.current_limit = amps
            self._save_state()  # applied again on every plug-in
            ev = self._ev()
            if ev is None:
                self._schedule_release(duration)
                return  # written when a vehicle is plugged in
            await self._opev.write_load_control_limits(ev, [PhaseLimit(p, amps) for p in "abc"])
            self._schedule_release(duration)
            return
        await self.set_power_limit(amps * NOMINAL_VOLTAGE * self._phases(), duration)

    async def set_failsafe(self, watts: float | None = None, duration: float | None = None) -> None:
        """Set the failsafe power limit (W) and/or its minimum duration (s, 2 to 24 h)."""
        evse = self._require_evse()
        if self.profile == "opev":
            raise ElliError("first-generation wallboxes have no failsafe limit")
        if watts is not None:
            await self._lpc.write_failsafe_consumption_limit(evse, watts)
        if duration is not None:
            await self._lpc.write_failsafe_duration_minimum(evse, duration)

    def _phases(self) -> int:
        evse = self._evse()
        if evse is None:
            return 3
        try:
            f = ClientFeature("ElectricalConnection", self.service.entities[0], evse)
        except DataNotAvailable:
            return 3
        for item in f.items("electricalConnectionDescriptionListData", "electricalConnectionDescriptionData"):
            if item.get("acConnectedPhases"):
                return int(item["acConnectedPhases"])
        return 3

    # --- limit release ----------------------------------------------------------------------

    def _schedule_release(self, duration: float | None) -> None:
        if self._release is not None:
            self._release.cancel()
            self._release = None
        self._state.limit_until = time.time() + duration if duration else None
        self._save_state()
        if duration:
            self._release = asyncio.create_task(self._release_later(self._state.limit_until))

    async def _release_later(self, until: float) -> None:
        await asyncio.sleep(max(until - time.time(), 0))
        while True:
            await self.wait_connected()
            try:
                await self.clear_power_limit()
                return
            except (TimeoutError, ElliError, DataNotAvailable, ShipError) as err:
                _LOGGER.debug("lifting the limit failed (%s), retrying", err)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("lifting the limit failed: %s", err)
            await asyncio.sleep(2)

    def _resume_release(self) -> None:
        """After a restart: lift a limit whose time is up, or keep waiting for it."""
        until = self._state.limit_until
        if until and (self._release is None or self._release.done()):
            self._release = asyncio.create_task(self._release_later(until))

    def _load_state(self) -> _State:
        path = self.state_dir / "state.json"
        try:
            data = json.loads(path.read_text())
            return _State(limit_until=data.get("limit_until"), current_limit=data.get("current_limit"),
                          current_range=data.get("current_range"))
        except (OSError, ValueError):
            return _State()

    def _save_state(self) -> None:
        text = json.dumps({"limit_until": self._state.limit_until, "current_limit": self._state.current_limit,
                           "current_range": self._state.current_range})
        self._state_seq += 1
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._write_state(text, self._state_seq)
        else:  # not on the event loop (Home Assistant flags blocking file access)
            loop.run_in_executor(None, self._write_state, text, self._state_seq)

    def _write_state(self, text: str, seq: int) -> None:
        # Executor threads may run out of order: an older state never overwrites a newer one.
        # Written to a temporary file first, so a reader never sees a half written file.
        with contextlib.suppress(OSError), self._state_lock:
            if seq < self._state_written:
                return
            self._state_written = seq
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.state_dir / "state.json.tmp"
            tmp.write_text(text)
            tmp.replace(self.state_dir / "state.json")
