"""Tests for the ETRA Sportello client, login, and parsers."""

from __future__ import annotations

import base64
from hashlib import sha256
import logging
import time

import pytest

from custom_components.etra.api import (
    EtraApiError,
    EtraAuthError,
    EtraClient,
    _payload_or_error,
    classify_supply,
    extract_oauth_code,
    parse_amount,
    parse_bills,
    parse_containers,
    parse_disposals,
    parse_readings,
    parse_summaries,
    parse_supplies,
    supply_is_active,
)
from custom_components.etra.coordinator import build_supply_state
from custom_components.etra.const import (
    AUTH_URL,
    BILL_URL,
    CONTAINER_URL,
    DISPOSAL_URL,
    METER_READ_URL,
    METER_URL,
    REDIRECT_URI,
    SUMMARY_URL,
    SUPPLY_LIST_URL,
    TOKEN_URL,
)

from tests.helpers import FakeSession, html_response, json_response, redirect

USERNAME = "user@example.com"
PASSWORD = "test-password"
ACCESS = "test-access-token"
REFRESH = "test-refresh-token"
IBAN_MARKER = "TEST-IBAN-NOT-REAL"

WATER_SUPPLY = {
    "uid": "supply-water-1",
    "code": "W-100",
    "status": "active",
    "category": "DOMESTICO",
    "supplyType": {
        "code": "sicc",
        "domainId": "ASE-IDR-1",
        "description": "Idrico",
    },
    "bankInfo": {"iban": IBAN_MARKER, "bankName": "Example Bank"},
}

WASTE_SUPPLY = {
    "uid": "supply-waste-1",
    "code": "R-200",
    "status": "attivo",
    "category": "DOMESTICO",
    "supplyType": {
        "code": "sr",
        "domainId": "ASE-AMB-2",
        "description": "Rifiuti",
    },
}

LOGIN_FORM = """
<html><body>
<form id="kc-form-login"
      action="https://www.etraspa.it/idp/realms/etra/login-actions/authenticate?session_code=abc&amp;execution=def&amp;client_id=etra-web&amp;tab_id=ghi"
      method="post">
  <input name="username"/>
  <input name="password"/>
</form>
</body></html>
"""

LOGIN_ERROR = """
<html><body>
<form id="kc-form-login" action="https://www.etraspa.it/idp/realms/etra/login-actions/authenticate?session_code=abc&amp;execution=def" method="post">
  <span id="input-error" class="kc-feedback-text">Invalid username or password.</span>
</form>
</body></html>
"""


def _tokens(access: str = ACCESS) -> dict[str, object]:
    return {"access_token": access, "refresh_token": REFRESH, "expires_in": 3600}


def _seed(client: EtraClient, *, expired: bool = False, refresh: str | None = None) -> None:
    client._access_token = ACCESS
    client._refresh_token = refresh
    client._expires_at = time.monotonic() + (-5 if expired else 3600)


async def test_pkce_login_fragment_and_supply_list(caplog: pytest.LogCaptureFixture) -> None:
    """Authorization code + S256 exchanges the code and hides secrets."""
    saved: dict[str, str] = {}

    def handler(method: str, url: str, kwargs: dict) -> object:
        if method == "GET" and url.startswith(AUTH_URL):
            params = kwargs["params"]
            saved["state"] = params["state"]
            saved["challenge"] = params["code_challenge"]
            assert params["client_id"] == "etra-web"
            assert params["redirect_uri"] == REDIRECT_URI
            assert params["response_type"] == "code"
            assert params["response_mode"] == "fragment"
            assert params["scope"] == "openid profile email"
            assert params["code_challenge_method"] == "S256"
            assert params["nonce"]
            return html_response(url, LOGIN_FORM)
        if method == "POST" and "login-actions" in url:
            assert "execution=def" in url
            assert "&amp;" not in url
            assert kwargs["data"] == {"username": USERNAME, "password": PASSWORD}
            location = f"{REDIRECT_URI}#code=test-code&state={saved['state']}&session_state=sess"
            return redirect(url, location)
        if method == "POST" and url == TOKEN_URL:
            data = kwargs["data"]
            assert data["grant_type"] == "authorization_code"
            assert data["code"] == "test-code"
            assert data["redirect_uri"] == REDIRECT_URI
            assert data["client_id"] == "etra-web"
            saved["verifier"] = data["code_verifier"]
            return json_response(url, _tokens())
        if method == "GET" and url == SUPPLY_LIST_URL:
            assert kwargs["headers"]["Authorization"] == f"Bearer {ACCESS}"
            assert "password" not in kwargs["headers"]["Authorization"]
            return json_response(url, {"data": [WATER_SUPPLY]})
        raise AssertionError((method, url))

    caplog.set_level(logging.DEBUG)
    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    supplies = await client.async_get_supplies()

    digest = sha256(saved["verifier"].encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    assert saved["challenge"] == expected
    assert len(supplies) == 1
    assert supplies[0].kind == "water"
    assert supplies[0].code == "W-100"
    assert IBAN_MARKER not in repr(supplies[0])
    assert PASSWORD not in caplog.text
    assert ACCESS not in caplog.text
    assert REFRESH not in caplog.text
    assert IBAN_MARKER not in caplog.text


async def test_authorization_code_query_fallback_and_intermediate_redirect() -> None:
    """A code in the query string is accepted after an intermediate redirect."""
    saved: dict[str, str] = {}

    def handler(method: str, url: str, kwargs: dict) -> object:
        if method == "GET" and url.startswith(AUTH_URL) and "continue" not in url:
            saved["state"] = kwargs["params"]["state"]
            return html_response(url, LOGIN_FORM)
        if method == "POST" and "login-actions" in url:
            return redirect(url, "https://www.etraspa.it/idp/realms/etra/protocol/openid-connect/auth?continue=1")
        if method == "GET" and "continue=1" in url:
            location = f"{REDIRECT_URI}&code=from-query&state={saved['state']}"
            return redirect(url, location)
        if method == "POST" and url == TOKEN_URL:
            assert kwargs["data"]["code"] == "from-query"
            return json_response(url, _tokens())
        if url == SUPPLY_LIST_URL:
            return json_response(url, {"data": []})
        raise AssertionError((method, url))

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    assert await client.async_get_supplies() == []


async def test_state_mismatch_rejects_the_code() -> None:
    def handler(method: str, url: str, kwargs: dict) -> object:
        if method == "GET" and url.startswith(AUTH_URL):
            return html_response(url, LOGIN_FORM)
        if method == "POST" and "login-actions" in url:
            return redirect(url, f"{REDIRECT_URI}#code=test-code&state=not-the-state")
        raise AssertionError((method, url))

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    with pytest.raises(EtraAuthError):
        await client.async_get_supplies()


async def test_login_error_page_raises_auth_error() -> None:
    def handler(method: str, url: str, kwargs: dict) -> object:
        if method == "GET" and url.startswith(AUTH_URL):
            return html_response(url, LOGIN_FORM)
        if method == "POST" and "login-actions" in url:
            return html_response(url, LOGIN_ERROR)
        raise AssertionError((method, url))

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    with pytest.raises(EtraAuthError, match="Invalid credentials"):
        await client.async_get_supplies()


async def test_refresh_token_is_used_before_expiry() -> None:
    def handler(method: str, url: str, kwargs: dict) -> object:
        if method == "POST" and url == TOKEN_URL:
            assert kwargs["data"]["grant_type"] == "refresh_token"
            assert kwargs["data"]["refresh_token"] == REFRESH
            assert "password" not in kwargs["data"]
            return json_response(url, _tokens("refreshed-access"))
        if method == "GET" and url == SUPPLY_LIST_URL:
            assert kwargs["headers"]["Authorization"] == "Bearer refreshed-access"
            return json_response(url, {"data": [WASTE_SUPPLY]})
        raise AssertionError((method, url))

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    _seed(client, expired=True, refresh=REFRESH)
    supplies = await client.async_get_supplies()
    assert supplies[0].kind == "waste"
    assert client._access_token == "refreshed-access"


async def test_single_relogin_on_401() -> None:
    """A 401 performs one login and does not loop when the retry is also rejected."""
    logins = {"form": 0, "supplies": 0}
    state = {"value": ""}

    def handler(method: str, url: str, kwargs: dict) -> object:
        if method == "GET" and url == SUPPLY_LIST_URL:
            logins["supplies"] += 1
            return json_response(url, {"message": "unauthorized"}, status=401)
        if method == "GET" and url.startswith(AUTH_URL):
            state["value"] = kwargs["params"]["state"]
            return html_response(url, LOGIN_FORM)
        if method == "POST" and "login-actions" in url:
            logins["form"] += 1
            location = f"{REDIRECT_URI}#code=reauth-code&state={state['value']}"
            return redirect(url, location)
        if method == "POST" and url == TOKEN_URL:
            return json_response(url, _tokens("reauth-access"))
        raise AssertionError((method, url))

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    _seed(client)
    with pytest.raises(EtraAuthError):
        await client.async_get_supplies()
    assert logins["form"] == 1
    assert logins["supplies"] == 2


async def test_401_then_success_retries_once() -> None:
    calls = {"supplies": 0}
    state = {"value": ""}

    def handler(method: str, url: str, kwargs: dict) -> object:
        if method == "GET" and url == SUPPLY_LIST_URL:
            calls["supplies"] += 1
            if calls["supplies"] == 1:
                return json_response(url, {}, status=401)
            assert kwargs["headers"]["Authorization"] == "Bearer reauth-access"
            return json_response(url, {"data": [WATER_SUPPLY]})
        if method == "GET" and url.startswith(AUTH_URL):
            state["value"] = kwargs["params"]["state"]
            return html_response(url, LOGIN_FORM)
        if method == "POST" and "login-actions" in url:
            return redirect(url, f"{REDIRECT_URI}#code=ok&state={state['value']}")
        if method == "POST" and url == TOKEN_URL:
            return json_response(url, _tokens("reauth-access"))
        raise AssertionError((method, url))

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    _seed(client)
    supplies = await client.async_get_supplies()
    assert supplies[0].uid == "supply-water-1"
    assert calls["supplies"] == 2


async def test_endpoint_paths_and_empty_lists() -> None:
    seen: list[tuple[str, dict]] = []

    def handler(method: str, url: str, kwargs: dict) -> object:
        seen.append((url, kwargs.get("params") or {}))
        return json_response(
            url,
            {"data": [], "pagination": {"page": 1, "page_count": 1, "total_items": 4}},
        )

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    _seed(client)
    assert await client.async_get_water_readings("uid-1") == []
    assert await client.async_get_water_meters("uid-1") == []
    assert await client.async_get_waste_containers("uid-1") == []
    assert await client.async_get_waste_disposal_summary("uid-1") == []
    assert await client.async_get_bills("uid-1") == []
    assert await client.async_get_waste_disposals("uid-1") == []

    by_url = {url: params for url, params in seen}
    assert by_url[METER_READ_URL] == {"uid_servizio": "uid-1", "page": "1"}
    assert by_url[METER_URL] == {"uid_servizio": "uid-1", "page": "1"}
    assert by_url[CONTAINER_URL] == {
        "uid_servizio": "uid-1",
        "page": "1",
        "pageSize": "25",
    }
    assert by_url[SUMMARY_URL] == {"uid_servizio": "uid-1"}
    assert by_url[BILL_URL] == {
        "uidServizio": "uid-1",
        "page": "1",
        "pageSize": "5",
        "filterType": "last",
    }
    assert by_url[DISPOSAL_URL]["uid_servizio"] == "uid-1"
    assert by_url[DISPOSAL_URL]["page"] == "1"


async def test_disposal_pagination_ignores_total_items() -> None:
    def handler(method: str, url: str, kwargs: dict) -> object:
        page = kwargs["params"]["page"]
        if page == "1":
            return json_response(
                url,
                {
                    "data": [{"id": "a", "disposalDate": "2026-01-02T10:00:00Z", "waste": {"code": "SECCO"}, "container": {"volume": "10", "description": "A"}}],
                    "pagination": {"page": 1, "page_count": 2, "total_items": 0},
                },
            )
        if page == "2":
            return json_response(
                url,
                {
                    "data": [{"id": "b", "disposalDate": "2026-02-02T10:00:00Z", "waste": {"code": "UMIDO"}, "container": {"volume": "20", "description": "B"}}],
                    "pagination": {"page": 2, "page_count": 2, "total_items": 0},
                },
            )
        raise AssertionError(page)

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    _seed(client)
    disposals = await client.async_get_waste_disposals("uid-1")
    assert [item.waste_code for item in disposals] == ["SECCO", "UMIDO"]
    assert [call[2]["params"]["page"] for call in client._session.calls] == ["1", "2"]


async def test_disposal_pagination_stops_on_empty_page() -> None:
    def handler(method: str, url: str, kwargs: dict) -> object:
        page = kwargs["params"]["page"]
        if page == "1":
            return json_response(
                url,
                {
                    "data": [{"id": "a", "waste": {"code": "SECCO"}, "container": {"volume": "5"}}],
                    "pagination": {"page_count": 5, "total_items": 100},
                },
            )
        if page == "2":
            return json_response(url, {"data": [], "pagination": {"page_count": 5, "total_items": 100}})
        raise AssertionError(page)

    client = EtraClient(FakeSession(handler), USERNAME, PASSWORD)
    _seed(client)
    disposals = await client.async_get_waste_disposals("uid-1")
    assert len(disposals) == 1
    assert [call[2]["params"]["page"] for call in client._session.calls] == ["1", "2"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"supplyType": {"domainId": "ASE-IDR-1"}}, "water"),
        ({"supplyType": {"domainId": "ase-amb-2"}}, "waste"),
        ({"supplyType": {"description": "Servizio idrico"}}, "water"),
        ({"supplyType": {}, "category": "RIFIUTI"}, "waste"),
        ({"supplyType": {"code": "sicc"}}, "water"),
        ({"supplyType": {"code": "sisc"}}, "water"),
        ({"supplyType": {"code": "SC"}}, "waste"),
        ({"supplyType": {"code": "sr"}}, "waste"),
        ({"supplyType": {"description": "AMBIENTE"}}, "waste"),
        ({"supplyType": {}, "category": "IDRICO DOMESTICO"}, "water"),
        ({"supplyType": {"domainId": "ASE-IDR-1"}, "category": "RIFIUTI"}, "water"),
        ({"supplyType": {}, "category": "TARIFFA"}, None),
        ({"supplyType": {"code": "other", "description": ""}}, None),
    ],
)
def test_classify_supply(raw: dict, expected: str | None) -> None:
    assert classify_supply(raw) == expected


@pytest.mark.parametrize(
    ("status", "active"),
    [
        ("active", True),
        ("ATTIVO", True),
        ("", True),
        (None, True),
        ("cessato", False),
        ("inactive", False),
    ],
)
def test_supply_is_active(status: str | None, active: bool) -> None:
    assert supply_is_active(status) is active


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("45,50 €", 45.50),
        ("1.234,56", 1234.56),
        ("1,234.56", 1234.56),
        (12, 12.0),
        ("", None),
        (None, None),
    ],
)
def test_parse_amount(raw: object, expected: float | None) -> None:
    assert parse_amount(raw) == expected


def test_empty_and_bill_parsers() -> None:
    assert parse_readings({"data": [], "pagination": {"total_items": 9}}) == []
    assert parse_disposals({"data": []}) == []
    bills = parse_bills(
        {
            "data": [
                {
                    "documentNumber": "DOC-1",
                    "amount": "45,50 €",
                    "emissionDate": "2026-03-01T00:00:00Z",
                    "expirationDate": "2026-03-31",
                    "paymentStatus": "UNPAID",
                    "paymentType": "POSTAL",
                    "installments": [
                        {
                            "number": "1",
                            "amount": "45,50",
                            "expirationDate": "2026-03-31",
                            "paymentStatus": "UNPAID",
                            "paymentType": "POSTAL",
                        }
                    ],
                }
            ]
        }
    )
    assert bills[0].amount == 45.5
    assert bills[0].payment_status == "unpaid"
    assert bills[0].payment_type == "postal"
    assert bills[0].installments[0]["amount"] == 45.5
    supplies = parse_supplies({"data": [WATER_SUPPLY, {"uid": "x", "supplyType": {"code": "nope"}}]})
    assert [item.uid for item in supplies] == ["supply-water-1"]
    assert IBAN_MARKER not in repr(supplies[0])


def test_live_sportello_field_names() -> None:
    """Parsers accept the verified Sportello envelope and field names."""
    supplies = parse_supplies(
        {
            "timestamp": "2026-06-01T00:00:00Z",
            "correlation_id": "corr-1",
            "status": "OK",
            "error": None,
            "data": [
                {
                    "uid": "svc-water",
                    "code": "W-100",
                    "companyCode": "01",
                    "status": "ACTIVE",
                    "category": "DOMESTICO",
                    "usage": "DOMESTICI",
                    "activationDate": "2015-01-01",
                    "ceasedDate": None,
                    "supplyType": {
                        "uid": "type-1",
                        "code": "SICC",
                        "description": "SERVIZIO_IDRICO_CON_CONTATORE",
                        "domainId": "ASE-IDR-1",
                    },
                }
            ],
            "pagination": None,
        }
    )
    assert supplies[0].active is True
    assert supplies[0].kind == "water"
    assert supplies[0].supply_type_code == "SICC"
    assert supplies[0].domain_id == "ASE-IDR-1"

    readings = parse_readings(
        {
            "status": "OK",
            "error": None,
            "data": [
                {
                    "id": "read-1",
                    "readNumber": 10,
                    "meterNumber": 55,
                    "readTimestamp": "2026-03-13",
                    "readValue": 120.5,
                    "consumptionValue": 4.5,
                    "readType": "SELF_READ",
                    "readExecutor": "Customer",
                    "billingValue": "00120 m3",
                    "lastUpdateAt": "2026-03-14",
                }
            ],
        }
    )
    assert readings[0].read_value == 120.5
    assert readings[0].read_at is not None
    assert readings[0].read_at.date().isoformat() == "2026-03-13"

    disposals = parse_disposals(
        {
            "data": [
                {
                    "id": "disp-1",
                    "disposalId": "DISP-1",
                    "year": "2026",
                    "disposalDate": "2026-06-16 07:50:00",
                    "waste": {"id": "w1", "code": "SECCO", "description": "Secco"},
                    "container": {
                        "id": "c1",
                        "description": "SECCO 120",
                        "frequency": "SETTIMANALE",
                        "volume": "120",
                        "activationDate": "2024-01-01",
                        "transponderCode": "T1",
                    },
                },
                {
                    "id": "disp-old",
                    "year": "2025",
                    "disposalDate": "2026-01-02 10:00:00",
                    "waste": {"code": "SECCO", "description": "Secco"},
                    "container": {"description": "old", "volume": "999"},
                },
            ]
        }
    )
    assert disposals[0].year == "2026"
    assert disposals[0].volume_l == 120
    assert disposals[0].disposed_at is not None
    assert disposals[0].disposed_at.hour == 7
    assert disposals[0].disposed_at.minute == 50
    assert disposals[0].disposed_at.tzinfo is not None
    assert disposals[0].disposed_at.tzinfo.key == "Europe/Rome"

    containers = parse_containers(
        {
            "data": [
                {
                    "id": "row-1",
                    "containerId": "c-active",
                    "description": "SECCO 120",
                    "frequency": "SETTIMANALE",
                    "volume": "120",
                    "labelCode": "LBL",
                    "transponderCode": "T1",
                    "activationDate": "2024-01-01",
                    "ceasedDate": None,
                    "waste": {"id": "w1", "code": "SECCO", "description": "Secco"},
                }
            ]
        }
    )
    assert containers[0].active is True
    assert containers[0].container_id == "c-active"

    bills = parse_bills(
        {
            "data": [
                {
                    "id": "bill-1",
                    "documentNumber": "DOC-1",
                    "referenceYear": "2026",
                    "emissionDate": "2026-03-01",
                    "expirationDate": "2026-04-30",
                    "expirationStatus": "REGULAR",
                    "amount": "116,34 €",
                    "amountDue": "116.34",
                    "amountPaid": "0",
                    "totalPaid": "0",
                    "paymentStatus": "UNPAID",
                    "paymentType": "POSTAL",
                    "paymentDate": None,
                    "installments": [
                        {
                            "id": "inst-1",
                            "number": "1",
                            "amount": "116,34 €",
                            "payableAmount": "116.34",
                            "paidAmount": "0.00",
                            "emissionDate": "2026-03-01",
                            "expirationDate": "2026-04-30",
                            "paymentStatus": "UNPAID",
                        }
                    ],
                }
            ]
        }
    )
    assert bills[0].amount == 116.34
    assert bills[0].payment_status == "unpaid"
    assert bills[0].installments[0]["payable_amount"] == 116.34
    assert bills[0].installments[0]["paid_amount"] == 0.0

    waste = parse_supplies(
        {
            "data": [
                {
                    "uid": "svc-waste",
                    "code": "R-200",
                    "status": "ACTIVE",
                    "supplyType": {
                        "code": "SR",
                        "description": "SERVIZIO_RIFIUTI",
                        "domainId": "ASE-AMB-2",
                    },
                }
            ]
        }
    )[0]
    state = build_supply_state(waste, disposals=disposals, year=2026)
    assert state.secco_emptyings == 1
    assert state.secco_volume_l == 120

    with pytest.raises(EtraApiError):
        _payload_or_error({"status": "ERROR", "error": {"code": "1"}, "data": []})
    assert parse_summaries({"status": "OK", "error": None, "data": []}) == []


def test_extract_oauth_code_prefers_fragment() -> None:
    url = f"{REDIRECT_URI}#code=from-fragment&state=abc"
    assert extract_oauth_code(url) == ("from-fragment", "abc")
    query = f"{REDIRECT_URI}&code=from-query&state=xyz"
    assert extract_oauth_code(query) == ("from-query", "xyz")
