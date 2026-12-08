"""Static checks for manifests, translations, and secret hygiene."""

from __future__ import annotations

import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "etra"
_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_KEY_RE = re.compile(r"^(?!.+[_-]{2})(?![_-])[a-z0-9-_]+(?<![_-])$")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _keys(value, prefix=""):
    if isinstance(value, dict):
        found = set()
        for key, child in value.items():
            found.add(f"{prefix}.{key}" if prefix else key)
            found |= _keys(child, f"{prefix}.{key}" if prefix else key)
        return found
    return set()


def test_translation_files_share_keys_and_parse() -> None:
    strings = _load(COMPONENT / "strings.json")
    english = _load(COMPONENT / "translations" / "en.json")
    italian = _load(COMPONENT / "translations" / "it.json")
    hacs = _load(ROOT / "hacs.json")
    manifest = _load(COMPONENT / "manifest.json")

    assert english == strings
    assert _keys(italian) == _keys(strings)
    assert hacs == {
        "name": "ETRA",
        "render_readme": True,
        "homeassistant": "2024.6.0",
    }
    assert manifest["domain"] == "etra"
    assert manifest["name"] == "ETRA"
    assert manifest["version"] == "0.1.0"
    assert manifest["config_flow"] is True
    assert manifest["iot_class"] == "cloud_polling"
    assert manifest["requirements"] == []
    assert manifest["codeowners"] == ["@bordeo"]
    assert manifest["documentation"] == "https://github.com/bordeo/ha-etra"
    assert manifest["issue_tracker"] == "https://github.com/bordeo/ha-etra/issues"

    for step in strings["config"]["step"].values():
        assert step["title"] != "ETRA"
    assert strings["options"]["step"]["init"]["title"] != "ETRA"
    for value in _string_values(strings):
        assert _URL_RE.search(value) is None
        assert value == value.strip()
        assert "<" not in value


def test_sensor_keys_are_translated() -> None:
    from custom_components.etra.sensor import WASTE_SENSORS, WATER_SENSORS

    strings = _load(COMPONENT / "strings.json")
    sensors = strings["entity"]["sensor"]
    for description in (*WATER_SENSORS, *WASTE_SENSORS):
        assert description.translation_key in sensors
        assert _KEY_RE.match(description.key)
    assert set(sensors["bill_payment_status"]["state"]) == {"paid", "unpaid", "surplus"}


def test_repository_has_no_customer_secrets() -> None:
    banned = ("BEGIN PRIVATE KEY", "client_secret")
    iban = re.compile(r"\bIT\d{2}[A-Z0-9]{10,}\b")
    roots = [COMPONENT, ROOT / "README.md", ROOT / "hacs.json"]
    for root in roots:
        paths = [root] if root.is_file() else root.rglob("*")
        for path in paths:
            if not path.is_file():
                continue
            if path.suffix not in {".py", ".json", ".md", ".yaml", ".yml", ".txt"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for marker in banned:
                assert marker not in text, f"{marker} found in {path}"
            assert iban.search(text) is None, f"IBAN-like value found in {path}"


def _string_values(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _string_values(child)
    elif isinstance(value, str):
        yield value
