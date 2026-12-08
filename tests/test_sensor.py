"""Sensor state and attribute calculation."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfVolume

from custom_components.etra.api import (
    parse_bills,
    parse_containers,
    parse_disposals,
    parse_meters,
    parse_readings,
    parse_summaries,
    parse_supplies,
)
from custom_components.etra.const import DOMAIN, MANUFACTURER
from custom_components.etra.coordinator import build_supply_state
from custom_components.etra.sensor import WATER_SENSORS, WASTE_SENSORS, EtraSensor


class _Coord:
    def __init__(self, data) -> None:
        self.data = data
        self.last_update_success = True


def _states():
    water = parse_supplies(
        {
            "data": [
                {
                    "uid": "supply-water-1",
                    "code": "W-100",
                    "status": "active",
                    "supplyType": {"domainId": "ASE-IDR-1", "description": "Idrico"},
                }
            ]
        }
    )[0]
    waste = parse_supplies(
        {
            "data": [
                {
                    "uid": "supply-waste-1",
                    "code": "R-200",
                    "status": "active",
                    "supplyType": {"domainId": "ASE-AMB-2", "description": "Rifiuti"},
                }
            ]
        }
    )[0]
    readings = parse_readings(
        {
            "data": [
                {
                    "readTimestamp": "2026-03-13T12:00:00Z",
                    "readValue": 120.5,
                    "consumptionValue": 4.5,
                    "readType": "SELF_READ",
                    "readExecutor": "Customer",
                    "meterNumber": "55",
                }
            ]
        }
    )
    meters = parse_meters({"data": [{"meterNumber": "55", "serialNumber": "SN-TEST-1"}]})
    bills = parse_bills(
        {
            "data": [
                {
                    "documentNumber": "DOC-9",
                    "amount": "45,50 €",
                    "emissionDate": "2026-03-01",
                    "expirationDate": "2026-04-30",
                    "paymentStatus": "SURPLUS",
                    "paymentType": "BANK_TRANSFER",
                    "installments": [],
                }
            ]
        }
    )
    disposals = parse_disposals(
        {
            "data": [
                {
                    "disposalDate": "2026-06-16T07:50:00Z",
                    "waste": {"code": "SECCO", "description": "Secco"},
                    "container": {"volume": "120", "description": "SECCO 120"},
                }
            ]
        }
    )
    containers = parse_containers(
        {
            "data": [
                {
                    "containerId": "c1",
                    "description": "SECCO 120",
                    "volume": "120",
                    "frequency": "SETTIMANALE",
                    "waste": {"code": "SECCO", "description": "Secco"},
                }
            ]
        }
    )
    summaries = parse_summaries(
        {
            "data": [
                {
                    "year": "2026",
                    "supplyCode": "R-200",
                    "exceedingLiters": 1,
                    "missingLiters": 2,
                    "socialWasteAllowance": True,
                    "disposalVolume": 120,
                }
            ]
        }
    )
    return {
        water.uid: build_supply_state(
            water, readings=readings, meters=meters, bills=bills, year=2026
        ),
        waste.uid: build_supply_state(
            waste,
            bills=bills,
            disposals=disposals,
            containers=containers,
            summaries=summaries,
            year=2026,
        ),
    }


def _sensor(coord, uid, descriptions, key):
    description = next(item for item in descriptions if item.key == key)
    return EtraSensor(coord, uid, description)  # type: ignore[arg-type]


def test_water_sensors() -> None:
    data = _states()
    coord = _Coord(data)
    reading = _sensor(coord, "supply-water-1", WATER_SENSORS, "water_reading")
    consumption = _sensor(coord, "supply-water-1", WATER_SENSORS, "water_consumption")
    read_date = _sensor(coord, "supply-water-1", WATER_SENSORS, "water_reading_date")
    amount = _sensor(coord, "supply-water-1", WATER_SENSORS, "bill_amount")
    due = _sensor(coord, "supply-water-1", WATER_SENSORS, "bill_due_date")
    status = _sensor(coord, "supply-water-1", WATER_SENSORS, "bill_payment_status")

    assert reading.native_value == 120.5
    assert reading.device_class == SensorDeviceClass.WATER
    assert reading.state_class == SensorStateClass.TOTAL_INCREASING
    assert reading.native_unit_of_measurement == UnitOfVolume.CUBIC_METERS
    assert reading.extra_state_attributes == {
        "read_date": reading.extra_state_attributes["read_date"],
        "read_type": "SELF_READ",
        "read_executor": "Customer",
        "meter_serial": "SN-TEST-1",
        "last_consumption_m3": 4.5,
    }
    assert consumption.native_value == 4.5
    assert consumption.device_class == SensorDeviceClass.VOLUME
    assert consumption.state_class is None
    assert consumption.native_unit_of_measurement == UnitOfVolume.CUBIC_METERS
    assert read_date.device_class == SensorDeviceClass.DATE
    assert read_date.native_value == datetime.fromisoformat("2026-03-13").date()
    assert amount.native_value == 45.5
    assert amount.device_class == SensorDeviceClass.MONETARY
    assert amount.native_unit_of_measurement == "EUR"
    assert amount.extra_state_attributes["document_number"] == "DOC-9"
    assert amount.extra_state_attributes["emission_date"] == "2026-03-01"
    assert amount.extra_state_attributes["expiration_date"] == "2026-04-30"
    assert amount.extra_state_attributes["payment_status"] == "surplus"
    assert amount.extra_state_attributes["payment_type"] == "bank_transfer"
    assert amount.extra_state_attributes["installments"] == []
    assert due.native_value == datetime.fromisoformat("2026-04-30").date()
    assert due.device_class == SensorDeviceClass.DATE
    assert status.native_value == "surplus"
    assert status.device_class == SensorDeviceClass.ENUM
    assert status.options == ["paid", "unpaid", "surplus"]
    assert reading.device_info["name"] == "ETRA Water W-100"
    assert reading.device_info["manufacturer"] == MANUFACTURER
    assert reading.device_info["identifiers"] == {(DOMAIN, "supply-water-1")}
    assert reading.unique_id == "supply-water-1_water_reading"


def test_waste_sensors() -> None:
    data = _states()
    coord = _Coord(data)
    emptyings = _sensor(coord, "supply-waste-1", WASTE_SENSORS, "secco_emptyings")
    volume = _sensor(coord, "supply-waste-1", WASTE_SENSORS, "secco_volume")
    last = _sensor(coord, "supply-waste-1", WASTE_SENSORS, "last_emptying")
    containers = _sensor(coord, "supply-waste-1", WASTE_SENSORS, "active_containers")

    assert emptyings.native_value == 1
    assert emptyings.state_class == SensorStateClass.TOTAL_INCREASING
    assert emptyings.extra_state_attributes["year"] == 2026
    assert emptyings.extra_state_attributes["emptyings"][0]["volume_l"] == 120
    assert volume.native_value == 120
    assert volume.state_class == SensorStateClass.TOTAL_INCREASING
    assert volume.native_unit_of_measurement == UnitOfVolume.LITERS
    assert volume.extra_state_attributes["disposal_summary"][0]["social_waste_allowance"] is True
    assert last.device_class == SensorDeviceClass.TIMESTAMP
    assert last.native_value == datetime.fromisoformat("2026-06-16T09:50:00+02:00")
    assert last.native_value.tzinfo.key == "Europe/Rome"
    assert last.extra_state_attributes == {
        "waste_type": "Secco",
        "container_description": "SECCO 120",
        "volume_l": 120,
    }
    assert containers.native_value == 1
    assert containers.entity_category == EntityCategory.DIAGNOSTIC
    assert containers.extra_state_attributes["containers"][0]["container_id"] == "c1"
    assert containers.device_info["name"] == "ETRA Waste R-200"


def test_empty_lists_leave_unknown_states() -> None:
    water = parse_supplies(
        {"data": [{"uid": "supply-water-1", "code": "W-100", "supplyType": {"domainId": "ASE-IDR-1"}}]}
    )[0]
    waste = parse_supplies(
        {"data": [{"uid": "supply-waste-1", "code": "R-200", "supplyType": {"domainId": "ASE-AMB-2"}}]}
    )[0]
    coord = _Coord(
        {
            water.uid: build_supply_state(water, readings=[], meters=[], bills=[], year=2026),
            waste.uid: build_supply_state(
                waste, disposals=[], containers=[], summaries=[], bills=[], year=2026
            ),
        }
    )
    reading = _sensor(coord, water.uid, WATER_SENSORS, "water_reading")
    amount = _sensor(coord, water.uid, WATER_SENSORS, "bill_amount")
    volume = _sensor(coord, waste.uid, WASTE_SENSORS, "secco_volume")
    last = _sensor(coord, waste.uid, WASTE_SENSORS, "last_emptying")
    assert reading.native_value is None
    assert reading.extra_state_attributes == {}
    assert amount.native_value is None
    assert volume.native_value == 0
    assert "disposal_summary" not in volume.extra_state_attributes
    assert last.native_value is None
    assert last.extra_state_attributes == {}
