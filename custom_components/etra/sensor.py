"""Sensors for ETRA water and waste supplies."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION, DOMAIN, MANUFACTURER, PAYMENT_STATUS_OPTIONS
from .coordinator import EtraCoordinator, SupplyState

_PORTAL_URL = "https://www.etraspa.it/sportello-online/"


@dataclass(frozen=True, kw_only=True)
class EtraSensorDescription(SensorEntityDescription):
    """Describe one ETRA sensor."""

    value_fn: Callable[[SupplyState], object]
    attributes_fn: Callable[[SupplyState], dict[str, object]] | None = None


def _device_info(state: SupplyState) -> DeviceInfo:
    supply = state.supply
    label = "Water" if supply.kind == "water" else "Waste"
    code = " ".join(supply.code.split()) or supply.uid
    model = supply.supply_type_description or supply.category or None
    return DeviceInfo(
        identifiers={(DOMAIN, supply.uid)},
        manufacturer=MANUFACTURER,
        name=f"ETRA {label} {code}",
        model=model,
        configuration_url=_PORTAL_URL,
    )


class EtraSensor(CoordinatorEntity[EtraCoordinator], SensorEntity):
    """A sensor backed by one supply snapshot."""

    _attr_has_entity_name = True
    _attr_attribution = ATTRIBUTION
    entity_description: EtraSensorDescription

    def __init__(
        self,
        coordinator: EtraCoordinator,
        uid: str,
        description: EtraSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._uid = uid
        state = coordinator.data[uid]
        self._attr_unique_id = f"{uid}_{description.key}"
        self._attr_device_info = _device_info(state)

    @property
    def available(self) -> bool:
        data = self.coordinator.data
        return super().available and data is not None and self._uid in data

    @property
    def native_value(self) -> object:
        state = self._state()
        if state is None:
            return None
        return self.entity_description.value_fn(state)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        state = self._state()
        attributes = self.entity_description.attributes_fn
        if state is None or attributes is None:
            return {}
        return attributes(state)

    def _state(self) -> SupplyState | None:
        data = self.coordinator.data
        if not data:
            return None
        return data.get(self._uid)


_BILL_SENSORS: tuple[EtraSensorDescription, ...] = (
    EtraSensorDescription(
        key="bill_amount",
        translation_key="bill_amount",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
        icon="mdi:cash",
        value_fn=lambda state: state.bill_amount,
        attributes_fn=lambda state: state.bill_attributes,
    ),
    EtraSensorDescription(
        key="bill_due_date",
        translation_key="bill_due_date",
        device_class=SensorDeviceClass.DATE,
        icon="mdi:calendar-clock",
        value_fn=lambda state: state.bill_due,
    ),
    EtraSensorDescription(
        key="bill_payment_status",
        translation_key="bill_payment_status",
        device_class=SensorDeviceClass.ENUM,
        options=list(PAYMENT_STATUS_OPTIONS),
        icon="mdi:credit-card-check-outline",
        value_fn=lambda state: state.bill_status,
        attributes_fn=lambda state: state.bill_attributes,
    ),
)

WATER_SENSORS: tuple[EtraSensorDescription, ...] = (
    EtraSensorDescription(
        key="water_reading",
        translation_key="water_reading",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        icon="mdi:gauge",
        value_fn=lambda state: state.water_reading,
        attributes_fn=lambda state: state.water_reading_attributes,
    ),
    EtraSensorDescription(
        key="water_consumption",
        translation_key="water_consumption",
        # Period consumption between readings, not a running total.
        # VOLUME rejects state_class measurement; HA allows None, total, or total_increasing.
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        icon="mdi:water-plus",
        value_fn=lambda state: state.water_consumption,
    ),
    EtraSensorDescription(
        key="water_reading_date",
        translation_key="water_reading_date",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda state: state.water_reading_date,
    ),
    *_BILL_SENSORS,
)

WASTE_SENSORS: tuple[EtraSensorDescription, ...] = (
    EtraSensorDescription(
        key="secco_emptyings",
        translation_key="secco_emptyings",
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=0,
        icon="mdi:trash-can-outline",
        value_fn=lambda state: state.secco_emptyings,
        attributes_fn=lambda state: state.secco_emptyings_attributes,
    ),
    EtraSensorDescription(
        key="secco_volume",
        translation_key="secco_volume",
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_display_precision=0,
        icon="mdi:barrel",
        value_fn=lambda state: state.secco_volume_l,
        attributes_fn=lambda state: state.secco_volume_attributes,
    ),
    EtraSensorDescription(
        key="last_emptying",
        translation_key="last_emptying",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:delete-clock",
        value_fn=lambda state: state.last_emptying,
        attributes_fn=lambda state: state.last_emptying_attributes,
    ),
    EtraSensorDescription(
        key="active_containers",
        translation_key="active_containers",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:delete-variant",
        value_fn=lambda state: state.active_containers,
        attributes_fn=lambda state: state.containers_attributes,
    ),
    *_BILL_SENSORS,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create sensors for the supplies discovered by the coordinator."""
    coordinator: EtraCoordinator = hass.data[DOMAIN][entry.entry_id]
    added: set[str] = set()

    def _async_add_supplies() -> None:
        fresh: list[EtraSensor] = []
        for uid, state in (coordinator.data or {}).items():
            if uid in added:
                continue
            added.add(uid)
            descriptions = WATER_SENSORS if state.supply.kind == "water" else WASTE_SENSORS
            fresh.extend(EtraSensor(coordinator, uid, description) for description in descriptions)
        if fresh:
            async_add_entities(fresh)

    _async_add_supplies()
    entry.async_on_unload(coordinator.async_add_listener(_async_add_supplies))
