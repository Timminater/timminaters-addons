"""HTTP API and ingestion loop for the local Home Assistant App."""
from __future__ import annotations

from contextlib import closing
import json
import hashlib
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

try:
    from .ha_client import HAClient, HAError, collect_price_data, parse_dt
    from .storage import Store, MethodStore, price_archive_key, utc_iso
    from .weather import WeatherError, fetch_ha_weather, fetch_open_meteo, model_weather
    from .market_history import MarketHistoryError, REASON as MARKET_HISTORY_REASON, derive_zonneplan_history, fetch_market_history
    from .energy_prices import EnergyPriceError, SUPPLIERS, all_in_price, fetch_prices, price_rows
    from .mqtt_export import MQTTExporter
except ImportError:  # ``python app/backend.py`` in the container entrypoint
    from ha_client import HAClient, HAError, collect_price_data, parse_dt
    from storage import Store, price_archive_key, utc_iso
    from weather import WeatherError, fetch_ha_weather, fetch_open_meteo, model_weather
    from market_history import MarketHistoryError, REASON as MARKET_HISTORY_REASON, derive_zonneplan_history, fetch_market_history
    from energy_prices import EnergyPriceError, SUPPLIERS, all_in_price, fetch_prices, price_rows
    from mqtt_export import MQTTExporter

UTC = timezone.utc
AMSTERDAM = ZoneInfo("Europe/Amsterdam")
RESEARCH_SETTINGS = ("ned_data_enabled", "energy_research_enabled", "weather_research_enabled", "season_enabled")
RETIRED_SETTINGS = ("timestral_ned_ab", "timestral_variant_ab")
LOG = logging.getLogger("stroomvoorspeller")
DEFAULT_INTERVAL_MINUTES = 5
VALID_INTERVAL_MINUTES = {5, 15, 30, 60, 120}
WEATHER_MAX_AGE = timedelta(hours=1)
VALID_UNITS = {"EUR/kWh", "EUR/MWh"}
VALID_PRICE_FIELDS = {"tax_included", "tax_excluded"}
VALID_WINDOWS = {1, 2, 3, 5}


def public_settings(settings):
    private = {*RESEARCH_SETTINGS, *RETIRED_SETTINGS, "ned_api_key"}
    return {key: value for key, value in settings.items() if key not in private}


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping): return obj.get(name, default)
    return getattr(obj, name, default)


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime): return utc_iso(value)
    if isinstance(value, (str, int, float, bool)) or value is None: return value
    if isinstance(value, Mapping): return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [_json_safe(v) for v in value]
    return str(value)


def _load_forecaster():
    try:
        from .model import forecast_quarters
    except ImportError:
        from model import forecast_quarters
    return forecast_quarters


def _load_model_version() -> str:
    try:
        from .model import MODEL_VERSION
    except ImportError:
        from model import MODEL_VERSION
    return MODEL_VERSION


def _parse_entity_state_price(state: Mapping[str, Any], selected_unit: str) -> float | None:
    if not state or state.get("state") in (None, "unknown", "unavailable", "none", ""):
        return None
    try:
        raw = float(state["state"])
    except (TypeError, ValueError):
        return None
    if not math.isfinite(raw): return None
    attrs = state.get("attributes") or {}
    actual_unit = attrs.get("unit_of_measurement")
    if actual_unit:
        actual_unit = {"€/kWh": "EUR/kWh", "€/MWh": "EUR/MWh"}.get(actual_unit, actual_unit)
        if actual_unit != selected_unit:
            return None
    return raw


def _amsterdam_day_utc_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=AMSTERDAM)
    finish = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=AMSTERDAM)
    return start.astimezone(UTC), finish.astimezone(UTC)


def _window_candidates(slots: list[dict[str, Any]], hours: int, *, not_before: datetime | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    count = hours * 4
    candidates = {"known": [], "mixed": []}
    for i in range(max(0, len(slots) - count + 1)):
        subset = slots[i:i + count]
        if len(subset) != count or any(s["price"] is None or s["status"] == "missing" for s in subset):
            continue
        starts = [parse_dt(s["start"]) for s in subset]
        if not_before is not None and starts[0] < not_before:
            continue
        if any(starts[j] - starts[j - 1] != timedelta(minutes=15) for j in range(1, len(starts))):
            continue
        end = parse_dt(subset[-1]["end"])
        if end - starts[0] != timedelta(hours=hours):
            continue
        known = all(s["status"] == "known" for s in subset)
        category = "known" if known else "mixed"
        candidates[category].append({"start": subset[0]["start"], "end": subset[-1]["end"],
                                     "average_price": round(sum(float(s["price"]) for s in subset) / len(subset), 6),
                                     "slots": count, "status": category})
    for category in candidates:
        candidates[category].sort(key=lambda x: x["average_price"])
    return _non_overlapping(candidates["known"]), _non_overlapping(candidates["mixed"])


def _non_overlapping(items: list[dict[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for item in items:
        a, b = parse_dt(item["start"]), parse_dt(item["end"])
        if all(b <= parse_dt(old["start"]) or a >= parse_dt(old["end"]) for old in kept):
            kept.append(item)
            if len(kept) == limit: break
    return kept


class AppService:
    def __init__(self, store: Store | None = None, ha: HAClient | None = None,
                 open_meteo_fetcher=fetch_open_meteo, clock=lambda: datetime.now(UTC),
                 mqtt_exporter: MQTTExporter | None = None):
        self.store = store or Store()
        self.ha = ha or HAClient()
        self.open_meteo_fetcher = open_meteo_fetcher
        self.clock = clock
        self._lock = threading.RLock()
        self._export_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._research_wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._research_thread = None
        self._last_price_error: str | None = None
        self._last_weather_error: str | None = None
        self._last_model_error: str | None = None
        self._history_job = {"state": "idle"}
        self._history_thread: threading.Thread | None = None
        self._history_job_lock = threading.Lock()
        self._download_job = {"state": "idle"}
        self._download_lock = threading.Lock()
        self._download_thread: threading.Thread | None = None
        self._maturity_cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._analysis_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None
        self._mqtt_exporter = mqtt_exporter or MQTTExporter(
            enabled=bool(self.get_settings()["mqtt_enabled"]), clock=self.clock)

    @staticmethod
    def _archive_entity(entity: str, settings: Mapping[str, Any]) -> str:
        """Separate prices that represent different fields or units.

        The selected field is part of the archive identity because a tariff's
        tax-included and tax-excluded values are not interchangeable. A unit
        without an HA unit attribute is also user-selected and must not be
        silently mixed with a later scale choice.
        """
        return price_archive_key(entity, settings.get("price_field", "tax_included"), settings.get("tariff_unit"))

    def get_settings(self) -> dict[str, Any]:
        value = self.store.get_settings()
        for key in (*RETIRED_SETTINGS, "ned_api_key"):
            value.pop(key, None)
        value.setdefault("tariff_entity", "")
        value.setdefault("price_source", "home_assistant")
        value.setdefault("tariff_unit", "")
        value.setdefault("price_field", "tax_included")
        value.setdefault("price_choice", "bare")
        value.setdefault("supplier", "custom")
        value.setdefault("energy_tax_eur_kwh", 0.09161)
        value.setdefault("vat_percent", 21.0)
        value.setdefault("supplier_fee_eur_kwh_incl_vat", 0.0)
        value.setdefault("supplier_fee_confirmed", False)
        value.setdefault("tariff_valid_from", "")
        value.setdefault("tariff_valid_to", "")
        value["weather_source"] = "open_meteo"
        value.setdefault("weather_region", "nl")
        value.setdefault("timestral_weather", False)
        if "ned_data_enabled" not in value:
            from . import ned
            value["ned_data_enabled"] = bool(ned.api_key(self.store.data_dir))
        value.setdefault("weather_entities", {"solar": "", "wind": "", "temperature": ""})
        value.setdefault("latitude", None); value.setdefault("longitude", None)
        value.setdefault("calculation_interval_minutes", DEFAULT_INTERVAL_MINUTES)
        value.setdefault("mqtt_enabled", False)
        previous = value.get("forecast_methods", {"timestral": True})
        methods = {m: bool(previous.get(m)) for m in ("epex", "timestral")}
        active = value.get("active_method", "timestral")
        if active not in methods:
            active = "epex" if methods["epex"] and not methods["timestral"] else "timestral"
            if any(previous.values()):
                methods[active] = True
        if "weather_enabled" in value:
            value["timestral_weather"] = value["weather_enabled"]
        else:
            value["weather_enabled"] = value["timestral_weather"] or methods["epex"]
        value.setdefault("energy_research_enabled", True)
        value.setdefault("weather_research_enabled", True)
        value.setdefault("season_enabled", False)
        if not value["weather_enabled"]:
            methods["epex"] = False
            if active == "epex" and methods["timestral"]:
                active = "timestral"
        value.update(forecast_methods=methods, active_method=active)
        value.pop("epex_url", None)
        value.setdefault("epex_training_days", 180)
        value.setdefault("ml_threads", 2)
        value.setdefault("epex_tariff_profile", "custom")
        from .tariff_profiles import PROFILES
        value["epex_tariff_profiles"] = PROFILES
        value["supplier_presets"] = SUPPLIERS
        value.setdefault("epex_tariff_confirmed", False)
        value.setdefault("epex_multiplier", 1.0)
        value.setdefault("epex_offset_eur_kwh", 0.0)
        value.pop("timestral_url", None)
        from .timestral_models import MODELS
        value.setdefault("timestral_model", "209M" if "timestral_context_days" in value or (self.store.data_dir / "models" / "timestral-209m").exists() else "28M")
        value["timestral_models"] = MODELS
        value.setdefault("timestral_calendar", True)
        value.setdefault("timestral_context_days", 28)
        value.setdefault("timestral_variant", "improved")
        value.setdefault("history_days", 90)
        return value

    def put_settings(self, body: Mapping[str, Any]) -> dict[str, Any]:
        body = {key: value for key, value in body.items() if key not in RETIRED_SETTINGS}
        allowed = {"tariff_entity", "price_source", "tariff_unit", "price_field", "price_choice", "supplier",
                   "energy_tax_eur_kwh", "vat_percent", "supplier_fee_eur_kwh_incl_vat", "tariff_valid_from",
                   "tariff_valid_to", "supplier_fee_confirmed", "weather_source", "weather_entities", "latitude", "longitude",
                   "calculation_interval_minutes", "mqtt_enabled", "forecast_methods", "active_method", "epex_training_days", "ml_threads",
                   "epex_tariff_profile", "epex_tariff_confirmed", "epex_multiplier", "epex_offset_eur_kwh",
                   "timestral_model", "timestral_calendar", "timestral_context_days", "history_days", "weather_region",
                   "timestral_weather", "weather_enabled", "timestral_variant"}
        if set(body) - allowed:
            raise ValueError("Onbekende instellingenvelden")
        current = self.get_settings()
        merged = {**current, **body}
        shared_weather = "weather_enabled" in body or "weather_enabled" in self.store.get_settings()
        if "weather_enabled" in body:
            merged["timestral_weather"] = merged["weather_enabled"]
        elif shared_weather:
            merged["timestral_weather"] = merged["weather_enabled"]
        if type(merged["weather_enabled"]) is not bool:
            raise ValueError("Zet de weersverwachting aan of uit")
        from .timestral_models import model_spec
        model_spec(merged["timestral_model"])
        if type(merged["timestral_weather"]) is not bool: raise ValueError("Timestral-weer moet aan of uit staan")
        if merged["weather_region"] not in {"local","nl","europe"}: raise ValueError("Kies een geldig weergebied")
        if merged["timestral_variant"] not in ("improved", "original"):
            raise ValueError("Kies een geldige Timestral-variant")
        if type(merged["timestral_calendar"]) is not bool:
            raise ValueError("Timestral-weekendinformatie moet aan of uit staan")
        from .methods import METHODS
        methods = merged["forecast_methods"]
        if (not isinstance(methods, dict) or set(methods) - set(METHODS) or not {"timestral", "epex"} <= set(methods)
                or any(type(v) is not bool for v in methods.values())):
            raise ValueError("Geef voor elke rekenmethode aan of deze ingeschakeld is")
        merged["forecast_methods"] = methods = {m: methods[m] for m in ("epex", "timestral")}
        if not shared_weather:
            # Older settings had a Timestral-only weather switch. Epex always used weather.
            merged["weather_enabled"] = merged["timestral_weather"] or methods["epex"]
        if methods["epex"] and not merged["weather_enabled"]:
            raise ValueError("Zet Weersverwachting aan om EpexPredictor te gebruiken.")
        if not isinstance(merged["active_method"], str) or merged["active_method"] not in methods:
            raise ValueError("Onbekende actieve methode")
        if any(methods.values()) and not methods[merged["active_method"]]:
            raise ValueError("De actieve rekenmethode moet ingeschakeld zijn (of schakel alle methoden uit)")
        from .tariff_profiles import apply_profile
        apply_profile(merged)
        if type(merged["epex_tariff_confirmed"]) is not bool:
            raise ValueError("Bevestig de Epex-tariefomrekening met aan of uit")
        for key in ("epex_multiplier", "epex_offset_eur_kwh"):
            try: merged[key] = float(merged[key])
            except (ValueError, TypeError): raise ValueError("Ongeldige Epex-tariefomrekening") from None
            if not math.isfinite(merged[key]) or abs(merged[key]) > 100:
                raise ValueError("Ongeldige Epex-tariefomrekening")
        if merged["epex_multiplier"] <= 0:
            raise ValueError("De Epex-vermenigvuldiger moet positief zijn")
        for key, low, high in (("timestral_context_days", 2, 90), ("history_days", 14, 180),
                               ("epex_training_days", 30, 180), ("ml_threads", 1, 4)):
            if type(merged[key]) is not int or not low <= merged[key] <= high:
                raise ValueError(f"{key}: kies een geheel aantal dagen van {low} t/m {high}")
        interval = merged.get("calculation_interval_minutes")
        if type(interval) is not int or interval not in VALID_INTERVAL_MINUTES:
            raise ValueError("Berekeninterval moet 5, 15, 30, 60 of 120 minuten zijn")
        if type(merged.get("mqtt_enabled")) is not bool:
            raise ValueError("Home Assistant-entiteiten moeten aan of uit staan")
        entity = merged.get("tariff_entity") or ""
        price_source = merged.get("price_source")
        if price_source not in {"home_assistant", "energy_charts_nl"}:
            raise ValueError("Kies Home Assistant of Energy-Charts Nederland als prijsbron")
        if entity and not re.fullmatch(r"sensor\.[a-z0-9_]+", entity):
            raise ValueError("Kies een sensor-entiteit uit Home Assistant")
        unit = merged.get("tariff_unit") or ""
        if unit and unit not in VALID_UNITS:
            raise ValueError("Tariefunit moet EUR/kWh of EUR/MWh zijn")
        if price_source == "energy_charts_nl" and unit:
            # Keep the legacy empty archive key. Explicit market units follow price_rows.
            unit = "EUR/kWh"
        price_field = merged.get("price_field")
        if price_field not in VALID_PRICE_FIELDS:
            raise ValueError("Kies inclusief of exclusief belasting voor de tariefreeks")
        price_choice = merged.get("price_choice")
        if price_choice not in {"bare", "all_in"}:
            raise ValueError("Kies kale beursprijs of all-in afnameprijs")
        supplier = merged.get("supplier")
        if supplier not in SUPPLIERS:
            raise ValueError("Kies een bekende leverancier of een eigen tarief")
        def component(name: str, default: float) -> float:
            try: result = float(merged.get(name, default))
            except (TypeError, ValueError) as exc: raise ValueError(f"{name} moet een getal zijn") from exc
            if not math.isfinite(result): raise ValueError(f"{name} moet een eindig getal zijn")
            return result
        energy_tax = component("energy_tax_eur_kwh", 0.09161)
        vat = component("vat_percent", 21)
        fee_default = SUPPLIERS[supplier]["fee_incl_vat"] or 0.0
        if supplier != current.get("supplier") and "supplier_fee_eur_kwh_incl_vat" not in body:
            merged["supplier_fee_eur_kwh_incl_vat"] = fee_default
        fee = component("supplier_fee_eur_kwh_incl_vat", fee_default)
        fee_confirmed = merged.get("supplier_fee_confirmed", False)
        if type(fee_confirmed) is not bool:
            raise ValueError("Bevestig de opslagbasis met ja of nee")
        changed_supplier = supplier != current.get("supplier")
        valid_from = str((SUPPLIERS[supplier]["valid_from"] if changed_supplier and "tariff_valid_from" not in body else merged.get("tariff_valid_from")) or "")
        valid_to = str((SUPPLIERS[supplier]["valid_to"] if changed_supplier and "tariff_valid_to" not in body else merged.get("tariff_valid_to")) or "")
        if not 0 <= vat <= 100 or energy_tax < 0 or fee < 0:
            raise ValueError("Tariefcomponenten vallen buiten het geldige bereik")
        if price_choice == "all_in":
            try:
                from datetime import date as _date
                if not valid_from or not valid_to or _date.fromisoformat(valid_to) < _date.fromisoformat(valid_from):
                    raise ValueError
            except ValueError as exc:
                raise ValueError("Vul een geldige periode voor de tariefcomponenten in") from exc
            if supplier == "tibber" and not fee_confirmed:
                raise ValueError("Controleer en bevestig of Tibbers tariefvoorstel bij jouw contract past")
        if merged["weather_enabled"] and merged["weather_region"] == "local":
            from .weather_regions import locations
            locations("local", merged.get("latitude"), merged.get("longitude"))
        if merged["timestral_weather"] and merged["forecast_methods"]["timestral"] and merged.get("weather_source") != "open_meteo":
            raise ValueError("Kies Open-Meteo voor Timestral met weer; HA mist de benodigde historische weerreeks")
        source = merged.get("weather_source")
        if source != "open_meteo":
            raise ValueError("Gebruik Open-Meteo voor het regionale weer")
        entities = merged.get("weather_entities") or {}
        if not isinstance(entities, Mapping):
            raise ValueError("Weerentiteiten hebben een ongeldig formaat")
        cleaned_entities = {}
        for key in ("solar", "wind", "temperature"):
            value = str(entities.get(key) or "")
            if value and not re.fullmatch(r"sensor\.[a-z0-9_]+", value):
                raise ValueError(f"{key}: kies een sensor-entiteit")
            cleaned_entities[key] = value
        lat, lon = merged.get("latitude"), merged.get("longitude")
        if lat in ("", None) and lon in ("", None):
            lat = lon = None
        else:
            try: lat, lon = float(lat), float(lon)
            except (TypeError, ValueError) as exc: raise ValueError("Vul breedtegraad en lengtegraad in") from exc
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Coördinaten vallen buiten het geldige bereik")
        new = {"tariff_entity": entity, "price_source": price_source, "tariff_unit": unit, "price_field": price_field,
               "price_choice": price_choice, "supplier": supplier, "energy_tax_eur_kwh": energy_tax,
               "vat_percent": vat, "supplier_fee_eur_kwh_incl_vat": fee,
               "supplier_fee_confirmed": fee_confirmed,
               "tariff_valid_from": valid_from, "tariff_valid_to": valid_to,
               "weather_source": source, "weather_entities": cleaned_entities, "latitude": lat, "longitude": lon,
               "calculation_interval_minutes": interval, "mqtt_enabled": merged["mqtt_enabled"]}
        for key in ("forecast_methods", "active_method", "epex_training_days", "ml_threads", "epex_tariff_profile", "epex_tariff_confirmed",
                    "epex_multiplier", "epex_offset_eur_kwh", "timestral_model", "timestral_calendar", "timestral_context_days",
                    "history_days", "weather_region", "timestral_weather", "timestral_variant"):
            new[key] = merged[key]
        if "weather_enabled" in body:
            new["weather_enabled"] = merged["weather_enabled"]
        scope_keys = ("history_days", "tariff_entity", "price_source", "price_field", "tariff_unit", "price_choice", "supplier",
                      "energy_tax_eur_kwh", "vat_percent", "supplier_fee_eur_kwh_incl_vat", "tariff_valid_from", "tariff_valid_to")
        if any(new[key] != current.get(key) for key in scope_keys):
            new["history_cursor_utc"] = None
        saved = self.store.set_settings(new)
        self._analysis_cache = None
        if current.get("mqtt_enabled") and not saved.get("mqtt_enabled"):
            self._mqtt_exporter.stop(remove_entities=True)
        self._mqtt_exporter.enabled = saved["mqtt_enabled"]
        if any(new[key] != current.get(key) for key in new if key != "history_cursor_utc"):
            self._wake.set()
        return public_settings(saved)

    def research_settings(self) -> dict[str, Any]:
        from . import ned
        cfg = self.get_settings()
        statuses = self.store.source_statuses()
        sources = {key: status for key, status in statuses.items()
                   if key in {ned.SOURCE, "weather_by_location"} or key.startswith("energy_charts_nl_forecast:")}
        if "weather_by_location" not in sources:
            with closing(self.store._connect()) as db:
                row = db.execute("""SELECT issued_at FROM input_snapshots
                    WHERE source='weather_by_location' AND error IS NULL ORDER BY issued_at DESC LIMIT 1""").fetchone()
            if row:
                sources["weather_by_location"] = {"last_success": row[0], "last_attempt": row[0],
                                                  "error": None, "detail": {}}
        return {**{key: cfg[key] for key in RESEARCH_SETTINGS},
                "ned_key_configured": bool(ned.api_key(self.store.data_dir)), "sources": sources}

    def put_research_settings(self, body: Mapping[str, Any]) -> dict[str, Any]:
        from . import ned, season
        if set(body) - {*RESEARCH_SETTINGS, "ned_api_key"}:
            raise ValueError("Onbekende onderzoeksinstelling")
        current = self.get_settings()
        changes = {key: body[key] for key in RESEARCH_SETTINGS if key in body}
        if any(type(value) is not bool for value in changes.values()):
            raise ValueError("Zet de onderzoeksoptie aan of uit")
        active = changes.get("ned_data_enabled", current["ned_data_enabled"])
        key = ned.validate_key(body["ned_api_key"]) if "ned_api_key" in body else ""
        if active and not (key or ned.api_key(self.store.data_dir)):
            raise ValueError("Vul een NED API-sleutel in om gegevens te verzamelen")
        if key and active:
            ned.save_key(self.store.data_dir, key)
        if changes:
            self.store.set_settings(changes)
        if current["season_enabled"] and changes.get("season_enabled") is False:
            season.clear(self)
        if changes or key:
            self._research_wake.set()
        return self.research_settings()

    @staticmethod
    def _price_identity(settings: Mapping[str, Any]) -> str:
        if settings.get("price_source", "home_assistant") != "energy_charts_nl":
            return str(settings.get("tariff_entity") or "")
        payload = {key: settings.get(key) for key in ("price_source", "price_choice", "supplier",
                   "energy_tax_eur_kwh", "vat_percent", "supplier_fee_eur_kwh_incl_vat",
                   "tariff_valid_from", "tariff_valid_to")}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
        return f"energy_charts_nl:{digest}"

    def entity_list(self) -> dict[str, Any]:
        try:
            entities = self.ha.entities()
            return {"entities": entities, "error": None}
        except Exception as exc:
            return {"entities": [], "error": str(exc)}

    def _suggested_coordinates(self) -> dict[str, Any] | None:
        try:
            config = self.ha.config()
            lat, lon = config.get("latitude"), config.get("longitude")
            if lat is not None and lon is not None:
                lat, lon = float(lat), float(lon)
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    return {"latitude": lat, "longitude": lon, "source": "Home Assistant-configuratie; alleen voorstel"}
        except Exception:
            pass
        return None

    def status(self) -> dict[str, Any]:
        settings = self.get_settings()
        entity = self._price_identity(settings)
        configured = bool(entity)
        price_field = settings.get("price_field", "tax_included")
        archive_entity = self._archive_entity(entity, settings) if configured else ""
        sources = self.store.source_statuses()
        run, _ = self._latest_forecast(entity if configured else None, price_field if configured else None,
                                           settings.get("tariff_unit") if configured else None)
        archive = self.store.archive_summary(archive_entity) if configured else {"quarter_count": 0, "first_start": None, "last_end": None, "coverage_days": 0}
        errors = []
        for source, error in (("price", self._last_price_error), ("weather", self._last_weather_error), ("model", self._last_model_error)):
            if error is None:
                error = sources.get(source, {}).get("error")
            if source == "weather" and settings["active_method"] not in {"local", "v4"}:
                continue
            if source == "model" and not settings["forecast_methods"].get(settings["active_method"]):
                continue
            if error: errors.append({"source": source, "message": error})
        ps = sources.get("price", {}); ws = sources.get("weather", {})
        price_detail = ps.get("detail") or {}
        price_status_matches = (price_detail.get("identity", price_detail.get("entity_id")) == entity
                                and price_detail.get("price_field", "tax_included") == price_field
                                and price_detail.get("tariff_unit") == settings.get("tariff_unit"))
        price_last_success = ps.get("last_success") if price_status_matches else None
        stale = not price_last_success or self.clock().astimezone(UTC) - parse_dt(price_last_success) > timedelta(minutes=20)
        missing_inputs = []
        if settings["active_method"] in {"local", "v4"} and not ws.get("last_success"): missing_inputs.append("verwachte zon, wind en temperatuur")
        if not settings.get("tariff_unit") and settings.get("price_source") != "energy_charts_nl": missing_inputs.append("tariefunit in instellingen")
        saved_quality = self._saved_quality(settings, run)
        maturity = saved_quality["maturity"]
        reasons = list(run.get("reasons", [])) if run else ["Nog geen modelrun"]
        reasons.extend(maturity["reasons"])
        calibration = saved_quality.get("calibration", {})
        reasons.append("Empirische kwartierband lokaal geëvalueerd" if calibration.get("ready")
                       else "Kwartieronzekerheidsband is niet gekalibreerd")
        quality = {"label": "geëvalueerd" if maturity["ready"] else "voorlopig",
                   "reasons": sorted(set(reasons)),
                   "missing_inputs": missing_inputs, "coverage": archive.get("coverage_days", 0),
                   "coverage_ratio": archive.get("coverage_ratio", 0), "maturity": maturity}
        method_status = {}
        for name, enabled in settings["forecast_methods"].items():
            if not enabled:
                continue
            info = sources.get("method:" + name, {})
            retry = None
            if info.get("error") and info.get("last_attempt"):
                wait = max(settings["calculation_interval_minutes"], 60 if name == "epex" else 15)
                retry = utc_iso(parse_dt(info["last_attempt"]) + timedelta(minutes=wait))
            method_status[name] = {key: info.get(key) for key in ("last_success", "last_attempt", "error")}
            method_status[name]["retry_after"] = retry
            method_status[name]["usage"] = info.get("detail", {}).get("usage")
            if name == "epex":
                detail = info.get("detail", {})
                method_status[name].update(weather_observed=detail.get("weather_observed"),
                                           reused_model=detail.get("reused_model"))
        return {"ok": True, "configured": configured, "stale": stale, "errors": errors,
                "method_status": method_status,
                "mqtt": {"enabled": settings["mqtt_enabled"],
                         "connected": self._mqtt_exporter.transport is not None},
                "last_price_update": price_last_success, "last_weather_update": ws.get("last_success"),
                "price_changed_at": price_detail.get("changed_at") if price_status_matches else None,
                "weather_changed_at": ws.get("detail", {}).get("changed_at"),
                "last_model_update": run.get("issued_at") if run else None,
                "model_version": run.get("model_version") if run else None,
                "calculation_interval_minutes": settings["calculation_interval_minutes"],
                "quality": quality, "archive": archive,
                "sources": {"tariff_entity": settings.get("tariff_entity") or None,
                            "price_source": settings.get("price_source"), "price_choice": settings.get("price_choice"),
                            "supplier": settings.get("supplier"), "weather_source": settings.get("weather_source"), "active_method": settings["active_method"]},
                "location_suggestion": self._suggested_coordinates()}

    def _maturity(self, entity: str, now: datetime, archive: Mapping[str, Any],
                  price_field: str = "tax_included", archive_entity: str | None = None,
                  tariff_unit: str | None = None) -> dict[str, Any]:
        """Score saved forecasts against later actuals without changing their inputs.

        A daily comparison is usable only with at least 92 of the first 96
        forecast quarters realized and matched to causal seasonal-baseline
        points. MAE/bias are descriptive;
        this gate does not claim the model wins or that an uncertainty band is
        calibrated.
        """
        archive_entity = archive_entity or entity
        latest_run, _ = self._latest_forecast(entity, price_field, tariff_unit)
        cache_key = (archive.get("last_end"), latest_run.get("id") if latest_run else None,
                     now.astimezone(AMSTERDAM).date().isoformat())
        cache_scope = f"{entity}|{price_field}|{tariff_unit}|{archive_entity}|{self.get_settings()['active_method']}"
        cached = self._maturity_cache.get(cache_scope)
        if cached and cached[0] == cache_key:
            return cached[1]

        from .backtest import seasonal_quarter_baseline

        actuals = self.store.actual_quarters(archive_entity, now)
        actual_by_dt = {parse_dt(k): v for k, v in actuals.items()}
        from .methods import configured_version
        settings = self.get_settings()
        candidates = MethodStore(self.store, settings["active_method"],
                                 latest_run["model_version"] if latest_run else configured_version(settings["active_method"], settings)).daily_stored_forecasts(
                      entity, now - timedelta(days=30), now,
                      price_field, tariff_unit, include_history=True)
        by_day: dict[str, dict[str, Any]] = {}
        for snapshot in reversed(candidates):
            issued = parse_dt(snapshot["issued_at"])
            local_day = issued.astimezone(AMSTERDAM).date().isoformat()
            if local_day in by_day:
                continue
            point_starts = [parse_dt(point["start_utc"]) for point in snapshot.get("points", [])]
            if not point_starts:
                continue
            horizon_start = min(point_starts)
            horizon_end = horizon_start + timedelta(hours=24)
            if now < horizon_end:
                continue
            predictions: dict[datetime, float] = {}
            for point in snapshot.get("points", []):
                start = parse_dt(point["start_utc"])
                end = parse_dt(point["end_utc"])
                try: price = float(point["price"])
                except (TypeError, ValueError): continue
                if (horizon_start <= start < horizon_end and end <= horizon_end
                        and math.isfinite(price) and start in actual_by_dt):
                    predictions[start] = price
            if not predictions:
                continue
            baseline = seasonal_quarter_baseline(snapshot.get("history", []), issued, predictions)
            pairs = [(start, prediction, actual_by_dt[start]) for start, prediction in predictions.items()
                     if start in baseline]
            if len(pairs) < 92:
                continue
            errors = [prediction - actual for _, prediction, actual in pairs]
            baseline_errors = [baseline[start] - actual for start, _, actual in pairs]
            by_day[local_day] = {
                "date": local_day, "issued_at": utc_iso(issued), "n": len(pairs),
                "mae": sum(abs(error) for error in errors) / len(errors),
                "bias": sum(errors) / len(errors),
                "baseline_mae": sum(abs(error) for error in baseline_errors) / len(baseline_errors),
                "band_coverage": None, "band_n": 0,
            }

        daily = sorted(by_day.values(), key=lambda row: row["date"])[-7:]
        archive_ready = (float(archive.get("coverage_days", 0) or 0) >= 35
                         and float(archive.get("coverage_ratio", 0) or 0) >= .95)
        ready = archive_ready and len(daily) >= 7
        reasons = []
        if not archive_ready:
            reasons.append("Minimaal 35 dagen met ten minste 95% kwartierdekking ontbreken")
        if len(daily) < 7:
            reasons.append(f"{7-len(daily)} van 7 volwassen dagelijkse vergelijkingen ontbreken")
        if daily:
            n = sum(row["n"] for row in daily)
            metrics = {"daily_runs": len(daily), "n": n,
                       "mae": sum(row["mae"] * row["n"] for row in daily) / n,
                       "bias": sum(row["bias"] * row["n"] for row in daily) / n,
                       "baseline_mae": sum(row["baseline_mae"] * row["n"] for row in daily) / n,
                       "band_coverage": None, "band_n": 0,
                       "interpretation": "beschrijvende vergelijking; geen nauwkeurigheids- of banddekkingsclaim"}
        else:
            metrics = None
        result = {"ready": ready, "archive_ready": archive_ready,
                  "mature_daily_runs": len(daily), "required_daily_runs": 7,
                  "metrics": metrics, "daily": daily, "reasons": reasons}
        self._maturity_cache[cache_scope] = (cache_key, result)
        return result

    def _weather_snapshot(self, settings: Mapping[str, Any], now: datetime, force: bool = False) -> dict[str, Any] | None:
        old = self.store.latest_snapshot("weather", successful_only=True)
        expected_source = settings.get("weather_source")
        if old:
            old_payload = old["payload"]
            matches = old_payload.get("source") == expected_source
            if expected_source == "open_meteo":
                matches = matches and old_payload.get("profile") == settings["weather_region"]
                if settings["weather_region"]=="local" or self.open_meteo_fetcher is not fetch_open_meteo:
                    matches = matches and old_payload.get("location") == {"latitude": settings.get("latitude"),
                                                                             "longitude": settings.get("longitude")}
            else:
                matches = matches and old_payload.get("entities") == settings.get("weather_entities")
            if not matches:
                # Source changes are local configuration changes and require an
                # immediate new input snapshot; old data must not mask them.
                old = None
        if expected_source == "open_meteo":
            attempt_record = self.store.latest_snapshot("weather_attempt:open_meteo")
            attempted = parse_dt(attempt_record["issued_at"]) if attempt_record else None
            # Legacy injected adapters retain their hourly guard. Production regional
            # requests use the persistent shared cache/budget, including profile changes.
            if self.open_meteo_fetcher is not fetch_open_meteo and attempted and now - attempted < WEATHER_MAX_AGE:
                return old["payload"] if old else None
            if old and now - parse_dt(old["issued_at"]) < WEATHER_MAX_AGE:
                return old["payload"]
            lat, lon = settings.get("latitude"), settings.get("longitude")
            if (lat is None or lon is None) and settings["weather_region"] == "local":
                suggestion = self._suggested_coordinates()
                if suggestion:
                    raise WeatherError("Bevestig de voorgestelde HA-coördinaten in Instellingen voor Open-Meteo")
                raise WeatherError("Vul coördinaten in om Open-Meteo te gebruiken")
            # Persist provider-specific throttling before the network request so
            # switching HA/Open-Meteo or restarting cannot bypass the hourly cap.
            self.store.save_snapshot(now, "weather_attempt:open_meteo",
                                     {"location": {"latitude": lat, "longitude": lon}})
            if self.open_meteo_fetcher is fetch_open_meteo:
                from .weather import fetch_regional_weather
                snapshot = fetch_regional_weather(settings["weather_region"],lat,lon,now,self.store.data_dir,
                                                  research=settings["weather_research_enabled"])
            else: snapshot = self.open_meteo_fetcher(lat, lon, now)
            snapshot["profile"] = settings["weather_region"]
            snapshot["location"] = {"latitude": lat, "longitude": lon}
            return snapshot
        snapshot = fetch_ha_weather(self.ha, settings.get("weather_entities") or {}, now)
        snapshot["entities"] = dict(settings.get("weather_entities") or {})
        return snapshot

    def _market_model_history(self, entity: str, settings: Mapping[str, Any],
                              actual: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        """Add validated historical priors to model input, never the actual archive."""
        if (not entity.lower().startswith("sensor.zonneplan_")
                or settings.get("price_field") != "tax_included"
                or settings.get("tariff_unit") != "EUR/kWh"):
            return []
        cache = self.store.latest_snapshot("market_history", successful_only=True)
        if cache and now - parse_dt(cache["issued_at"]) < timedelta(hours=24):
            market = cache["payload"]
        else:
            try:
                market = fetch_market_history(now)
                self.store.save_snapshot(now, "market_history", market)
            except MarketHistoryError as exc:
                LOG.warning("Historische marktprijzen niet beschikbaar: %s", exc)
                market = cache["payload"] if cache and now - parse_dt(cache["issued_at"]) < timedelta(days=7) else None
        if not market:
            return []
        try:
            rows, calibration = derive_zonneplan_history(actual, market, now)
        except MarketHistoryError as exc:
            LOG.info("Historische marktprijzen niet gebruikt: %s", exc)
            return []
        if rows:
            self.store.set_source_status("market_history", success=True, attempted_at=now,
                                         detail={"source": market.get("source"), **calibration})
        return rows

    def refresh(self, force_weather: bool = False, force_model: bool = False) -> dict[str, Any]:
        with self._lock:
            now = self.clock().astimezone(UTC)
            settings = self.get_settings()
            configured_entity = settings.get("tariff_entity")
            if settings.get("price_source", "home_assistant") == "home_assistant" and not configured_entity:
                return {"ok": False, "message": "Kies eerst een tariefentiteit in Instellingen"}
            entity = self._price_identity(settings)
            market_mode = settings.get("price_source") == "energy_charts_nl"
            price_status = self.store.source_statuses().get("price", {})
            price_detail = price_status.get("detail") or {}
            same_price_source = (price_detail.get("identity") == entity and
                                 price_detail.get("entity_id") == configured_entity and
                                 price_detail.get("price_field", "tax_included") == settings.get("price_field", "tax_included") and
                                 price_detail.get("tariff_unit") == settings.get("tariff_unit"))
            last_attempt = price_status.get("last_attempt") if same_price_source else None
            if not force_model and last_attempt and now - parse_dt(last_attempt) < timedelta(minutes=1):
                return {"ok": True, "throttled": True, "message": "De prijsbron is zojuist bijgewerkt"}
            cursor_raw = settings.get("history_cursor_utc")
            cursor = parse_dt(cursor_raw) - timedelta(hours=1) if cursor_raw else now - timedelta(days=settings["history_days"])
            try:
                if market_mode:
                    market = fetch_prices(now)
                    current_prices = []
                    fetched_at = parse_dt(market.get("fetched_at"))
                    if fetched_at <= now:
                        for market_row in market.get("prices", []):
                            interval_start = parse_dt(market_row["start_utc"])
                            if interval_start <= now < interval_start + timedelta(minutes=15):
                                current_prices = [market_row]
                                break
                    # Keep the complete curve in this refresh's local variable
                    # for archive/model ingestion, but retain only the active
                    # interval in the periodically appended source snapshot.
                    market_snapshot = {key: value for key, value in market.items() if key != "prices"}
                    market_snapshot["prices"] = current_prices
                    self.store.save_snapshot(now, "energy_charts_market", market_snapshot)
                    quarter_rows, hourly_rows = price_rows(market, settings, entity, now), []
                    observed = now
                else:
                    quarter_rows, hourly_rows, observed = collect_price_data(
                        self.ha, configured_entity, now, history_days=settings["history_days"], tariff_unit=settings.get("tariff_unit") or None,
                        price_field=settings.get("price_field", "tax_included"), history_start=cursor)
                # HA history state semantics are not guaranteed to match the
                # selected tax-exclusive forecast field. Retain only the
                # explicitly selected published forecast values in that mode.
                if settings.get("price_field", "tax_included") == "tax_excluded":
                    quarter_rows = [row for row in quarter_rows if row.get("source") == "ha_forecast"]
                    hourly_rows = []
                archive_entity = self._archive_entity(entity, settings)
                for row in quarter_rows:
                    row["entity_id"] = archive_entity
                for row in hourly_rows:
                    row["entity_id"] = archive_entity
                # The compound key prevents entity, tax field, or scale changes
                # from mixing price values in one archive.
                changes = self.store.upsert_quarters(quarter_rows, count_changed=True)
                self.store.upsert_hourly(hourly_rows)
                settings["history_cursor_utc"] = utc_iso(now)
                self.store.set_settings({"history_cursor_utc": settings["history_cursor_utc"]})
                self.store.set_source_status("price", success=True, attempted_at=now,
                                             detail={"identity": entity, "entity_id": configured_entity,
                                                     "price_source": settings.get("price_source", "home_assistant"),
                                                     "price_field": settings.get("price_field", "tax_included"),
                                                     "tariff_unit": settings.get("tariff_unit"),
                                                     "archive_entity_id": archive_entity,
                                                     "changed_at": utc_iso(now) if changes else (
                                                         price_detail.get("changed_at") if same_price_source else None),
                                                     "rows": len(quarter_rows), "cursor": utc_iso(now)})
                self._last_price_error = None
                self.store.save_snapshot(now, "price", {"entity_id": entity, "count": len(quarter_rows),
                                                         "last_known_start": max((utc_iso(r["start_utc"]) for r in quarter_rows), default=None)})
            except Exception as exc:
                self._last_price_error = str(exc)
                self.store.set_source_status("price", success=False, attempted_at=now, error=str(exc),
                                             detail=price_detail if same_price_source else {})
                self.store.save_snapshot(now, "price", {}, error=str(exc))
                return {"ok": False, "message": str(exc)}

            weather: dict[str, Any] | None = None
            try:
                prior_weather = self.store.latest_snapshot("weather", successful_only=True)
                weather = (self._weather_snapshot(settings, now, force_weather)
                           if (settings["forecast_methods"]["timestral"] and settings["timestral_weather"] and settings["weather_source"] == "open_meteo") else None)
                old_weather = prior_weather["payload"] if prior_weather else {}
                weather_is_new = bool(weather) and any(weather.get(k) != old_weather.get(k)
                    for k in ("observed_at", "profile", "location", "hourly"))
                if weather_is_new:
                    grid = weather.pop("_research", None)
                    if grid:
                        try:
                            weather["regional_snapshot_id"] = self.store.save_snapshot(
                                parse_dt(grid["observed_at"]), "weather_by_location", grid)
                            self.store.set_source_status("weather_by_location", success=True, attempted_at=now,
                                                         detail={"locations": len(grid.get("locations", []))})
                        except (OSError, sqlite3.Error, ValueError):
                            LOG.exception("Extra weergegevens opslaan mislukt")
                            self.store.set_source_status("weather_by_location", success=False, attempted_at=now,
                                                         error="Weer per locatie kon niet worden opgeslagen")
                    changed_at = old_weather.get("changed_at", old_weather.get("observed_at"))
                    if any(weather.get(k) != old_weather.get(k) for k in ("profile", "location", "hourly")):
                        changed_at = utc_iso(now)
                    weather["changed_at"] = changed_at
                    self.store.save_snapshot(now, "weather", weather)
                    self.store.set_source_status("weather", success=True, attempted_at=now,
                                                 detail={"source": weather.get("source"), "changed_at": changed_at,
                                                         "hour_count": len(weather.get("hourly", {}))})
                elif weather:
                    weather.pop("_research", None)
                    weather = old_weather
                self._last_weather_error = None
            except Exception as exc:
                self._last_weather_error = str(exc)
                self.store.set_source_status("weather", success=False, attempted_at=now, error=str(exc),
                                             detail={"source": settings.get("weather_source")})
                old = self.store.latest_snapshot("weather", successful_only=True)
                if old and now-parse_dt(old["payload"].get("observed_at",old["issued_at"])) <= timedelta(hours=6):
                    cached=old["payload"]
                    matches=cached.get("source")==settings["weather_source"]
                    if settings["weather_source"]=="open_meteo":
                        matches=matches and cached.get("profile")==settings["weather_region"]
                        if settings["weather_region"]=="local": matches=matches and cached.get("location")=={"latitude":settings["latitude"],"longitude":settings["longitude"]}
                    else: matches=matches and cached.get("entities")==settings["weather_entities"]
                    if matches: weather=cached

            archive_entity = self._archive_entity(entity, settings)
            history = [row for row in self.store.quarters(archive_entity, start=now - timedelta(days=settings["history_days"]), as_of=now)
                       if row.get("quality", "valid") in {"valid", "published"}]
            # Market-feed future intervals are published day-ahead and cannot
            # enter a historical model fit before their intervals have elapsed.
            # Preserve the existing HA forecast-history model inputs.
            if market_mode:
                history = [row for row in history if parse_dt(row["end_utc"]) <= now]
            if not history and not settings["forecast_methods"].get("epex"):
                return {"ok": False, "message": "Er zijn nog geen historische kwartierprijzen om het model op te starten"}
            try:
                input_rows = [{"start_utc": r["start_utc"], "end_utc": r["end_utc"], "price": r["price"],
                               "published_at": r.get("published_at"), "source": r.get("source")} for r in history]
                return self._run_methods(input_rows, now, weather, None, settings, entity, force_model, [])
            except Exception as exc:
                LOG.exception("Forecastberekening mislukt")
                self._last_model_error = str(exc)
                self.store.set_source_status("model", success=False, attempted_at=now, error=str(exc))
                return {"ok": False, "message": str(exc)}

    def dashboard(self, day: date, window_hours: int, *, days: int = 1) -> dict[str, Any]:
        if window_hours not in VALID_WINDOWS:
            raise ValueError("window_hours moet 1, 2, 3 of 5 zijn")
        settings = self.get_settings(); entity = self._price_identity(settings)
        price_field = settings.get("price_field", "tax_included")
        if not entity:
            return {"current": None, "slots": [], "windows": {"known": [], "mixed": []},
                    "quality": {"label": "not_ready", "reasons": ["Kies een tariefentiteit"]},
                    "updated_at": None, "model_version": None}
        start, end = _amsterdam_day_utc_bounds(day)
        if days > 1:
            _, end = _amsterdam_day_utc_bounds(day + timedelta(days=days - 1))
        archive_entity = self._archive_entity(entity, settings)
        known_rows = self.store.quarters(archive_entity, start, end)
        known_map = {r["start_utc"]: r for r in known_rows}
        run, forecast_points = self._latest_forecast(entity, price_field, settings.get("tariff_unit"))
        pred_map = {r["start_utc"]: r for r in forecast_points}
        slots: list[dict[str, Any]] = []
        cursor = start
        now = self.clock().astimezone(UTC)
        while cursor < end:
            start_s = utc_iso(cursor); end_dt = cursor + timedelta(minutes=15); end_s = utc_iso(end_dt)
            k = known_map.get(start_s)
            p = pred_map.get(start_s)
            if k:
                slot = {"start": start_s, "end": end_s, "price": k["price"], "unit": k["unit"],
                        "status": "known", "source": k["source"], "lower": None, "upper": None, "reason": None}
            elif p:
                unit = settings.get("tariff_unit") or "EUR/kWh"
                slot = {"start": start_s, "end": end_s, "price": p["price"], "unit": unit,
                        "status": "predicted", "source": p["source"], "lower": p["lower_price"],
                        "upper": p["upper_price"], "reason": p["reason"]}
            else:
                slot = {"start": start_s, "end": end_s, "price": None,
                        "unit": settings.get("tariff_unit") or None, "status": "missing", "source": None,
                        "lower": None, "upper": None, "reason": "Geen bekende prijs of voorspelling"}
            slots.append(slot); cursor = end_dt
        known_windows, mixed_windows = _window_candidates(slots, window_hours, not_before=now)
        current_start = utc_iso(datetime.fromtimestamp((now.timestamp() // 900) * 900, UTC))
        current = next((s for s in slots if s["start"] == current_start), None)
        archive = self.store.archive_summary(archive_entity)
        saved_quality = self._saved_quality(settings, run)
        maturity = saved_quality["maturity"]
        quality_reasons = list(run["reasons"]) if run else ["Nog geen voorspelling"]
        quality_reasons.extend(maturity["reasons"])
        quality_reasons.append("Kwartieronzekerheidsband is niet gekalibreerd")
        forecast_quality = {"label": "geëvalueerd" if maturity["ready"] else "voorlopig",
                            "reasons": sorted(set(quality_reasons)),
                            "uncertainty": "Kwartieronzekerheidsband is niet gekalibreerd",
                            "band_calibrated": False,
                            "maturity": maturity, "calibration": saved_quality.get("calibration", {})}
        return {"current": current, "slots": slots,
                "windows": {"known": known_windows, "mixed": mixed_windows},
                "quality": forecast_quality,
                "updated_at": run["issued_at"] if run else None,
                "model_version": run["model_version"] if run else None,
                "method": {"id": settings["active_method"], "enabled": settings["forecast_methods"].get(settings["active_method"], False),
                           "timestral_model": settings.get("timestral_model") if settings["active_method"] == "timestral" else None,
                           "weather_region": (run.get("inputs",{}).get("weather_region") or (run.get("inputs",{}).get("weather_snapshot") or {}).get("profile")) if run else None},
                "archive": archive,
                "source": {"tariff_entity": entity, "price_field": settings.get("price_field"),
                           "price_source": settings.get("price_source"),
                           "price_choice": settings.get("price_choice"),
                           "supplier": settings.get("supplier"),
                           "weather_source": settings.get("weather_source")}}

    def _quality_key(self, settings, run):
        return json.dumps([self._price_identity(settings), settings["price_field"],
                           settings["tariff_unit"], settings["active_method"],
                           run["model_version"] if run else None])

    def _saved_quality(self, settings, run):
        if run:
            saved = self.store.read_quality(self._quality_key(settings, run))
            if saved and timedelta(0) <= self.clock() - parse_dt(saved["as_of"]) < timedelta(days=1):
                return saved
        return {"maturity": {"ready": False, "archive_ready": False, "mature_daily_runs": 0,
                "required_daily_runs": 7, "metrics": None, "daily": [],
                "reasons": ["Historische beoordeling nog niet beschikbaar"]}}

    def _refresh_quality(self):
        settings = self.get_settings()
        entity = self._price_identity(settings)
        if not entity:
            return
        run, _ = self._latest_forecast(entity, settings["price_field"], settings["tariff_unit"])
        if not run:
            return
        key = self._quality_key(settings, run)
        now = self.clock()
        previous = self.store.read_quality(key)
        if previous and previous["run_id"] == run["id"] and timedelta(0) <= now - parse_dt(previous["as_of"]) < timedelta(minutes=15):
            return
        archive_entity = self._archive_entity(entity, settings)
        maturity = self._maturity(entity, now, self.store.archive_summary(archive_entity),
                                  settings["price_field"], archive_entity, settings["tariff_unit"])
        calibration = self.analysis().get("calibration", {})
        if self.get_settings() == settings:
            self.store.write_quality(key, {"run_id": run["id"], "as_of": utc_iso(now),
                                           "maturity": maturity, "calibration": calibration})

    def timeline(self, window_hours: int = 1) -> dict[str, Any]:
        """One continuous local-day range, including the seventh forecast day."""
        if window_hours not in VALID_WINDOWS:
            raise ValueError("window_hours moet 1, 2, 3 of 5 zijn")
        today = self.clock().astimezone(AMSTERDAM).date()
        overview = self.dashboard(today, window_hours, days=8)
        slots = overview["slots"]
        calibration = overview["quality"].pop("calibration", {})
        if calibration.get("ready") and overview.get("updated_at"):
            band_widths = {row["horizon"]: row.get("half_width")
                           for row in calibration.get("bands", [])}
            issued = parse_dt(overview["updated_at"])
            for slot in slots:
                if slot["status"] != "predicted" or slot["price"] is None:
                    continue
                hours = (parse_dt(slot["start"]) - issued).total_seconds() / 3600
                horizon = "0-24h" if hours < 24 else "24-48h" if hours < 48 else "48-168h"
                radius = band_widths.get(horizon)
                if radius is not None and math.isfinite(float(radius)):
                    slot["lower"] = slot["price"] - radius
                    slot["upper"] = slot["price"] + radius
            nominal = round(100 * calibration["nominal_coverage"])
            observed = round(100 * calibration["observed_coverage"])
            holdout_n = sum(row.get("holdout_points", 0) for row in calibration["bands"])
            note = (f"Empirische {nominal}%-band op oudere runs gekalibreerd; "
                    f"op {holdout_n} latere kwartieren viel {observed}% binnen de band. "
                    "Historische dekking biedt geen garantie voor toekomstige prijzen.")
            overview["quality"]["uncertainty"] = note
            overview["quality"]["band_calibrated"] = True
            overview["quality"]["reasons"] = [reason for reason in overview["quality"]["reasons"]
                                               if "band is niet gekalibreerd" not in reason]
        return {**overview, "start_date": today.isoformat(), "end_date": (today + timedelta(days=7)).isoformat()}

    def analysis(self) -> dict[str, Any]:
        """Compare saved point-in-time forecasts with finalized local tariffs."""
        from .analysis import build_analysis

        settings = self.get_settings()
        entity = self._price_identity(settings)
        if not entity:
            return {"status": "not_configured", "unit": settings.get("tariff_unit"),
                    "summary": {"days": 0, "points": 0}, "horizons": [],
                    "comparisons": [], "calibration": {"ready": False,
                    "reason": "Kies eerst een tariefentiteit"}}
        now = self.clock().astimezone(UTC)
        key = (entity, settings.get("price_field", "tax_included"),
               settings.get("tariff_unit"), settings["active_method"], int(now.timestamp() // 900))
        if self._analysis_cache and self._analysis_cache[0] == key:
            return self._analysis_cache[1]
        result = build_analysis(self._method_store(), entity, self._archive_entity(entity, settings),
                                settings.get("price_field", "tax_included"),
                                settings.get("tariff_unit"), now)
        self._analysis_cache = key, result
        return result

    def _latest_forecast(self, entity=None, price_field=None, tariff_unit=None):
        settings = self.get_settings()
        method = settings["active_method"]
        if not settings["forecast_methods"].get(method):
            return None, []
        from .methods import configured_version
        return self.store.latest_forecast(entity, price_field, tariff_unit, method=method,
                                         model_version=configured_version(method, settings), include_history=False)

    def _method_store(self):
        settings = self.get_settings()
        run, _ = self._latest_forecast(self._price_identity(settings), settings["price_field"], settings["tariff_unit"])
        from .methods import configured_version
        return MethodStore(self.store, settings["active_method"],
                           run["model_version"] if run else configured_version(settings["active_method"], settings))

    def _runtime_settings(self, settings, method):
        def cancelled():
            if self._stop.is_set():
                return True
            current = self.get_settings()
            return (not current["forecast_methods"].get(method)
                    or current["weather_region"] != settings["weather_region"]
                    or (method == "timestral" and any(current[k] != settings[k] for k in
                        ("timestral_model", "timestral_calendar", "timestral_weather",
                         "timestral_variant", "timestral_context_days"))))

        return {**settings, "_data_dir": str(self.store.data_dir), "_priority": "live",
                "_cancel": cancelled}

    def timestral_status(self, model=None):
        from .local_runtime import timestral_status
        return {**timestral_status(self.store.data_dir, model if model is not None else self.get_settings()["timestral_model"]), "job": dict(self._download_job)}

    def _run_methods(self, history, now, weather, used_weather, settings, entity, force, extra_reasons):
        from .methods import epex_forecast, timestral_forecast, configured_version
        from .timestral_presets import effective_configuration
        runners = {
            "epex": lambda usage: epex_forecast(history, now, {"_usage": usage, **self._runtime_settings(settings, "epex"), "_epex_recheck": force}),
            "timestral": lambda usage: timestral_forecast(history, now, {"_usage": usage, **self._runtime_settings(settings, "timestral"), "_weather": weather, "_weather_error": self._last_weather_error}),
        }
        unit = settings.get("tariff_unit") or ((history[-1].get("unit") if history else None) or "EUR/MWh").replace("€/", "EUR/")
        scale = 1000.0 if unit == "EUR/kWh" else 1.0
        results = {}
        for method in sorted(settings["forecast_methods"], key=lambda m: m != settings["active_method"]):
            enabled = settings["forecast_methods"][method]
            if not enabled:
                continue
            # A user can switch off pending work while a previous method runs.
            if self._stop.is_set() or not self.get_settings()["forecast_methods"].get(method):
                continue
            # A fresh fetch timestamp is not a new observation for the price model.
            # Use the context actually relevant to the model, not the advancing history cursor.
            version = configured_version(method, settings)
            if method == "timestral":
                known = [r for r in history if r.get("price") is not None]
                effective = effective_configuration(settings)
                relevant = known[-effective["timestral_context_days"] * 96:]
                weather_values = weather.get("hourly") if weather and settings["timestral_weather"] else None
                if effective.get("_timestral_improved") and weather_values:
                    weather_values = {t: (v.get("solar_wm2"), v.get("wind_ms")) for t, v in weather_values.items()}
                evidence = [[(r["start_utc"], r["price"]) for r in relevant], weather_values]
            else:
                # Epex fetches its own external training/forecast inputs in its worker.
                evidence = [(r["start_utc"], r["price"]) for r in history[-192:]]
            signature = hashlib.sha256(json.dumps([version, evidence], sort_keys=True, default=str).encode()).hexdigest()
            previous, _ = self.store.latest_forecast(entity, settings["price_field"], settings["tariff_unit"], method=method,
                model_version=configured_version(method, settings), include_history=False, include_points=False)
            # Remote methods are bounded to hourly/interval refresh even when inputs change.
            interval = max(settings["calculation_interval_minutes"], 60 if method == "epex" else 15 if method == "timestral" else 0)
            recent = previous and now - parse_dt(previous["issued_at"]) < timedelta(minutes=interval)
            unchanged = previous and previous["inputs"].get("signature") == signature
            status = self.store.source_statuses().get("method:" + method, {})
            failed_recently = (status.get("error") and status.get("last_attempt")
                               and status.get("detail", {}).get("signature") == signature
                               and now - parse_dt(status["last_attempt"]) < timedelta(minutes=interval))
            if not force and failed_recently and method in {"epex", "timestral"}:
                results[method] = {"ok": False, "message": status["error"], "throttled": True}
                continue
            # One common morning issue before Dutch day-ahead publication. Use
            # the same window as the Epex feature sample, including after a restart.
            stamp = now.astimezone(UTC)
            morning = 8 <= stamp.hour < 10 and all(settings["forecast_methods"].values())
            due = morning and (not previous or parse_dt(previous["issued_at"]) <
                               stamp.replace(hour=8, minute=0, second=0, microsecond=0))
            reusable = method == "timestral" and unchanged and not status.get("error")
            if not force and not due and (recent or reusable):
                results[method] = {"ok": True, "unchanged": True, "points": 0,
                                   "model_version": previous["model_version"]}
                continue
            try:
                usage = {}
                run = runners[method](usage)
                known_starts = {r["start_utc"] for r in self.store.quarters(
                    self._archive_entity(entity, settings), as_of=now)
                    if r.get("quality", "valid") in {"valid", "published"}}
                points = [p for p in _field(run, "points", [])
                          if utc_iso(_field(p, "start_utc")) not in known_starts]
                weather_for_run = weather if method == "timestral" and settings["timestral_weather"] else None
                inputs = {"tariff_entity": entity, "tariff_unit": settings["tariff_unit"],
                          "price_field": settings["price_field"], "method": method, "evaluation_mode": "live",
                          "weather_snapshot": weather_for_run, "weather_model": None, "price_scale": scale,
                          "weather_region": settings["weather_region"] if method=="epex" else (weather_for_run or {}).get("profile"), "timestral_weather": settings["timestral_weather"],
                          "history": history, "signature": signature}
                if usage:
                    inputs["usage"] = usage
                if method == "epex" and _field(run, "epex_evidence", None):
                    inputs["epex_evidence"] = _field(run, "epex_evidence")
                if method == "timestral":
                    inputs.update(timestral_variant="improved" if effective.get("_timestral_improved") else "original",
                                  timestral_context_days=effective["timestral_context_days"],
                                  timestral_calendar=effective["timestral_calendar"])
                version = _field(run, "model_version", "unknown")
                quality = _field(run, "quality", "voorlopig")
                self.store.save_forecast(str(uuid.uuid4()), now, version, quality,
                    [*_field(run, "reasons", []), *extra_reasons], inputs,
                    [{"start_utc": _field(p, "start_utc"), "end_utc": _field(p, "end_utc"),
                      "price": _field(p, "price"), "lower": _field(p, "lower"), "upper": _field(p, "upper"),
                      "source": _field(p, "source", method), "reason": _field(p, "reason")} for p in points])
                self.store.set_source_status("method:" + method, success=True, attempted_at=now,
                                             detail={"model_version": version, "points": len(points), "usage": usage,
                                                     **(_field(run, "epex_status", {}) or {})})
                results[method] = {"ok": True, "points": len(points), "model_version": version, "quality": quality}
            except Exception as exc:
                self.store.set_source_status("method:" + method, success=False, attempted_at=now, error=str(exc),
                                             detail={"signature": signature, **(getattr(exc, "detail", {}) or {})})
                results[method] = {"ok": False, "message": str(exc)}
        active = results.get(settings["active_method"], {"ok": True, "points": 0, "disabled": True})
        self._last_model_error = None if active["ok"] else active.get("message")
        self.store.set_source_status("model", success=active["ok"], attempted_at=now,
                                     error=self._last_model_error, detail=active)
        if any(r.get("points") for r in results.values()):
            self._analysis_cache = None
        self.store.prune(now)
        return {**active, "methods": results}

    def start(self) -> None:
        if self._thread and self._thread.is_alive(): return
        from . import ned
        ned.migrate_key(self.store.data_dir)
        from . import model_comparisons
        try:
            model_comparisons.resume_pending(self)
        except (OSError, sqlite3.Error, ValueError):
            LOG.exception("Opgeslagen vergelijkingen konden niet worden geopend")
        self._stop.clear()
        self._wake.clear()
        self._research_wake.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="price-poller", daemon=True)
        self._thread.start()
        self._research_thread = threading.Thread(target=self._collect_research, daemon=True, name="research-data")
        self._research_thread.start()

    def _collect_research(self):
        from . import ned
        from .research_data import collect
        while not self._stop.is_set():
            self._research_wake.clear()
            try:
                if self.get_settings()["energy_research_enabled"]:
                    collect(self.store, self.clock, self._stop.is_set)
                ned.collect(self.store, self.clock,
                            lambda: self._stop.is_set() or not self.get_settings()["ned_data_enabled"])
            except Exception:
                LOG.exception("Onderzoeksgegevens ophalen mislukt")
            self._research_wake.wait(900)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._research_wake.set()
        if self._thread: self._thread.join(timeout=5)
        if self._research_thread: self._research_thread.join(timeout=5)
        self._mqtt_exporter.stop()

    def _publish_mqtt_snapshot(self) -> None:
        settings = self.get_settings()
        if not self._mqtt_exporter.enabled or not (settings.get("tariff_entity") or settings.get("price_source") == "energy_charts_nl"):
            return
        try:
            snapshot = self.timeline()
            if settings.get("price_source") == "energy_charts_nl":
                self._mqtt_exporter.publish(snapshot, snapshot, self.status(), self.current_market_prices())
            else:
                self._mqtt_exporter.publish(snapshot, snapshot, self.status())
        except Exception:
            LOG.exception("Optionele MQTT-publicatie mislukt")

    def current_market_prices(self) -> dict[str, Any]:
        """Return only a freshly fetched published market value for the live interval."""
        now = self.clock().astimezone(UTC)
        settings = self.get_settings()
        if settings.get("price_source") != "energy_charts_nl":
            return {}
        snapshot = self.store.latest_snapshot("energy_charts_market", successful_only=True)
        if not snapshot:
            return {}
        payload = snapshot["payload"]
        try:
            fetched = parse_dt(payload["fetched_at"])
            if fetched > now or now - fetched > timedelta(minutes=20):
                return {}
            latest_attempt = self.store.source_statuses().get("price", {}).get("last_attempt")
            price_error = self.store.source_statuses().get("price", {}).get("error")
            if price_error and latest_attempt and parse_dt(latest_attempt) >= fetched:
                return {}
            current_start = datetime.fromtimestamp((now.timestamp() // 900) * 900, UTC)
            raw_row = next((row for row in payload.get("prices", [])
                            if parse_dt(row["start_utc"]) == current_start
                            and parse_dt(row["start_utc"]) <= now < parse_dt(row["start_utc"]) + timedelta(minutes=15)), None)
            if raw_row is None:
                return {}
            raw = float(raw_row["market_eur_mwh"]) / 1000
            start = current_start.isoformat().replace("+00:00", "Z")
            end = (current_start + timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
            base = {"start": start, "end": end, "source": "Energy-Charts.info", "quality": "published", "fetched_at": payload["fetched_at"]}
            values = {"current_market_price": {**base, "price": raw}}
            try:
                values["current_all_in_price"] = {**base, "price": all_in_price(raw, settings=settings, interval_start=current_start)}
            except (KeyError, TypeError, ValueError, EnergyPriceError):
                pass
            return values
        except (KeyError, TypeError, ValueError):
            return {}

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh()
                self._publish_mqtt_snapshot()
                self._refresh_quality()
            except Exception: LOG.exception("Onverwachte fout in updatecyclus")
            settings = self.get_settings()
            interval = settings["calculation_interval_minutes"] * 60
            if settings.get("price_source") == "energy_charts_nl":
                now = self.clock().astimezone(UTC)
                next_quarter = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0) + timedelta(minutes=15)
                until_boundary = max(1, int((next_quarter - now).total_seconds()))
                interval = min(interval, 5 * 60, until_boundary)
            deadline = time.monotonic() + interval
            if settings["season_enabled"]:
                try:
                    from . import season
                    season.collect(self)
                except Exception:
                    LOG.exception("Dagsamenvattingen maken mislukt")
            self._wake.wait(max(0, deadline - time.monotonic()))
            self._wake.clear()


def make_handler(service: AppService, static_dir: str | None = None):
    from pathlib import Path
    from urllib.parse import unquote
    root = Path(static_dir) if static_dir else Path(__file__).resolve().parent / "static"

    class Handler(BaseHTTPRequestHandler):
        server_version = "Stroomvoorspeller/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.info("%s %s", self.address_string(), fmt % args)

        def _path(self) -> tuple[str, dict[str, list[str]]]:
            split = urlsplit(self.path)
            path = split.path
            marker = path.rfind("/api/")
            if marker >= 0: path = path[marker:]
            elif path.endswith("/api"): path = "/api"
            return path, parse_qs(split.query)

        def _send(self, status: int, payload: Any, content_type: str = "application/json; charset=utf-8") -> None:
            if content_type.startswith("application/json"):
                raw = json.dumps(_json_safe(payload), ensure_ascii=False, allow_nan=False).encode("utf-8")
            else: raw = payload
            self.send_response(status); self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw))); self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(raw)

        def do_GET(self) -> None:
            path, query = self._path()
            try:
                if path == "/api/storage":
                    from .data_management import storage_status
                    return self._send(200, storage_status(service, int(query.get("days", ["90"])[0])))
                if path == "/api/export":
                    from .data_management import export_archive
                    import shutil
                    period = query.get("days", ["30"])[0]
                    with export_archive(service, None if period == "all" else int(period)) as archive:
                        archive.seek(0, 2); size = archive.tell(); archive.seek(0)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/zip")
                        self.send_header("Content-Disposition", 'attachment; filename="stroomvoorspeller-analyse.zip"')
                        self.send_header("Content-Length", str(size))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.end_headers()
                        service._export_progress = {"state": "transferring", "bytes": size}
                        try:
                            shutil.copyfileobj(archive, self.wfile, length=65536)
                        except OSError:
                            service._export_progress = {"state": "failed", "bytes": size}
                            raise
                        service._export_progress = {"state": "done", "bytes": size}
                    return
                if path == "/api/export-status":
                    from .data_management import export_status
                    return self._send(200, export_status(service))
                if path == "/api/models":
                    from .timestral_models import MODELS
                    return self._send(200, {"models": [service.timestral_status(size) for size in MODELS]})
                if path == "/api/comparisons" or path.startswith("/api/comparisons/"):
                    return self._comparison_request(path, query)
                if path == "/api/methods":
                    from .comparison import comparison
                    selected = query.get("methods", [None])[0]
                    selected = None if selected is None else [] if selected == "none" else selected.split(",")
                    return self._send(200, comparison(service, mode=query.get("mode", ["live"])[0],
                        horizon=query.get("horizon", ["all"])[0], selected=selected, days=int(query.get("days", ["45"])[0]),
                        include_details=query.get("details", ["1"])[0] != "0"))
                if path == "/api/timestral": return self._send(200, service.timestral_status(query.get("model", [None])[0]))
                if path == "/api/seasons":
                    from .season import report
                    return self._send(200, report(service))
                if path == "/api/contributions":
                    from .contributions import report
                    return self._send(200, report(service))
                if path == "/api/quarter-analysis":
                    from .quarter_analysis import report
                    return self._send(200, report(service, int(query.get("days", ["45"])[0]),
                                                  int(query.get("lead", ["0"])[0]), query.get("scope", ["paired"])[0]))
                if path == "/api/forecast-review":
                    from .forecast_review import report
                    return self._send(200, report(service, days=int(query.get("days", ["14"])[0]),
                                                  hours=int(query.get("hours", ["2"])[0])))
                if path == "/api/forecast-review/day":
                    from .forecast_review import day_detail
                    raw = query.get("date", [""])[0]
                    day = date.fromisoformat(raw)
                    if day.isoformat() != raw:
                        raise ValueError("Kies een datum in het formaat YYYY-MM-DD")
                    return self._send(200, day_detail(service, day, days=int(query.get("days", ["14"])[0])))
                if path == "/api/history-job": return self._send(200, dict(service._history_job))
                if path == "/api/health": return self._send(200, {"ok": True, "service": "stroomvoorspeller"})
                if path == "/api/status": return self._send(200, service.status())
                if path == "/api/entities": return self._send(200, service.entity_list())
                if path == "/api/research-settings":
                    return self._send(200, service.research_settings())
                if path == "/api/settings":
                    result = public_settings(service.get_settings())
                    if query.get("location", ["1"])[0] != "0":
                        result["location_suggestion"] = service._suggested_coordinates()
                    return self._send(200, result)
                if path == "/api/dashboard":
                    day_raw = (query.get("date") or [datetime.now(AMSTERDAM).date().isoformat()])[0]
                    try: day = date.fromisoformat(day_raw)
                    except ValueError: return self._send(400, {"error": "date moet YYYY-MM-DD zijn"})
                    hours = int((query.get("window_hours") or ["1"])[0])
                    return self._send(200, service.dashboard(day, hours))
                if path == "/api/timeline":
                    hours = int((query.get("window_hours") or ["1"])[0])
                    return self._send(200, service.timeline(hours))
                if path == "/api/analysis": return self._send(200, service.analysis())
                if path == "/api/refresh": return self._send(200, service.refresh())
                if path in {"/", "/index.html"}:
                    index = root / "index.html"
                    if index.is_file(): return self._send(200, index.read_bytes(), "text/html; charset=utf-8")
                if path.startswith("/") and "/" not in path[1:]:
                    candidate = (root / unquote(path.lstrip("/"))).resolve()
                    if root.resolve() in candidate.parents and candidate.is_file():
                        typ = "text/plain; charset=utf-8"
                        if candidate.suffix == ".js": typ = "application/javascript; charset=utf-8"
                        elif candidate.suffix == ".css": typ = "text/css; charset=utf-8"
                        elif candidate.suffix == ".png": typ = "image/png"
                        elif candidate.suffix == ".svg": typ = "image/svg+xml"
                        return self._send(200, candidate.read_bytes(), typ)
                return self._send(404, {"error": "not found"})
            except (ValueError, TypeError) as exc: return self._send(400, {"error": str(exc)})
            except Exception as exc:
                LOG.exception("GET %s mislukt", path)
                return self._send(503, {"error": str(exc)})

        def do_PUT(self) -> None:
            path, _ = self._path()
            if path not in {"/api/settings", "/api/research-settings"}:
                return self._send(404, {"error": "not found"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > 64 * 1024: return self._send(413, {"error": "request body te groot of leeg"})
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict): return self._send(400, {"error": "JSON-object verwacht"})
                settings = service.put_research_settings if path == "/api/research-settings" else service.put_settings
                return self._send(200, settings(body))
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                return self._send(400, {"error": str(exc)})
            except Exception as exc:
                LOG.exception("Settings opslaan mislukt")
                return self._send(503, {"error": str(exc)})

        def _comparison_request(self, path, query):
            from . import model_comparisons as jobs
            from .model_comparison_scores import report
            parts = path.strip("/").split("/")[2:]
            try:
                if self.command == "GET":
                    if not parts:
                        return self._send(200, jobs.status(service))
                    if len(parts) == 2 and parts[1] in ("csv", "json"):
                        payload = jobs.export_report(service, *parts)
                        self.send_response(200)
                        self.send_header("Content-Type", "text/csv; charset=utf-8" if parts[1] == "csv" else "application/json")
                        self.send_header("Content-Disposition", f'attachment; filename="modelvergelijking.{parts[1]}"')
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        return self.wfile.write(payload)
                    if len(parts) == 1:
                        job = jobs.status(service, parts[0], include_rows=False)
                        results = report({**job, "rows": jobs.report_rows(service, parts[0])},
                                         query.get("issue", [None])[0])
                        return self._send(200, {**job, "results": results})
                if self.command == "POST":
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 16384 or self.headers.get_content_type() != "application/json":
                        raise ValueError("Stuur de vergelijking als JSON")
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict):
                        raise ValueError("Ongeldige vergelijking")
                    if parts == ["preview"]:
                        return self._send(200, jobs.preview(service, body))
                    if not parts:
                        confirmed = body.pop("confirmed", False) is True
                        return self._send(202, jobs.start(service, body, confirmed=confirmed))
                    if len(parts) == 2 and parts[1] in ("pause", "resume", "cancel", "restart"):
                        return self._send(200, jobs.action(service, *parts, confirmed=body.get("confirmed") is True))
                if self.command == "DELETE" and len(parts) == 1:
                    return self._send(200, jobs.action(service, parts[0], "delete"))
                return self._send(404, {"error":"Onbekende vergelijkingsactie"})
            except (TypeError, ValueError, KeyError) as exc:
                return self._send(400, {"error": str(exc)})
            except (OSError, sqlite3.Error, RuntimeError):
                LOG.exception("Vergelijkingsopdracht mislukt")
                return self._send(503, {"error":"Vergelijken lukt nu niet. Controleer de beschikbare opslag."})

        def do_POST(self) -> None:
            path, query = self._path()
            if path == "/api/research-settings/ned-test":
                from . import ned
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 <= size <= 2048:
                        raise ValueError("Ongeldige aanvraag voor de NED-verbinding")
                    body = json.loads(self.rfile.read(size)) if size else {}
                    if not isinstance(body, dict) or set(body) - {"ned_api_key"}:
                        raise ValueError("Onbekende instelling voor de NED-verbinding")
                    key = ned.validate_key(body.get("ned_api_key", ned.api_key(service.store.data_dir)))
                except (ValueError, TypeError) as exc:
                    return self._send(400, {"error": str(exc)})
                try:
                    return self._send(200, ned.test_connection(key, service.clock))
                except (ValueError, OSError) as exc:
                    return self._send(503, {"error": str(exc)})
            if path == "/api/comparisons" or path.startswith("/api/comparisons/"):
                return self._comparison_request(path, query)
            if path == "/api/epex/diagnose":
                from .local_runtime import run_local
                settings = service.get_settings()
                if not settings["forecast_methods"]["epex"]:
                    return self._send(400, {"error": "Schakel EpexPredictor eerst in"})
                try:
                    result = run_local("epex_diagnose", {k: settings[k] for k in ("weather_region", "latitude", "longitude")},
                                       service._runtime_settings(settings, "epex"), timeout=30)
                    return self._send(200, result)
                except (ValueError, OSError) as exc:
                    return self._send(503, {"error": str(exc)})
            if path == "/api/storage/cleanup":
                from .data_management import cleanup
                try:
                    if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                        raise ValueError("Gebruik application/json voor een opruimopdracht")
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 2048: raise ValueError("Opruimkeuze ontbreekt")
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict): raise ValueError("Opruimkeuze ontbreekt")
                    return self._send(200, cleanup(service, body))
                except (ValueError, TypeError) as exc: return self._send(400, {"error": str(exc)})
                except Exception:
                    LOG.exception("Opruimen mislukt")
                    return self._send(503, {"error": "Opruimen is niet afgerond; controleer vrije ruimte en probeer later opnieuw"})
            if path == "/api/timestral/download":
                from .local_runtime import start_download
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 1024: raise ValueError("Downloadbevestiging ontbreekt")
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict): raise ValueError("Downloadbevestiging ontbreekt")
                    return self._send(202, start_download(service, body.get("confirmed"), body.get("model")))
                except (ValueError, TypeError) as exc: return self._send(400, {"error": str(exc)})
            if path == "/api/history-test":
                from .comparison import start_history_test
                try: return self._send(202, start_history_test(service, int(query.get("horizon_hours", ["48"])[0]), query.get("weather", ["stored"])[0]))
                except ValueError as exc: return self._send(400, {"error": str(exc)})
            if path != "/api/calculate": return self._send(404, {"error": "not found"})
            try:
                result = service.refresh(force_model=True)
                if result.get("ok") and hasattr(service, "_publish_mqtt_snapshot"):
                    service._publish_mqtt_snapshot()
                return self._send(200 if result.get("ok") else 503, result)
            except Exception as exc:
                LOG.exception("Handmatige berekening mislukt")
                return self._send(503, {"error": str(exc)})

        def do_DELETE(self) -> None:
            path, query = self._path()
            if path.startswith("/api/comparisons/"):
                return self._comparison_request(path, query)
            return self._send(405, {"error": "method not allowed"})

        def do_PATCH(self) -> None:
            return self._send(405, {"error": "method not allowed"})

    return Handler


def serve(host: str = "0.0.0.0", port: int = 8099) -> None:
    from contextlib import closing
    from .compact_database import compact_on_start

    class Starting(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/health":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b'{"ok":true,"service":"stroomvoorspeller","starting":true}')
                return
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Retry-After", "10")
            self.send_header("Refresh", "10")
            self.end_headers()
            self.wfile.write("Stroomvoorspeller start op en controleert de database. Dit kan enkele minuten duren.".encode())

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    server = ThreadingHTTPServer((host, port), Starting)
    server.daemon_threads = True
    listener = threading.Thread(target=server.serve_forever, name="http-listener", daemon=True)
    listener.start()
    app = None
    try:
        store = Store()
        LOG.info("Controle of de database moet worden omgezet")
        try:
            converted = compact_on_start(store.path) if os.name == "posix" else None
            if converted:
                before, after, runs = converted
                LOG.info("Database omgezet: %.2f GiB → %.2f GiB, %d inline-invoerrecords omgezet", before / 2**30, after / 2**30, runs)
        except (OSError, ValueError, sqlite3.Error):
            LOG.exception("Automatische databaseomzetting niet uitgevoerd")
        with closing(store._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
        app = AppService(store=store)
        app.start()
        server.RequestHandlerClass = make_handler(app)
        LOG.info("Listening on %s:%d (Ingress only; no host port binding)", host, port)
        listener.join()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        if app is not None:
            app.stop()


if __name__ == "__main__":
    serve(port=int(os.environ.get("PORT", "8099")))
