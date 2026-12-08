"""Data coordinator for ETRA supplies."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    Bill,
    Container,
    Disposal,
    DisposalSummary,
    EtraAuthError,
    EtraClient,
    EtraError,
    Meter,
    MeterRead,
    Supply,
)
from .const import (
    CONF_INCLUDE_INACTIVE,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
    MAX_SCAN_INTERVAL_HOURS,
    MIN_SCAN_INTERVAL_HOURS,
    PAYMENT_STATUS_OPTIONS,
    ROME,
)

_LOGGER = logging.getLogger(__name__)
_KNOWN_PAYMENT_STATUS = frozenset(PAYMENT_STATUS_OPTIONS)


@dataclass(slots=True)
class SupplyState:
    """Sensor-ready snapshot of one supply."""

    supply: Supply
    water_reading: float | None = None
    water_reading_attributes: dict[str, Any] = field(default_factory=dict)
    water_consumption: float | None = None
    water_reading_date: date | None = None
    bill_amount: float | None = None
    bill_attributes: dict[str, Any] = field(default_factory=dict)
    bill_due: date | None = None
    bill_status: str | None = None
    secco_emptyings: int | None = None
    secco_emptyings_attributes: dict[str, Any] = field(default_factory=dict)
    secco_volume_l: int | None = None
    secco_volume_attributes: dict[str, Any] = field(default_factory=dict)
    last_emptying: datetime | None = None
    last_emptying_attributes: dict[str, Any] = field(default_factory=dict)
    active_containers: int | None = None
    containers_attributes: dict[str, Any] = field(default_factory=dict)


def normalize_scan_interval(value: Any) -> int:
    """Clamp the configured interval to the supported range."""
    try:
        hours = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SCAN_INTERVAL_HOURS
    return min(MAX_SCAN_INTERVAL_HOURS, max(MIN_SCAN_INTERVAL_HOURS, hours))


def include_inactive_supplies(options: Mapping[str, Any]) -> bool:
    """Return whether inactive supplies should be polled."""
    return bool(options.get(CONF_INCLUDE_INACTIVE, False))


def build_supply_state(
    supply: Supply,
    *,
    readings: list[MeterRead] | None = None,
    meters: list[Meter] | None = None,
    bills: list[Bill] | None = None,
    disposals: list[Disposal] | None = None,
    containers: list[Container] | None = None,
    summaries: list[DisposalSummary] | None = None,
    year: int | None = None,
) -> SupplyState:
    """Aggregate endpoint payloads into sensor values."""
    state = SupplyState(supply=supply)
    _apply_bill(state, bills or [])
    if supply.kind == "water":
        _apply_water(state, readings or [], meters or [])
    elif supply.kind == "waste":
        _apply_waste(
            state,
            disposals or [],
            containers or [],
            summaries or [],
            year if year is not None else datetime.now(ROME).year,
        )
    return state


class EtraCoordinator(DataUpdateCoordinator[dict[str, SupplyState]]):
    """Poll every selected supply."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: EtraClient,
    ) -> None:
        self.client = client
        self.entry = entry
        interval = normalize_scan_interval(
            entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_HOURS)
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=interval),
        )

    async def _async_update_data(self) -> dict[str, SupplyState]:
        try:
            supplies = await self.client.async_get_supplies()
            selected = [
                supply
                for supply in supplies
                if include_inactive_supplies(self.entry.options) or supply.active
            ]
            if supplies and not selected:
                _LOGGER.debug(
                    "ETRA returned only inactive supplies; enable the option to show them"
                )
            states: dict[str, SupplyState] = {}
            for supply in selected:
                states[supply.uid] = await self._load_supply(supply)
        except EtraAuthError as err:
            raise ConfigEntryAuthFailed("Authentication failed") from err
        except EtraError as err:
            raise UpdateFailed("Unable to refresh ETRA data") from err
        return states

    async def _load_supply(self, supply: Supply) -> SupplyState:
        readings: list[MeterRead] = []
        meters: list[Meter] = []
        disposals: list[Disposal] = []
        containers: list[Container] = []
        summaries: list[DisposalSummary] = []
        if supply.kind == "water":
            readings = await self.client.async_get_water_readings(supply.uid)
            meters = await self.client.async_get_water_meters(supply.uid)
        elif supply.kind == "waste":
            disposals = await self.client.async_get_waste_disposals(supply.uid)
            containers = await self.client.async_get_waste_containers(supply.uid)
            summaries = await self.client.async_get_waste_disposal_summary(supply.uid)
        bills = await self.client.async_get_bills(supply.uid)
        return build_supply_state(
            supply,
            readings=readings,
            meters=meters,
            bills=bills,
            disposals=disposals,
            containers=containers,
            summaries=summaries,
        )


def _apply_water(
    state: SupplyState,
    readings: list[MeterRead],
    meters: list[Meter],
) -> None:
    reading = _latest_reading(readings)
    if reading is None:
        return
    state.water_reading = reading.read_value
    state.water_consumption = reading.consumption_value
    state.water_reading_date = _as_date(reading.read_at)
    state.water_reading_attributes = {
        "read_date": _iso_datetime(reading.read_at),
        "read_type": reading.read_type,
        "read_executor": reading.read_executor,
        "meter_serial": _meter_serial(reading, meters),
        "last_consumption_m3": reading.consumption_value,
    }


def _apply_waste(
    state: SupplyState,
    disposals: list[Disposal],
    containers: list[Container],
    summaries: list[DisposalSummary],
    year: int,
) -> None:
    secco = [
        item
        for item in disposals
        if _is_secco(item) and _disposal_in_year(item, year)
    ]
    secco.sort(key=lambda item: item.disposed_at or datetime.min.replace(tzinfo=ROME))
    latest_secco = secco[-1] if secco else None
    state.secco_emptyings = len(secco)
    state.secco_emptyings_attributes = {
        "year": year,
        "last_emptying_date": _iso_datetime(latest_secco.disposed_at) if latest_secco else None,
        "emptyings": [
            {
                "date": _iso_datetime(item.disposed_at),
                "volume_l": item.volume_l,
                "container_description": item.container_description,
                "waste_type": item.waste_description or item.waste_code,
            }
            for item in reversed(secco)
        ],
    }
    state.secco_volume_l = sum(item.volume_l or 0 for item in secco)
    volume_attributes: dict[str, Any] = {"year": year}
    if summaries:
        volume_attributes["disposal_summary"] = [item.as_dict() for item in summaries]
    state.secco_volume_attributes = volume_attributes

    dated = [item for item in disposals if item.disposed_at is not None]
    if dated:
        latest = max(dated, key=lambda item: item.disposed_at or datetime.min.replace(tzinfo=ROME))
        emptied_at = latest.disposed_at
        assert emptied_at is not None
        state.last_emptying = emptied_at.astimezone(ROME)
        state.last_emptying_attributes = {
            "waste_type": latest.waste_description or latest.waste_code,
            "container_description": latest.container_description,
            "volume_l": latest.volume_l,
        }

    active = [item for item in containers if item.active]
    state.active_containers = len(active)
    state.containers_attributes = {
        "containers": [_container_attribute(item) for item in containers]
    }


def _apply_bill(state: SupplyState, bills: list[Bill]) -> None:
    bill = _latest_bill(bills)
    if bill is None:
        return
    state.bill_amount = bill.amount
    state.bill_due = _as_date(bill.expiration_at)
    if bill.payment_status in _KNOWN_PAYMENT_STATUS:
        state.bill_status = bill.payment_status
    state.bill_attributes = {
        "document_number": bill.document_number,
        "emission_date": _iso_date(bill.emission_at),
        "expiration_date": _iso_date(bill.expiration_at),
        "payment_status": bill.payment_status or bill.payment_status_raw,
        "payment_type": bill.payment_type,
        "installments": bill.installments,
    }


def _latest_reading(readings: list[MeterRead]) -> MeterRead | None:
    dated = [item for item in readings if item.read_at is not None]
    if dated:
        return max(dated, key=lambda item: item.read_at or datetime.min.replace(tzinfo=ROME))
    return readings[0] if readings else None


def _latest_bill(bills: list[Bill]) -> Bill | None:
    dated = [item for item in bills if item.emission_at is not None]
    if dated:
        return max(dated, key=lambda item: item.emission_at or datetime.min.replace(tzinfo=ROME))
    return bills[0] if bills else None


def _meter_serial(reading: MeterRead, meters: list[Meter]) -> str | None:
    for meter in meters:
        if (
            reading.meter_number
            and meter.meter_number
            and str(reading.meter_number) == str(meter.meter_number)
            and meter.serial_number
        ):
            return meter.serial_number
    for meter in meters:
        if meter.serial_number:
            return meter.serial_number
    return None


def _is_secco(disposal: Disposal) -> bool:
    return "SECCO" in f"{disposal.waste_code} {disposal.waste_description}".upper()


def _disposal_in_year(disposal: Disposal, year: int) -> bool:
    """Prefer the portal's disposal year, then the Europe/Rome calendar year."""
    if disposal.year and disposal.year.isdigit():
        return int(disposal.year) == year
    return disposal.disposed_at is not None and _in_year(disposal.disposed_at, year)


def _in_year(moment: datetime, year: int) -> bool:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ROME)
    return moment.astimezone(ROME).year == year


def _as_date(moment: datetime | None) -> date | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ROME)
    return moment.astimezone(ROME).date()


def _iso_date(moment: datetime | None) -> str | None:
    value = _as_date(moment)
    return value.isoformat() if value else None


def _iso_datetime(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ROME)
    return moment.astimezone(ROME).isoformat()


def _container_attribute(container: Container) -> dict[str, Any]:
    return {
        "container_id": container.container_id,
        "description": container.description,
        "volume_l": container.volume_l,
        "waste_type": container.waste_description or container.waste_code,
        "frequency": container.frequency,
        "active": container.active,
        "activation_date": container.activation_date,
        "ceased_date": container.ceased_date,
    }
