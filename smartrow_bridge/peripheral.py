"""BLE peripheral (Bumble) on the USB dongle hosting both virtual devices.

One controller has one GATT database, so the "dual peripheral" is a single
GATT server containing:
  * Server 1 - a byte-for-byte clone of the pulley's services (0x1234 ...),
    whose notifications are the untouched pulley packets, and whose writes are
    forwarded to the real pulley;
  * Server 2 - a Fitness Machine Service rower (0x1826 / 0x2AD1);
  * optionally, a standard Heart Rate service (0x180D / 0x2A37) relaying the
    bridge's own strap (SRB_HEART_RATE_SENSOR).
It is advertised as two devices (two extended advertising sets with their own
addresses): the pulley clone for the SmartRow app, and a generically named FTMS
rower for Peloton; with the heart-rate sensor on, a third set ("PiRower HR")
that fitness apps list as a heart-rate monitor, so they pair heart rate with the
Pi rather than competing for the strap's few connections. A set stops advertising
when a central connects to it (the controller does that) and starts again when that
central disconnects (Bumble's auto_restart). So PiRower HR serves one app at a time:
the UB500 dongle holds about three connections, an enabled advertising set counting
as one (4 Dec 2026: re-advertising it beside the pulley copy, PiRower HR and PiRower
was refused with CONNECTION_LIMIT_EXCEEDED). A second app pairs with the strap itself.
Controllers without extended advertising fall back to one combined advertisement.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from bumble.core import UUID
from bumble.device import AdvertisingEventProperties, AdvertisingParameters, Connection, Device
from bumble.gatt import Characteristic, CharacteristicValue, Service
from bumble.hci import Address
from bumble.transport import open_transport

from . import advertising, ftms, gatt_views
from .gatt_spec import CharSpec, PulleySnapshot, short_uuid
from .protocol import RowingMetrics

DEVICE_INFORMATION_SERVICE_UUID_16 = 0x180A

log = logging.getLogger(__name__)

MAX_CONNECTIONS = 2
HR_MEASUREMENT_UUID_16 = 0x2A37
BODY_SENSOR_LOCATION_UUID_16 = 0x2A38
BODY_SENSOR_OTHER = 0x00
# Bumble's default is one advertisement per second, which phones can take several
# seconds to catch. 100 ms is within Apple's recommended range for accessories and
# gets the devices listed quickly; the Pi is mains powered, so the cost is nil.
ADVERTISING_INTERVAL_MS = 100
# Bonding keys, if an app ever bonds with one of the virtual devices (iOS apps may). Without a file
# Bumble keeps them in memory only, so after any restart the app's saved key would be refused and
# the app would need "Forget This Device". Kept with the bridge's other data; created on first bond.
KEYS_FILE = "/var/lib/smartrow-bridge/bluetooth-keys.json"

_PROPERTIES = {
    "broadcast": Characteristic.Properties.BROADCAST,
    "read": Characteristic.Properties.READ,
    "write-without-response": Characteristic.Properties.WRITE_WITHOUT_RESPONSE,
    "write": Characteristic.Properties.WRITE,
    "notify": Characteristic.Properties.NOTIFY,
    "indicate": Characteristic.Properties.INDICATE,
}

CloneWriteCallback = Callable[[int, bytes], None]  # (pulley handle, data)


def _clone_uuid(uuid: str) -> UUID:
    short = short_uuid(uuid)
    return UUID(uuid) if short is None else UUID.from_16_bits(short)


class BridgePeripheral:
    def __init__(
        self,
        transport: str,
        clone_address: str,
        clone_name: str,
        fitness_address: str,
        fitness_name: str,
        pulley: PulleySnapshot,
        on_clone_write: CloneWriteCallback,
        advertise_pulley_id: bool = True,
        heart_rate: bool = False,
        hr_sensor: tuple[str, str] | None = None,
    ) -> None:
        self.transport_spec = transport
        self.clone_address = clone_address
        self.clone_name = clone_name
        self.fitness_address = fitness_address
        self.fitness_name = fitness_name
        self.pulley = pulley
        self.on_clone_write = on_clone_write
        self.heart_rate = heart_rate  # include the bridge's heart rate in FTMS Rower Data
        # (address, name) of the relayed heart-rate sensor, or None (extended advertising only)
        self.hr_sensor = hr_sensor
        # The pulley ID the SmartRow app shows as "SmartRow-<id>". Left out only to test
        # whether the app accepts a clone without it (iOS cannot advertise it).
        self.manufacturer_data = pulley.manufacturer_data if advertise_pulley_id else {}

        self._legacy_advertising = False
        self._transport = None
        self.device: Device | None = None
        self._clone_by_handle: dict[int, Characteristic] = {}
        self._tablet_connections: set[int] = set()
        self._fitness_connections: set[int] = set()
        # Running totals for the bridge's once-a-minute data-flow summary.
        self.forwarded_to_smartrow = 0
        self.ftms_updates_sent = 0
        self._forward_queue: asyncio.Queue[tuple[Characteristic, bytes]] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._background: set[asyncio.Task] = set()  # short tasks, kept until done
        self._rower_data: Characteristic | None = None
        self._control_point: Characteristic | None = None
        self._machine_status: Characteristic | None = None
        self.ftms_totals = ftms.Totals()  # an app's Reset: what it is sent counts from there
        self._last_metrics: RowingMetrics | None = None  # the latest metrics published
        self._hr_measurement: Characteristic | None = None
        self._hr_connections: set[int] = set()
        self.hr_updates_sent = 0

    @property
    def tablet_connected(self) -> bool:
        """True while the SmartRow app is attached to the clone (subscribed or writing)."""
        return bool(self._tablet_connections)

    @property
    def fitness_connected(self) -> bool:
        """True while a fitness app (Peloton) is subscribed to Rower Data."""
        return bool(self._fitness_connections)

    # ------------------------------------------------------------------ GATT

    def _clone_characteristic(self, spec: CharSpec) -> Characteristic:
        props = Characteristic.Properties(0)
        for name in spec.properties:
            props |= _PROPERTIES.get(name, Characteristic.Properties(0))
        permissions = Characteristic.Permissions(0)
        if "read" in spec.properties:
            permissions |= Characteristic.READABLE
        writable = bool({"write", "write-without-response"} & spec.properties)
        if writable:
            permissions |= Characteristic.WRITEABLE

        if writable:
            cached = spec.value

            def on_write(connection: Connection, value: bytes, handle: int = spec.handle) -> None:
                if not self._is_smartrow_app(connection):
                    log.info("Write to the SmartRow copy from %s, not on the SmartRow app's address: ignored",
                             connection.peer_address)
                    return
                self._tablet_connections.add(connection.handle)
                self.on_clone_write(handle, bytes(value))

            value = CharacteristicValue(read=lambda _conn: cached, write=on_write)
        else:
            value = spec.value

        char = Characteristic(_clone_uuid(spec.uuid), props, permissions, value)
        if {"notify", "indicate"} & spec.properties:
            char.on("subscription", self._on_clone_subscription)
        return char

    def _on_rower_data_subscription(self, connection: Connection, notify: bool, _indicate: bool) -> None:
        if notify:
            self._fitness_connections.add(connection.handle)
        else:
            self._fitness_connections.discard(connection.handle)
        log.info("Rower Data %s by %s (connection 0x%04X)",
                 "subscribed" if notify else "unsubscribed", connection.peer_address, connection.handle)

    def _is_smartrow_app(self, connection: Connection) -> bool:
        """Whether a connection came in on the SmartRow copy's address (with one combined
        advertisement, the fallback, every connection did)."""
        if self._legacy_advertising:
            return True
        return str(getattr(connection, "self_address", "")).upper().startswith(self.clone_address.upper())

    def _install_views(self, services: list) -> None:
        """Each virtual device shows only its own services (gatt_views.py): the SmartRow copy only the
        pulley's services, "PiRower" only FTMS, "PiRower HR" only Heart Rate. So a fitness app on
        "PiRower" can't subscribe to (or write to) the pulley's copy and be taken for the SmartRow app.
        A connection on another address (none is advertised) sees everything but heart rate, as before."""
        hr_uuid = UUID.from_16_bits(advertising.HEART_RATE_SERVICE_UUID_16)
        ftms_uuid = UUID.from_16_bits(ftms.FTMS_SERVICE_UUID_16)
        hr_handles = set().union(set(), *(gatt_views.handles(s) for s in services if s.uuid == hr_uuid))
        ftms_handles = set().union(set(), *(gatt_views.handles(s) for s in services if s.uuid == ftms_uuid))
        dis_uuid = UUID.from_16_bits(DEVICE_INFORMATION_SERVICE_UUID_16)  # the pulley's, if any: shown to every device
        clone_handles = set().union(set(), *(gatt_views.handles(s) for s in services
                                             if s.uuid not in (hr_uuid, ftms_uuid, dis_uuid)))
        clone_address, fitness_address = self.clone_address.upper(), self.fitness_address.upper()
        hr_address = self.hr_sensor[0].upper() if self.hr_sensor else None

        def hidden(bearer) -> set[int]:
            if self._legacy_advertising:  # one advertisement for every device: everything shows
                return set()
            connection = gatt_views.connection_of(bearer)
            own = str(getattr(connection, "self_address", "")).upper()
            if own.startswith(clone_address):
                return ftms_handles | hr_handles
            if own.startswith(fitness_address):
                return clone_handles | hr_handles
            if hr_address and own.startswith(hr_address):
                return clone_handles | ftms_handles
            return hr_handles

        gatt_views.install(self.device.gatt_server, hidden)

    @property
    def hr_sensor_connected(self) -> bool:
        """True while an app is subscribed to the relayed heart rate."""
        return bool(self._hr_connections)

    def _on_hr_subscription(self, connection: Connection, notify: bool, _indicate: bool) -> None:
        if notify:
            self._hr_connections.add(connection.handle)
        else:
            self._hr_connections.discard(connection.handle)
        log.info("Heart rate %s by %s (connection 0x%04X)",
                 "subscribed" if notify else "unsubscribed", connection.peer_address, connection.handle)

    def _on_clone_subscription(self, connection: Connection, notify: bool, indicate: bool) -> None:
        if (notify or indicate) and not self._is_smartrow_app(connection):
            log.info("Subscription to the SmartRow copy from %s, not on the SmartRow app's address: not "
                     "counted as the SmartRow app", connection.peer_address)
            return
        if notify or indicate:
            self._tablet_connections.add(connection.handle)
            log.info("SmartRow app subscribed (connection 0x%04X)", connection.handle)
        else:
            self._tablet_connections.discard(connection.handle)

    def _build_services(self) -> list[Service]:
        services = []
        for svc in self.pulley.services:
            chars = []
            for spec in svc.characteristics:
                char = self._clone_characteristic(spec)
                self._clone_by_handle[spec.handle] = char
                chars.append(char)
            services.append(Service(_clone_uuid(svc.uuid), chars))

        self._rower_data = Characteristic(
            UUID.from_16_bits(ftms.ROWER_DATA_UUID_16),
            Characteristic.Properties.NOTIFY,
            Characteristic.READABLE,
            b"",
        )
        self._rower_data.on("subscription", self._on_rower_data_subscription)
        self._machine_status = Characteristic(
            UUID.from_16_bits(ftms.MACHINE_STATUS_UUID_16),
            Characteristic.Properties.NOTIFY,
            Characteristic.READABLE,
            b"",
        )
        self._control_point = Characteristic(
            UUID.from_16_bits(ftms.CONTROL_POINT_UUID_16),
            Characteristic.Properties.WRITE | Characteristic.Properties.INDICATE,
            Characteristic.WRITEABLE,
            CharacteristicValue(write=self._on_control_point),
        )
        services.append(
            Service(
                UUID.from_16_bits(ftms.FTMS_SERVICE_UUID_16),
                [
                    Characteristic(
                        UUID.from_16_bits(ftms.FEATURE_UUID_16),
                        Characteristic.Properties.READ,
                        Characteristic.READABLE,
                        ftms.encode_features(self.heart_rate),
                    ),
                    self._rower_data,
                    Characteristic(
                        UUID.from_16_bits(ftms.TRAINING_STATUS_UUID_16),
                        Characteristic.Properties.READ | Characteristic.Properties.NOTIFY,
                        Characteristic.READABLE,
                        ftms.TRAINING_STATUS_IDLE,
                    ),
                    self._control_point,
                    self._machine_status,
                ],
            )
        )
        if self.hr_sensor is not None:
            self._hr_measurement = Characteristic(
                UUID.from_16_bits(HR_MEASUREMENT_UUID_16),
                Characteristic.Properties.NOTIFY,
                Characteristic.READABLE,
                b"",
            )
            self._hr_measurement.on("subscription", self._on_hr_subscription)
            services.append(Service(UUID.from_16_bits(advertising.HEART_RATE_SERVICE_UUID_16), [
                self._hr_measurement,
                Characteristic(UUID.from_16_bits(BODY_SENSOR_LOCATION_UUID_16), Characteristic.Properties.READ,
                               Characteristic.READABLE, bytes([BODY_SENSOR_OTHER])),
            ]))
        return services

    def _on_control_point(self, connection: Connection, value: bytes) -> None:
        request = bytes(value)
        response = ftms.control_point_response(request)
        if response is None:
            return
        log.info("FTMS control point from %s: %s -> %s", connection.peer_address, request.hex(), response.hex())
        if request[0] == ftms.CP_RESET:  # totals sent from here on count from now
            self.ftms_totals.reset(self._last_metrics or RowingMetrics())
        status = ftms.machine_status(request)
        self._spawn(self._answer_control_point(connection, response, status))

    async def _answer_control_point(self, connection: Connection, response: bytes, status: bytes | None) -> None:
        try:
            await self.device.indicate_subscriber(connection, self._control_point, response)
        except Exception as e:  # the app didn't confirm (gone, or not subscribed): the status still goes out
            log.debug("FTMS control point answer to %s not confirmed: %s", connection.peer_address, e)
        if status is not None:
            try:
                await self.device.notify_subscribers(self._machine_status, status)
            except Exception as e:
                log.debug("FTMS machine status not sent: %s", e)

    def _spawn(self, coro) -> asyncio.Task:
        """A task kept until it finishes (asyncio holds only a weak reference to it)."""
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # ------------------------------------------------------------ lifecycle

    async def __aenter__(self) -> "BridgePeripheral":
        self._transport = await open_transport(self.transport_spec)
        # The GAP Device Name is shared by all the virtual devices. iOS shows it after
        # connecting, so it carries the fitness name that Peloton displays.
        self.device = Device.with_hci(
            self.fitness_name, Address(self.clone_address), self._transport.source, self._transport.sink
        )
        self.device.config.keystore = f"JsonKeyStore:{KEYS_FILE}"  # read at power_on
        services = self._build_services()
        self.device.add_services(services)
        self._install_views(services)  # by address; with one combined advertisement nothing is hidden
        self.device.on("connection", self._on_connection)
        await self.device.power_on()

        try:
            await self._start_advertising_sets()
        except Exception as exc:  # noqa: BLE001 - controller or Bumble without extended advertising
            log.warning("Extended advertising unavailable (%s); falling back to one combined "
                        "advertisement named %r", exc, self.clone_name)
            self._legacy_advertising = True
            if self.hr_sensor:
                log.warning("Heart-rate sensor not offered: it needs extended advertising")
                self.hr_sensor = None
            adv, scan_rsp = advertising.combined(self.clone_name, self.manufacturer_data)
            self.device.advertising_data = adv
            self.device.scan_response_data = scan_rsp
            self.device.advertising_interval_min = ADVERTISING_INTERVAL_MS
            self.device.advertising_interval_max = ADVERTISING_INTERVAL_MS
            await self._update_advertising()

        self._tasks.append(asyncio.create_task(self._forward_loop()))
        return self

    async def _start_advertising_sets(self) -> None:
        params = AdvertisingParameters(
            advertising_event_properties=AdvertisingEventProperties(
                is_connectable=True, is_scannable=True, is_legacy=True
            ),
            primary_advertising_interval_min=ADVERTISING_INTERVAL_MS,
            primary_advertising_interval_max=ADVERTISING_INTERVAL_MS,
        )
        sets = (
            ("SmartRow app", self.clone_address, self.clone_name,
             advertising.smartrow(self.clone_name, self.manufacturer_data)),
            ("fitness apps", self.fitness_address, self.fitness_name,
             advertising.fitness(self.fitness_name)),
        ) + ((("fitness apps' heart rate", self.hr_sensor[0], self.hr_sensor[1],
               advertising.heart_rate(self.hr_sensor[1])),) if self.hr_sensor else ())
        for audience, address, name, (adv, scan_rsp) in sets:
            await self.device.create_advertising_set(
                advertising_parameters=params,
                random_address=Address(address),
                advertising_data=adv,
                scan_response_data=scan_rsp,
                auto_restart=True,
            )
            log.info("Advertising %r at %s for the %s", name, address, audience)
        if not self.manufacturer_data:
            log.warning("Pulley ID (manufacturer data) is NOT advertised - SRB_ADVERTISE_PULLEY_ID=0 test mode")

    async def __aexit__(self, *exc) -> None:
        for task in self._tasks:
            task.cancel()
        if self._transport is not None:
            await self._transport.close()

    def _on_connection(self, connection: Connection) -> None:
        own = str(getattr(connection, "self_address", "")).upper()
        if own.startswith(self.clone_address.upper()):
            target = f"to {self.clone_name!r}"
        elif own.startswith(self.fitness_address.upper()):
            target = f"to {self.fitness_name!r}"
        elif self.hr_sensor and own.startswith(self.hr_sensor[0].upper()):
            target = f"to {self.hr_sensor[1]!r}"
        else:
            target = f"at {own or 'unknown address'}"
        log.info("Central connected %s: %s (connection 0x%04X)", target, connection.peer_address, connection.handle)

        def on_disconnection(reason: int) -> None:
            log.info("Central disconnected: %s (reason 0x%02X)", connection.peer_address, reason)
            self._tablet_connections.discard(connection.handle)
            self._fitness_connections.discard(connection.handle)
            self._hr_connections.discard(connection.handle)
            if self._legacy_advertising:
                self._spawn(self._update_advertising())

        connection.on("disconnection", on_disconnection)
        _log_security(connection)
        if self._legacy_advertising:
            self._spawn(self._update_advertising())

    async def _update_advertising(self) -> None:
        """Fallback mode: advertise whenever fewer than two centrals are attached."""
        await asyncio.sleep(0.2)  # let the controller settle after a (dis)connection
        want = len(self.device.connections) < MAX_CONNECTIONS
        try:
            if want and not self.device.is_advertising:
                await self.device.start_advertising(auto_restart=False)
            elif not want and self.device.is_advertising:
                await self.device.stop_advertising()
        except Exception as exc:  # noqa: BLE001
            log.warning("Advertising update failed: %s", exc)

    # ---------------------------------------------------------------- data

    def forward_notification(self, pulley_handle: int, data: bytes) -> None:
        """Queue a raw pulley notification for the clone, preserving order."""
        char = self._clone_by_handle.get(pulley_handle)
        if char is not None:
            self._forward_queue.put_nowait((char, data))

    async def _forward_loop(self) -> None:
        while True:
            char, data = await self._forward_queue.get()
            try:
                if char.properties & Characteristic.Properties.NOTIFY:
                    await self.device.notify_subscribers(char, data)
                else:
                    await self.device.indicate_subscribers(char, data)
                if self._tablet_connections:
                    self.forwarded_to_smartrow += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("Forwarding to SmartRow app failed: %s", exc)

    async def publish_heart_rate(self, bpm: int) -> None:
        """The strap's latest reading as a standard Heart Rate Measurement (flags: 8-bit value,
        sensor contact supported and detected)."""
        if self._hr_measurement is None or not 0 < bpm < 256:
            return
        await self.device.notify_subscribers(self._hr_measurement, bytes([0x06, bpm]))
        if self._hr_connections:
            self.hr_updates_sent += 1

    async def publish_rower_data(self, metrics: RowingMetrics) -> None:
        self._last_metrics = metrics
        sent = self.ftms_totals.view(metrics, carry_over=self.fitness_connected)
        await self.device.notify_subscribers(self._rower_data, ftms.encode_rower_data(sent, self.heart_rate))
        if self._fitness_connections:
            self.ftms_updates_sent += 1


def _log_security(connection: Connection) -> None:
    """Log pairing and encryption on a connection: no app is known to pair with the bridge, so if
    one starts to (Peloton after an update, say), the log shows who, and whether it worked."""
    peer = connection.peer_address
    connection.on("pairing_start", lambda: log.info("Pairing started by %s", peer))
    connection.on("pairing", lambda keys: log.info("Paired with %s (keys saved, kept across restarts)", peer))
    connection.on("pairing_failure", lambda reason: log.warning("Pairing with %s failed (reason %s)", peer, reason))
    connection.on("connection_encryption_change",
                  lambda: log.info("Connection to %s is now %s", peer,
                                   "encrypted" if getattr(connection, "is_encrypted", True) else "not encrypted"))
    connection.on("connection_encryption_failure",
                  lambda error: log.warning("Encryption with %s failed (%s): it may hold an old key; "
                                            "forget the device on it and pair again", peer, error))
