# ETRA for Home Assistant

Unofficial Home Assistant integration for [ETRA S.p.A.](https://www.etraspa.it/) customers. It signs in to Sportello Online with your own account and publishes water and waste sensors for each supply.

This project is a community integration. It is not affiliated with, endorsed by, or supported by ETRA S.p.A.

## Install with HACS

1. Open HACS, then **Integrations**.
2. Open the menu and choose **Custom repositories**.
3. Add `https://github.com/bordeo/ha-etra` and select category **Integration**.
4. Search for **ETRA** and download it.
5. Restart Home Assistant.
6. Go to **Settings → Devices & services → Add integration** and choose **ETRA**.

Home Assistant 2024.6.0 or newer is required.

### Manual install

Copy `custom_components/etra` into your Home Assistant `config/custom_components/etra` directory, restart, then add the integration as above.

## Configuration

The setup form asks for the username and password of your Sportello Online account. The integration signs in through ETRA's Keycloak login (authorization code with PKCE) and then reads the account's supplies.

Credentials are stored by Home Assistant in the config entry. Passwords and tokens are not written to the log. Access and refresh tokens are kept in memory and are requested again after a restart.

If the password changes, Home Assistant starts a reauthentication flow and asks for the new password.

### Options

| Option | Default | Range |
| --- | --- | --- |
| Update interval (hours) | 6 | 1–24 |
| Include inactive supplies | Off | On or off |

Supplies that are not active are skipped unless **Include inactive supplies** is on. A supply is treated as water when its type looks like `IDR` / `IDRICO`, and as waste when it looks like `RIF` / `AMB` / `RIFIUTI`.

## Sensors

Each supply becomes one device named `ETRA Water <code>` or `ETRA Waste <code>`.

### Water

| Sensor | Unit | Device class | State class |
| --- | --- | --- | --- |
| Meter reading | m³ | Water | Total increasing |
| Last consumption | m³ | Volume | Measurement |
| Last reading date | Date | Date |  |
| Latest bill amount | EUR | Monetary |  |
| Latest bill due date | Date | Date |  |
| Latest bill payment status | Paid, unpaid, or surplus | Enum |  |

The meter reading includes `read_date`, `read_type`, `read_executor`, `meter_serial`, and `last_consumption_m3`. The bill amount includes `document_number`, `emission_date`, `expiration_date`, `payment_status`, `payment_type`, and `installments`.

The meter reading uses the water device class and a total-increasing state class, so it can be added to the Energy dashboard water section on Home Assistant versions that support water statistics. Last consumption is the latest period's use in cubic meters.

### Waste

| Sensor | Unit | Notes |
| --- | --- | --- |
| Secco emptyings | count | Secco collections in the current Europe/Rome year. Total increasing. Attributes: `year`, `last_emptying_date`, `emptyings`. |
| Secco volume | L | Sum of container volumes for those collections. Total increasing. Includes `disposal_summary` when the API returns one. |
| Last emptying | timestamp | Most recent collection of any waste type, in Europe/Rome. Attributes: `waste_type`, `container_description`, `volume_l`. |
| Active containers | count | Diagnostic. The container list is in the attributes. |
| Latest bill amount, due date, payment status | EUR, date, enum | Same bill fields as the water supply. |

Empty lists from the API leave the matching reading or bill unknown. A waste supply with no collections reports zero emptyings and zero litres.

Yearly waste counters reset in January. The secco sensors use a total-increasing state class, so Home Assistant statistics can show a drop at the new year.

Meter readings, meters, containers, and bills use the first page returned by Sportello Online. Door-to-door collections are read page by page until the page is empty or `page_count` is reached. The API's `total_items` count is not used.

## Development

```bash
python -m pip install -r requirements_test.txt
python -m pytest
```

The client uses Home Assistant's bundled `aiohttp` and the Python standard library only.

## License

MIT. See [LICENSE](LICENSE).
