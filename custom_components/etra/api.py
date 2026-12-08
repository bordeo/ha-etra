"""Async client for the ETRA Sportello Online API."""

from __future__ import annotations

import asyncio
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from html.parser import HTMLParser
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp

from .const import (
    ALLOWED_HOSTS,
    AUTH_URL,
    BASE_URL,
    BILL_URL,
    CLIENT_ID,
    CONTAINER_URL,
    DISPOSAL_PAGE_SIZE,
    DISPOSAL_URL,
    MAX_DISPOSAL_PAGES,
    METER_READ_URL,
    METER_URL,
    OIDC_SCOPE,
    REDIRECT_URI,
    ROME,
    SUMMARY_URL,
    SUPPLY_LIST_URL,
    TOKEN_URL,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

_MAX_BODY_BYTES = 5_000_000
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_WATER_RE = re.compile(r"(?<![A-Z])IDR")
_WASTE_RE = re.compile(r"RIFIUT|(?<![A-Z])AMB|(?<![A-Z])RIF(?![A-Z])")
_CODE_URL_RE = re.compile(r"https://[^\s\"'<>]+")
_ACTIVE_STATUS = frozenset(
    {"active", "attivo", "attiva", "enabled", "valid", "abilitato", "abilitata"}
)
_WATER_CODES = frozenset({"sicc", "sisc"})
_WASTE_CODES = frozenset({"sr", "sc"})
_PAYMENT_STATUS = {"PAID": "paid", "UNPAID": "unpaid", "SURPLUS": "surplus"}
_PAYMENT_TYPE = {"BANK_TRANSFER": "bank_transfer", "POSTAL": "postal"}
_KNOWN_PAYMENT_STATUS = frozenset(_PAYMENT_STATUS.values())


class EtraError(Exception):
    """Base error for the ETRA client."""


class EtraAuthError(EtraError):
    """Login was rejected or the session could not be established."""


class EtraConnectionError(EtraError):
    """The Sportello Online could not be reached."""


class EtraApiError(EtraError):
    """The API returned a response the client cannot use."""


@dataclass(slots=True)
class Supply:
    """A water or waste supply returned by the account."""

    uid: str
    code: str
    kind: str
    active: bool
    status: str
    category: str
    domain_id: str
    supply_type_code: str
    supply_type_description: str


@dataclass(slots=True)
class MeterRead:
    """One water meter reading."""

    read_value: float | None
    consumption_value: float | None
    read_at: datetime | None
    read_type: str | None
    read_executor: str | None
    meter_number: str | None


@dataclass(slots=True)
class Meter:
    """A water meter attached to a supply."""

    meter_number: str | None
    serial_number: str | None


@dataclass(slots=True)
class Bill:
    """A bill, reduced to the fields exposed as sensors."""

    amount: float | None
    document_number: str | None
    emission_at: datetime | None
    expiration_at: datetime | None
    payment_status: str | None
    payment_status_raw: str | None
    payment_type: str | None
    installments: list[dict[str, Any]]


@dataclass(slots=True)
class Disposal:
    """One door-to-door emptying."""

    disposed_at: datetime | None
    year: str | None
    waste_code: str
    waste_description: str
    container_description: str
    volume_l: int | None


@dataclass(slots=True)
class Container:
    """A door-to-door container."""

    container_id: str
    description: str
    volume_l: int | None
    waste_code: str
    waste_description: str
    frequency: str
    active: bool
    activation_date: str | None
    ceased_date: str | None


@dataclass(slots=True)
class DisposalSummary:
    """Yearly disposal summary for a waste supply."""

    year: str
    supply_code: str
    exceeding_liters: float | None
    missing_liters: float | None
    social_waste_allowance: bool
    disposal_volume: float | None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable attribute payload."""
        return {
            "year": self.year,
            "supply_code": self.supply_code,
            "exceeding_liters": self.exceeding_liters,
            "missing_liters": self.missing_liters,
            "social_waste_allowance": self.social_waste_allowance,
            "disposal_volume": self.disposal_volume,
        }


@dataclass(slots=True)
class _HttpResult:
    status: int
    url: str
    headers: Any
    text: str


@dataclass(slots=True)
class _LoginPage:
    code: str | None
    text: str
    url: str


class _LoginFormParser(HTMLParser):
    """Pull the Keycloak login form action out of the HTML page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.action: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "form":
            return
        values = {key.lower(): value or "" for key, value in attrs}
        if values.get("id") == "kc-form-login" and values.get("action"):
            self.action = values["action"]


def generate_pkce() -> tuple[str, str]:
    """Return a PKCE verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(64)[:128]
    if len(verifier) < 43:
        verifier = f"{verifier}{secrets.token_urlsafe(32)}"[:128]
    digest = sha256(verifier.encode("ascii")).digest()
    challenge = urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def extract_oauth_code(url: str) -> tuple[str | None, str | None]:
    """Read an authorization code from a URL fragment, then the query string."""
    parsed = urlparse(url)
    for raw in (parsed.fragment, parsed.query):
        if not raw or "code" not in raw:
            continue
        params = parse_qs(raw, keep_blank_values=False)
        code = (params.get("code") or [None])[0]
        if code:
            state = (params.get("state") or [None])[0]
            return code, state
    return None, None


def extract_code_from_html(body: str) -> tuple[str | None, str | None]:
    """Find an authorization redirect embedded in a Keycloak HTML page."""
    for match in _CODE_URL_RE.finditer(body):
        candidate = match.group(0).rstrip(").,;\"'")
        code, state = extract_oauth_code(candidate)
        if code:
            return code, state
    return None, None


def classify_supply(raw: dict[str, Any]) -> str | None:
    """Classify a supply as water or waste.

    ``domainId`` wins, then the known supply-type codes, then description and
    category. Short tokens use letter boundaries so words such as TARIFFA are
    not treated as waste.
    """
    supply_type = raw.get("supplyType") or {}
    if not isinstance(supply_type, dict):
        supply_type = {"description": str(supply_type)}

    kind = _kind_from_text(str(supply_type.get("domainId") or ""))
    if kind:
        return kind

    code = str(supply_type.get("code") or "").strip().lower()
    if code in _WATER_CODES:
        return "water"
    if code in _WASTE_CODES:
        return "waste"

    for value in (
        supply_type.get("description"),
        raw.get("category"),
        supply_type.get("code"),
    ):
        kind = _kind_from_text(str(value or ""))
        if kind:
            return kind
    return None


def supply_is_active(status: Any) -> bool:
    """Return True when a supply should be shown by default."""
    if status is None:
        return True
    text = str(status).strip().lower()
    if not text:
        return True
    return text in _ACTIVE_STATUS


def parse_amount(value: Any) -> float | None:
    """Parse an Italian or plain decimal amount."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value != value:
            return None
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    for token in ("€", "EUR", "eur", "\u00a0", " "):
        text = text.replace(token, "")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def parse_volume_liters(value: Any) -> int | None:
    """Return whole litres from a container volume."""
    number = parse_amount(value)
    if number is None:
        return None
    return int(number)


def parse_datetime(value: Any) -> datetime | None:
    """Parse a Sportello timestamp and attach Europe/Rome when it is naive.

    Live values are ``YYYY-MM-DD``, ``YYYY-MM-DD HH:mm:ss`` (local Italy), or
    an ISO timestamp.
    """
    if value is None or value is False or value is True:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        text = text.replace("Z", "+00:00")
        date_part, _, zone = text.partition("+")
        if " " in date_part and "T" not in date_part:
            date_part = date_part.replace(" ", "T", 1)
            text = f"{date_part}+{zone}" if zone else date_part
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=ROME)
    return parsed.astimezone(ROME)


def parse_supplies(payload: Any) -> list[Supply]:
    """Parse the supply list, dropping rows that are not water or waste."""
    supplies: list[Supply] = []
    skipped = 0
    for raw in _payload_data(payload):
        if not isinstance(raw, dict):
            continue
        supply = _parse_supply(raw)
        if supply is None:
            skipped += 1
            continue
        supplies.append(supply)
    if skipped:
        _LOGGER.debug("Skipped %s supplies with an unrecognized type", skipped)
    return supplies


def parse_readings(payload: Any) -> list[MeterRead]:
    """Parse a meter-read page."""
    readings: list[MeterRead] = []
    for raw in _payload_data(payload):
        if isinstance(raw, dict):
            readings.append(_parse_reading(raw))
    return readings


def parse_meters(payload: Any) -> list[Meter]:
    """Parse a meter page."""
    meters: list[Meter] = []
    for raw in _payload_data(payload):
        if isinstance(raw, dict):
            meters.append(
                Meter(
                    meter_number=_text_or_none(raw.get("meterNumber")),
                    serial_number=_text_or_none(raw.get("serialNumber")),
                )
            )
    return meters


def parse_disposals(payload: Any) -> list[Disposal]:
    """Parse one page of door-to-door disposals."""
    disposals: list[Disposal] = []
    for raw in _payload_data(payload):
        if isinstance(raw, dict):
            disposals.append(_parse_disposal(raw))
    return disposals


def parse_containers(payload: Any) -> list[Container]:
    """Parse a door-to-door container page."""
    containers: list[Container] = []
    for raw in _payload_data(payload):
        if isinstance(raw, dict):
            containers.append(_parse_container(raw))
    return containers


def parse_summaries(payload: Any) -> list[DisposalSummary]:
    """Parse the disposal summary list."""
    summaries: list[DisposalSummary] = []
    for raw in _payload_data(payload):
        if isinstance(raw, dict):
            summaries.append(_parse_summary(raw))
    return summaries


def parse_bills(payload: Any) -> list[Bill]:
    """Parse a bill list."""
    bills: list[Bill] = []
    for raw in _payload_data(payload):
        if isinstance(raw, dict):
            bills.append(_parse_bill(raw))
    return bills


class EtraClient:
    """Sportello Online client.

    The session must keep cookies. Home Assistant's shared client session does,
    and so does a dedicated ``aiohttp.ClientSession`` with a cookie jar.
    Passwords, tokens, and bank details are never written to the log.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at = 0.0
        self._auth_lock: asyncio.Lock | None = None

    async def async_get_supplies(self) -> list[Supply]:
        """Return the account supplies."""
        payload = await self._get_json(SUPPLY_LIST_URL)
        return parse_supplies(payload)

    async def async_get_water_readings(self, uid: str) -> list[MeterRead]:
        """Return the first page of meter readings."""
        payload = await self._get_json(
            METER_READ_URL,
            params={"uid_servizio": uid, "page": "1"},
        )
        return parse_readings(payload)

    async def async_get_water_meters(self, uid: str) -> list[Meter]:
        """Return the first page of meters."""
        payload = await self._get_json(
            METER_URL,
            params={"uid_servizio": uid, "page": "1"},
        )
        return parse_meters(payload)

    async def async_get_waste_disposals(self, uid: str) -> list[Disposal]:
        """Return every door-to-door disposal page.

        ``pagination.total_items`` is not reliable. Pagination stops when a
        page has no rows or when ``page`` reaches ``page_count``.
        """
        disposals: list[Disposal] = []
        page = 1
        while page <= MAX_DISPOSAL_PAGES:
            payload = await self._get_json(
                DISPOSAL_URL,
                params={
                    "uid_servizio": uid,
                    "page": str(page),
                    "pageSize": str(DISPOSAL_PAGE_SIZE),
                },
            )
            rows = _payload_data(payload)
            if not rows:
                break
            disposals.extend(parse_disposals(payload))
            if page >= _page_count(payload):
                break
            page += 1
        else:
            _LOGGER.debug("Stopped disposal pagination at the safety limit")
        return disposals

    async def async_get_waste_containers(self, uid: str) -> list[Container]:
        """Return the first page of door-to-door containers."""
        payload = await self._get_json(
            CONTAINER_URL,
            params={
                "uid_servizio": uid,
                "page": "1",
                "pageSize": str(DISPOSAL_PAGE_SIZE),
            },
        )
        return parse_containers(payload)

    async def async_get_waste_disposal_summary(self, uid: str) -> list[DisposalSummary]:
        """Return the yearly disposal summary."""
        payload = await self._get_json(SUMMARY_URL, params={"uid_servizio": uid})
        return parse_summaries(payload)

    async def async_get_bills(self, uid: str) -> list[Bill]:
        """Return the latest bills. The supply id parameter is camelCase."""
        payload = await self._get_json(
            BILL_URL,
            params={
                "uidServizio": uid,
                "page": "1",
                "pageSize": "5",
                "filterType": "last",
            },
        )
        return parse_bills(payload)

    async def _get_json(
        self,
        url: str,
        params: dict[str, str] | None = None,
        *,
        retried: bool = False,
    ) -> Any:
        await self._ensure_token()
        token_used = self._access_token
        result = await self._send(
            "GET",
            url,
            params=params,
            headers={
                "Authorization": f"Bearer {token_used}",
                "Accept": "application/json",
            },
        )
        if result.status == 401 and not retried:
            async with self._lock():
                if self._access_token == token_used:
                    self._access_token = None
                    self._expires_at = 0.0
                    await self._login()
            return await self._get_json(url, params, retried=True)
        if result.status == 401:
            raise EtraAuthError("Authentication failed")
        if result.status >= 500:
            raise EtraConnectionError("Unable to reach ETRA")
        if result.status >= 400:
            raise EtraApiError(f"Unexpected response {result.status}")
        return _payload_or_error(_load_json(result.text))

    async def _ensure_token(self) -> None:
        async with self._lock():
            if self._access_token and time.monotonic() < self._expires_at:
                return
            if self._refresh_token:
                try:
                    await self._refresh()
                except EtraAuthError:
                    _LOGGER.debug("ETRA token refresh failed; signing in again")
                else:
                    return
            await self._login()

    async def _refresh(self) -> None:
        await self._token_request(
            {
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
                "client_id": CLIENT_ID,
            }
        )

    async def _login(self) -> None:
        verifier, challenge = generate_pkce()
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        result = await self._send(
            "GET",
            AUTH_URL,
            params={
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "response_mode": "fragment",
                "scope": OIDC_SCOPE,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "nonce": nonce,
            },
            headers={"Accept": "text/html,application/xhtml+xml"},
        )
        page = await self._follow_redirects(result, state)
        if not page.code:
            action = _login_form_action(page.text, page.url)
            if action is None:
                raise EtraAuthError("Authentication failed")
            posted = await self._send(
                "POST",
                action,
                data={"username": self._username, "password": self._password},
                headers={
                    "Accept": "text/html,application/xhtml+xml",
                    "Referer": page.url,
                    "Origin": BASE_URL,
                },
            )
            page = await self._follow_redirects(posted, state)
        if not page.code:
            if _is_login_error(page.text) or _has_login_form(page.text):
                raise EtraAuthError("Invalid credentials")
            raise EtraAuthError("Authentication failed")
        await self._exchange(page.code, verifier)

    async def _follow_redirects(self, result: _HttpResult, state: str) -> _LoginPage:
        for _ in range(10):
            if result.status in _REDIRECT_STATUSES:
                location = _header(result.headers, "Location")
                if not location:
                    raise EtraAuthError("Authentication failed")
                location = _allowed_url(location, result.url)
                code, received_state = extract_oauth_code(location)
                if code:
                    _check_state(state, received_state)
                    return _LoginPage(code=code, text="", url=location)
                result = await self._send(
                    "GET",
                    location,
                    headers={"Accept": "text/html,application/xhtml+xml"},
                )
                continue
            if result.status >= 500:
                raise EtraConnectionError("Unable to reach ETRA")
            if result.status != 200:
                raise EtraAuthError("Authentication failed")
            code, received_state = extract_code_from_html(result.text)
            if code:
                _check_state(state, received_state)
                return _LoginPage(code=code, text=result.text, url=result.url)
            return _LoginPage(code=None, text=result.text, url=result.url)
        raise EtraAuthError("Authentication failed")

    async def _exchange(self, code: str, verifier: str) -> None:
        await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": CLIENT_ID,
                "code_verifier": verifier,
            }
        )

    async def _token_request(self, data: dict[str, str]) -> None:
        result = await self._send(
            "POST",
            TOKEN_URL,
            data=data,
            headers={"Accept": "application/json"},
        )
        if result.status >= 500:
            raise EtraConnectionError("Unable to reach ETRA")
        if result.status != 200:
            raise EtraAuthError("Authentication failed")
        try:
            payload = json.loads(result.text)
        except json.JSONDecodeError as err:
            raise EtraAuthError("Authentication failed") from err
        if not isinstance(payload, dict):
            raise EtraAuthError("Authentication failed")
        self._store_tokens(payload)

    def _store_tokens(self, payload: dict[str, Any]) -> None:
        access = payload.get("access_token")
        if not isinstance(access, str) or not access:
            raise EtraAuthError("Authentication failed")
        refresh = payload.get("refresh_token")
        try:
            expires_in = int(payload.get("expires_in") or 300)
        except (TypeError, ValueError):
            expires_in = 300
        expires_in = max(expires_in, 1)
        skew = min(60, expires_in - 1)
        self._access_token = access
        if isinstance(refresh, str) and refresh:
            self._refresh_token = refresh
        self._expires_at = time.monotonic() + expires_in - skew

    async def _send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _HttpResult:
        _allowed_url(url, BASE_URL)
        request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        caller = self._session.get if method == "GET" else self._session.post
        try:
            async with caller(
                url,
                params=params,
                data=data,
                headers=request_headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                raw = await response.read()
                status = response.status
                final_url = str(response.url)
                response_headers = response.headers
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EtraConnectionError("Unable to reach ETRA") from err
        if len(raw) > _MAX_BODY_BYTES:
            raise EtraApiError("Unexpected response")
        text = raw.decode("utf-8", errors="replace")
        _LOGGER.debug("ETRA %s %s -> %s", method, urlparse(url).path, status)
        return _HttpResult(status=status, url=final_url, headers=response_headers, text=text)

    def _lock(self) -> asyncio.Lock:
        if self._auth_lock is None:
            self._auth_lock = asyncio.Lock()
        return self._auth_lock


def _kind_from_text(text: str) -> str | None:
    upper = text.upper()
    if not upper:
        return None
    water = _WATER_RE.search(upper) is not None
    waste = _WASTE_RE.search(upper) is not None
    if water and not waste:
        return "water"
    if waste and not water:
        return "waste"
    return None


def _parse_supply(raw: dict[str, Any]) -> Supply | None:
    kind = classify_supply(raw)
    uid = _text_or_none(raw.get("uid"))
    if kind is None or uid is None:
        return None
    supply_type = raw.get("supplyType") if isinstance(raw.get("supplyType"), dict) else {}
    code = _text_or_none(raw.get("code")) or uid
    return Supply(
        uid=uid,
        code=code,
        kind=kind,
        active=supply_is_active(raw.get("status")),
        status=str(raw.get("status") or "").strip(),
        category=str(raw.get("category") or "").strip(),
        domain_id=str(supply_type.get("domainId") or "").strip(),
        supply_type_code=str(supply_type.get("code") or "").strip(),
        supply_type_description=str(supply_type.get("description") or "").strip(),
    )


def _parse_reading(raw: dict[str, Any]) -> MeterRead:
    return MeterRead(
        read_value=parse_amount(raw.get("readValue")),
        consumption_value=parse_amount(raw.get("consumptionValue")),
        read_at=parse_datetime(raw.get("readTimestamp")),
        read_type=_text_or_none(raw.get("readType")),
        read_executor=_text_or_none(raw.get("readExecutor")),
        meter_number=_text_or_none(raw.get("meterNumber")),
    )


def _parse_disposal(raw: dict[str, Any]) -> Disposal:
    waste_code, waste_description = _waste_fields(raw.get("waste"))
    container = raw.get("container") if isinstance(raw.get("container"), dict) else {}
    return Disposal(
        disposed_at=parse_datetime(raw.get("disposalDate")),
        year=_summary_year(raw.get("year")) or None,
        waste_code=waste_code,
        waste_description=waste_description,
        container_description=str(container.get("description") or "").strip(),
        volume_l=parse_volume_liters(container.get("volume")),
    )


def _parse_container(raw: dict[str, Any]) -> Container:
    waste_code, waste_description = _waste_fields(raw.get("waste"))
    ceased = parse_datetime(raw.get("ceasedDate"))
    activation = parse_datetime(raw.get("activationDate"))
    container_id = (
        _text_or_none(raw.get("containerId"))
        or _text_or_none(raw.get("id"))
        or ""
    )
    return Container(
        container_id=container_id,
        description=str(raw.get("description") or "").strip(),
        volume_l=parse_volume_liters(raw.get("volume")),
        waste_code=waste_code,
        waste_description=waste_description,
        frequency=str(raw.get("frequency") or "").strip(),
        active=ceased is None,
        activation_date=activation.date().isoformat() if activation else None,
        ceased_date=ceased.date().isoformat() if ceased else None,
    )


def _parse_summary(raw: dict[str, Any]) -> DisposalSummary:
    return DisposalSummary(
        year=_summary_year(raw.get("year")),
        supply_code=str(raw.get("supplyCode") or "").strip(),
        exceeding_liters=parse_amount(raw.get("exceedingLiters")),
        missing_liters=parse_amount(raw.get("missingLiters")),
        social_waste_allowance=raw.get("socialWasteAllowance") is True,
        disposal_volume=parse_amount(raw.get("disposalVolume")),
    )


def _parse_bill(raw: dict[str, Any]) -> Bill:
    amount = parse_amount(raw.get("amount"))
    if amount is None:
        amount = parse_amount(raw.get("amountDue"))
    raw_status = _text_or_none(raw.get("paymentStatus"))
    installments = [
        _parse_installment(item)
        for item in raw.get("installments") or []
        if isinstance(item, dict)
    ]
    return Bill(
        amount=amount,
        document_number=_text_or_none(raw.get("documentNumber")),
        emission_at=parse_datetime(raw.get("emissionDate")),
        expiration_at=parse_datetime(raw.get("expirationDate")),
        payment_status=_normalize_payment_status(raw_status),
        payment_status_raw=raw_status,
        payment_type=_normalize_payment_type(raw.get("paymentType")),
        installments=installments,
    )


def _parse_installment(raw: dict[str, Any]) -> dict[str, Any]:
    expiration = parse_datetime(raw.get("expirationDate"))
    status = _normalize_payment_status(raw.get("paymentStatus"))
    return {
        "number": str(raw.get("number") or "").strip(),
        "amount": parse_amount(raw.get("amount")),
        "payable_amount": parse_amount(raw.get("payableAmount")),
        "paid_amount": parse_amount(raw.get("paidAmount")),
        "expiration_date": expiration.date().isoformat() if expiration else None,
        "payment_status": status,
        "payment_type": _normalize_payment_type(raw.get("paymentType")),
    }


def _summary_year(value: Any) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"\d{4}", text):
        return text
    parsed = parse_datetime(value)
    if parsed is None:
        return text
    return str(parsed.astimezone(ROME).year)


def _normalize_payment_status(value: Any) -> str | None:
    text = _text_or_none(value)
    if text is None:
        return None
    normalized = _PAYMENT_STATUS.get(text.upper())
    if normalized:
        return normalized
    lowered = text.lower()
    if lowered in _KNOWN_PAYMENT_STATUS:
        return lowered
    return lowered


def _normalize_payment_type(value: Any) -> str | None:
    text = _text_or_none(value)
    if text is None:
        return None
    return _PAYMENT_TYPE.get(text.upper(), text.lower())


def _waste_fields(value: Any) -> tuple[str, str]:
    if isinstance(value, str):
        text = value.strip()
        return text, text
    if isinstance(value, dict):
        return (
            str(value.get("code") or "").strip(),
            str(value.get("description") or "").strip(),
        )
    return "", ""


def _payload_data(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return data
    return []


def _page_count(payload: Any) -> int:
    if not isinstance(payload, dict):
        return 1
    pagination = payload.get("pagination")
    if not isinstance(pagination, dict):
        return 1
    try:
        count = int(pagination.get("page_count", 1))
    except (TypeError, ValueError):
        return 1
    return count if count > 0 else 1


def _payload_or_error(payload: Any) -> Any:
    """Reject an envelope whose error field is populated."""
    if not isinstance(payload, dict):
        return payload
    error = payload.get("error")
    status = payload.get("status")
    failed_status = isinstance(status, str) and status.strip().upper() in {
        "ERROR",
        "FAILED",
        "KO",
    }
    if failed_status or error not in (None, "", {}, []):
        raise EtraApiError("Unexpected response")
    return payload


def _load_json(text: str) -> Any:
    if not text.strip():
        raise EtraApiError("Unexpected response")
    try:
        return json.loads(text)
    except json.JSONDecodeError as err:
        raise EtraApiError("Unexpected response") from err


def _text_or_none(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _header(headers: Any, name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value)
    return None


def _allowed_url(url: str, base: str) -> str:
    absolute = urljoin(base, url)
    host = urlparse(absolute).hostname
    if host not in ALLOWED_HOSTS:
        raise EtraAuthError("Authentication failed")
    return absolute


def _login_form_action(body: str, base_url: str) -> str | None:
    parser = _LoginFormParser()
    parser.feed(body)
    if not parser.action:
        return None
    return _allowed_url(parser.action, base_url)


def _has_login_form(body: str) -> bool:
    lowered = body.lower()
    return 'id="kc-form-login"' in lowered or "id='kc-form-login'" in lowered


def _is_login_error(body: str) -> bool:
    lowered = body.lower()
    markers = (
        'id="input-error"',
        "id='input-error'",
        "kc-feedback-text",
        "alert-error",
        "invalid username or password",
        "nome utente o password",
    )
    return any(marker in lowered for marker in markers)


def _check_state(expected: str, received: str | None) -> None:
    if not received or not secrets.compare_digest(received, expected):
        raise EtraAuthError("Authentication failed")
