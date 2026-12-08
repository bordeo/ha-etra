"""Coordinator aggregation and error mapping."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.etra.api import (
    EtraAuthError,
    EtraConnectionError,
    parse_bills,
    parse_containers,
    parse_disposals,
    parse_meters,
    parse_readings,
    parse_summaries,
    parse_supplies,
)
from custom_components.etra.const import ROME
from custom_components.etra.coordinator import (
    EtraCoordinator,
    build_supply_state,
    normalize_scan_interval,
)

YEAR = 2026


class _Entry:
    def __init__(self, options: dict | None = None) -> None:
        self.options = options or {}
        self.entry_id = "entry-1"
        self.title = "ETRA"

    def async_on_unload(self, func):  # noqa: ANN001
        return func


class StubClient:
    def __init__(self, supplies, **payloads) -> None:
        self._supplies = supplies
        self._payloads = payloads
        self.calls: list[tuple] = []

    async def async_get_supplies(self):
        self.calls.append(("supplies",))
        if isinstance(self._supplies, Exception):
            raise self._supplies
        return self._supplies

    async def async_get_water_readings(self, uid):
        self.calls.append(("readings", uid))
        return self._payloads.get("readings", [])

    async def async_get_water_meters(self, uid):
        self.calls.append(("meters", uid))
        return self._payloads.get("meters", [])

    async def async_get_bills(self, uid):
        self.calls.append(("bills", uid))
        return self._payloads.get("bills", [])

    async def async_get_waste_disposals(self, uid):
        self.calls.append(("disposals", uid))
        return self._payloads.get("disposals", [])

    async def async_get_waste_containers(self, uid):
        self.calls.append(("containers", uid))
        return self._payloads.get("containers", [])

    async def async_get_waste_disposal_summary(self, uid):
        self.calls.append(("summary", uid))
        return self._payloads.get("summary", [])


def _coordinator(client, options=None) -> EtraCoordinator:
    return EtraCoordinator(MagicMock(), _Entry(options), client)  # type: ignore[arg-type]


def test_normalize_scan_interval() -> None:
    assert normalize_scan_interval(6) == 6
    assert normalize_scan_interval("1") == 1
    assert normalize_scan_interval(0) == 1
    assert normalize_scan_interval(48) == 24
    assert normalize_scan_interval("nope") == 6


def _sample_payloads():
    readings = parse_readings(
        {
            "data": [
                {
                    "readTimestamp": "2026-01-01T00:00:00Z",
                    "readValue": 100,
                    "consumptionValue": 2,
                    "readType": "SELF_READ",
                    "readExecutor": "Old",
                    "meterNumber": 1,
                },
                {
                    "readTimestamp": "2026-03-13T12:00:00Z",
                    "readValue": 120.5,
                    "consumptionValue": 4.5,
                    "readType": "ADVANCE",
                    "readExecutor": "ETRA",
                    "meterNumber": 55,
                },
            ]
        }
    )
    meters = parse_meters(
        {"data": [{"meterNumber": 55, "serialNumber": "SN-TEST-1"}, {"meterNumber": 1, "serialNumber": "OLD"}]}
    )
    bills = parse_bills(
        {
            "data": [
                {
                    "documentNumber": "OLD",
                    "amount": "10,00",
                    "emissionDate": "2025-01-01T00:00:00Z",
                    "expirationDate": "2025-02-01",
                    "paymentStatus": "PAID",
                    "paymentType": "BANK_TRANSFER",
                },
                {
                    "documentNumber": "DOC-9",
                    "amount": "1.234,56 €",
                    "emissionDate": "2026-03-01T00:00:00Z",
                    "expirationDate": "2026-04-30",
                    "paymentStatus": "UNPAID",
                    "paymentType": "POSTAL",
                    "installments": [{"number": "1", "amount": "1.234,56", "paymentStatus": "UNPAID"}],
                },
            ]
        }
    )
    disposals = parse_disposals(
        {
            "data": [
                {
                    "disposalDate": "2025-12-31T23:30:00Z",
                    "waste": {"code": "SECCO", "description": "Secco"},
                    "container": {"volume": "120", "description": "SECCO 120"},
                },
                {
                    "disposalDate": "2026-06-01T08:00:00Z",
                    "waste": {"code": "SECCO", "description": "Secco residuo"},
                    "container": {"volume": "30.9", "description": "SECCO 30"},
                },
                {
                    "disposalDate": "2025-06-01T08:00:00Z",
                    "waste": {"code": "SECCO", "description": "Secco"},
                    "container": {"volume": "999", "description": "old"},
                },
                {
                    "disposalDate": "2026-07-02T07:15:00Z",
                    "waste": {"code": "UMIDO", "description": "Organico"},
                    "container": {"volume": "10", "description": "UMIDO 10"},
                },
            ]
        }
    )
    containers = parse_containers(
        {
            "data": [
                {
                    "containerId": "c-active",
                    "description": "SECCO 120",
                    "volume": "120",
                    "frequency": "SETTIMANALE",
                    "waste": {"code": "SECCO", "description": "Secco"},
                    "activationDate": "2024-01-01T00:00:00Z",
                },
                {
                    "containerId": "c-ceased",
                    "description": "UMIDO 10",
                    "volume": "10",
                    "waste": {"code": "UMIDO"},
                    "ceasedDate": "2025-01-01T00:00:00Z",
                },
            ]
        }
    )
    summaries = parse_summaries(
        {
            "data": [
                {
                    "year": "2026",
                    "supplyCode": "R-200",
                    "exceedingLiters": 10,
                    "missingLiters": 0,
                    "socialWasteAllowance": False,
                    "disposalVolume": 150,
                }
            ]
        }
    )
    return readings, meters, bills, disposals, containers, summaries


def test_build_supply_state_water_and_waste() -> None:
    readings, meters, bills, disposals, containers, summaries = _sample_payloads()
    water = parse_supplies(
        {
            "data": [
                {
                    "uid": "supply-water-1",
                    "code": "W-100",
                    "status": "active",
                    "category": "DOMESTICO",
                    "supplyType": {"code": "sicc", "domainId": "ASE-IDR-1", "description": "Idrico"},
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
                    "status": "attivo",
                    "supplyType": {"domainId": "ASE-AMB-2", "description": "Rifiuti"},
                }
            ]
        }
    )[0]

    water_state = build_supply_state(
        water, readings=readings, meters=meters, bills=bills, year=YEAR
    )
    assert water_state.water_reading == 120.5
    assert water_state.water_consumption == 4.5
    assert water_state.water_reading_date == datetime(2026, 3, 13, tzinfo=ROME).date()
    assert water_state.water_reading_attributes["meter_serial"] == "SN-TEST-1"
    assert water_state.water_reading_attributes["read_type"] == "ADVANCE"
    assert water_state.water_reading_attributes["read_executor"] == "ETRA"
    assert water_state.water_reading_attributes["last_consumption_m3"] == 4.5
    assert water_state.bill_amount == 1234.56
    assert water_state.bill_due == datetime(2026, 4, 30, tzinfo=ROME).date()
    assert water_state.bill_status == "unpaid"
    assert water_state.bill_attributes["document_number"] == "DOC-9"
    assert water_state.bill_attributes["payment_type"] == "postal"
    assert water_state.bill_attributes["installments"][0]["number"] == "1"

    empty = build_supply_state(water, readings=[], meters=[], bills=[], year=YEAR)
    assert empty.water_reading is None
    assert empty.water_consumption is None
    assert empty.water_reading_date is None
    assert empty.bill_amount is None
    assert empty.bill_attributes == {}

    waste_state = build_supply_state(
        waste,
        bills=bills,
        disposals=disposals,
        containers=containers,
        summaries=summaries,
        year=YEAR,
    )
    # 2025-12-31 23:30 UTC is already 2026 in Rome, plus the June emptying.
    assert waste_state.secco_emptyings == 2
    assert waste_state.secco_volume_l == 120 + 30
    assert waste_state.secco_emptyings_attributes["year"] == YEAR
    assert len(waste_state.secco_emptyings_attributes["emptyings"]) == 2
    assert "disposal_summary" in waste_state.secco_volume_attributes
    assert waste_state.secco_volume_attributes["disposal_summary"][0]["exceeding_liters"] == 10
    assert waste_state.last_emptying == datetime(2026, 7, 2, 9, 15, tzinfo=ROME)
    assert waste_state.last_emptying_attributes["waste_type"] == "Organico"
    assert waste_state.last_emptying_attributes["container_description"] == "UMIDO 10"
    assert waste_state.last_emptying_attributes["volume_l"] == 10
    assert waste_state.last_emptying.tzinfo is not None
    assert waste_state.last_emptying.tzinfo.key == "Europe/Rome"
    assert waste_state.active_containers == 1
    assert len(waste_state.containers_attributes["containers"]) == 2

    no_summary = build_supply_state(
        waste, disposals=[], containers=[], summaries=[], bills=[], year=YEAR
    )
    assert no_summary.secco_emptyings == 0
    assert no_summary.secco_volume_l == 0
    assert "disposal_summary" not in no_summary.secco_volume_attributes
    assert no_summary.last_emptying is None
    assert no_summary.active_containers == 0


async def test_coordinator_filters_inactive_and_aggregates() -> None:
    readings, meters, bills, disposals, containers, summaries = _sample_payloads()
    supplies = parse_supplies(
        {
            "data": [
                {
                    "uid": "supply-water-1",
                    "code": "W-100",
                    "status": "active",
                    "supplyType": {"domainId": "ASE-IDR-1"},
                },
                {
                    "uid": "supply-waste-1",
                    "code": "R-200",
                    "status": "attivo",
                    "supplyType": {"domainId": "ASE-AMB-2"},
                },
                {
                    "uid": "supply-old",
                    "code": "R-OLD",
                    "status": "cessato",
                    "supplyType": {"domainId": "ASE-AMB-2"},
                },
            ]
        }
    )
    client = StubClient(
        supplies,
        readings=readings,
        meters=meters,
        bills=bills,
        disposals=disposals,
        containers=containers,
        summary=summaries,
    )
    data = await _coordinator(client)._async_update_data()
    assert set(data) == {"supply-water-1", "supply-waste-1"}
    assert data["supply-water-1"].water_reading == 120.5
    assert data["supply-waste-1"].secco_emptyings == 2
    assert ("disposals", "supply-old") not in client.calls

    included = await _coordinator(
        client, {"include_inactive": True}
    )._async_update_data()
    assert "supply-old" in included


async def test_coordinator_auth_and_network_errors() -> None:
    auth = StubClient(EtraAuthError("Authentication failed"))
    with pytest.raises(ConfigEntryAuthFailed):
        await _coordinator(auth)._async_update_data()

    offline = StubClient(EtraConnectionError("Unable to reach ETRA"))
    with pytest.raises(UpdateFailed):
        await _coordinator(offline)._async_update_data()


def test_entry_options_drive_interval() -> None:
    coordinator = _coordinator(SimpleNamespace(), {"scan_interval": 12})
    assert coordinator.update_interval.total_seconds() == 12 * 3600
