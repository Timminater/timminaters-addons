"""Private CLI child for bundled ML. No HTTP server and no arbitrary commands."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import sys

from .local_runtime import WEIGHTS_SHA256, WEIGHTS_BYTES
from .timestral_models import model_spec

CONFIG_SHA256 = model_spec("209M")["config_sha256"]
# Timestral's official package uses absolute 'timestral' imports internally.
sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))


def model_dir(size="209M"):
    return Path(os.environ["DATA_DIR"]) / "models" / model_spec(size)["folder"]


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_model(folder, spec=None):
    size = spec["bytes"] if spec else WEIGHTS_BYTES
    sha = spec["sha256"] if spec else WEIGHTS_SHA256
    config_sha = spec["config_sha256"] if spec else CONFIG_SHA256
    try:
        valid = ((folder / "LICENSE").is_file()
                 and (folder / "model.safetensors").stat().st_size == size
                 and digest(folder / "model.safetensors") == sha
                 and digest(folder / "config.json") == config_sha)
    except OSError:
        valid = False
    if not valid:
        (folder / "verified.json").unlink(missing_ok=True)
        raise ValueError("Timestral-bestanden ontbreken of SHA-256 klopt niet; download het model opnieuw")


def download_timestral(payload):
    from huggingface_hub import snapshot_download
    spec = model_spec(payload.get("model_size", "209M"))
    folder = model_dir(payload.get("model_size", "209M"))
    folder.mkdir(parents=True, exist_ok=True)
    snapshot_download(spec["repo"], revision=spec["revision"], token=False, local_dir=folder,
                      allow_patterns=["config.json", "model.safetensors", "LICENSE"], max_workers=1)
    verify_model(folder, spec)
    marker = folder / "verified.json"
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(json.dumps({"revision": spec["revision"], "sha256": spec["sha256"]}))
    temporary.replace(marker)
    return {"ready": True, "revision": spec["revision"], "model": spec["repo"]}


def validate_timestral(payload):
    context, horizon = payload.get("context"), payload.get("prediction_length")
    if (not isinstance(context, list) or not 192 <= len(context) <= 8640
            or type(horizon) is not int or not 1 <= horizon <= 672):
        raise ValueError("Timestral verwacht 192–8640 historische en 1–672 toekomstige kwartieren")
    if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in context):
        raise ValueError("Timestral-prijzen moeten eindig zijn; gebruik null voor ontbrekende waarden")
    if sum(v is not None for v in context) < 192:
        raise ValueError("Minstens 192 echte kwartieren nodig")
    if type(payload.get("calendar", False)) is not bool: raise ValueError("Ongeldige Timestral-kalenderkeuze")
    if payload.get("calendar"):
        from .timestral_calendar import weekend_covariate
        weekend_covariate(payload.get("context_start"), len(context)+horizon)
    weather_layout = payload.get("weather_layout", "solar_wind_temperature")
    if weather_layout not in ("solar_wind_temperature", "solar_wind"):
        raise ValueError("Onbekende Timestral-weerindeling")
    if weather_layout == "solar_wind" and ("weather" not in payload or not payload.get("calendar")):
        raise ValueError("Zon en wind vereisen volledige weerinvoer en weekendinformatie")
    if "weather" in payload:
        from .timestral_weather import validate_covariates
        validate_covariates(payload["weather"],len(context),horizon,
                            count=2 if weather_layout == "solar_wind" else 3)
    return context, horizon


def infer_timestral(payload):
    context, horizon = validate_timestral(payload)
    spec = model_spec(payload.get("model_size", "209M"))
    folder = model_dir(payload.get("model_size", "209M"))
    if not (folder / "verified.json").is_file():
        raise ValueError("Download en bevestig Timestral eerst in Instellingen")
    verify_model(folder, spec)
    import numpy as np
    import torch
    from timestral import TimestralForecaster
    torch.set_num_threads(payload["threads"])
    # A local folder + local_files_only + offline environment: NEVER download here.
    model = TimestralForecaster.from_pretrained(folder, device="cpu", token=False, local_files_only=True)
    calendar = payload.get("calendar", False)
    if type(calendar) is not bool: raise ValueError("Ongeldige Timestral-kalenderkeuze")
    kwargs = {}
    if calendar:
        from .timestral_calendar import weekend_covariate
        codes = weekend_covariate(payload.get("context_start"), len(context)+horizon)
        kwargs["categorical_known_covariates"] = np.asarray(codes, dtype=np.float32)[None, :, :]
    if "weather" in payload:
        kwargs["known_covariates"] = np.asarray(payload["weather"], dtype=np.float32)[None, :, :]
    forecast = model.forecast(np.asarray([np.nan if v is None else v for v in context], dtype=np.float32),
                              prediction_length=horizon, clip_nonnegative=False, **kwargs)
    return {"model": spec["repo"], "revision": spec["revision"], "calendar": calendar, "weather": "weather" in payload,
            "weather_layout": payload.get("weather_layout", "solar_wind_temperature"),
            "median": forecast.median.reshape(-1).tolist(),
            "lower": forecast.quantile(.1).reshape(-1).tolist(),
            "upper": forecast.quantile(.9).reshape(-1).tolist()}


async def infer_epex(payload):
    from .epex_worker import infer
    return await infer(payload)



def main():
    try:
        if len(sys.argv) != 2:
            raise ValueError("Lokale rekenopdracht ontbreekt")
        raw = sys.stdin.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("Te grote lokale rekenopdracht")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or type(payload.get("threads")) is not int or not 1 <= payload["threads"] <= 4:
            raise ValueError("Ongeldig aantal CPU-threads")
        operation = sys.argv[1]
        if operation == "timestral_download":
            result = download_timestral(payload)
        elif operation == "timestral":
            result = infer_timestral(payload)
        elif operation == "epex_diagnose":
            import asyncio
            from .epex_worker import diagnose
            result = asyncio.run(diagnose(payload))
        elif operation == "epex":
            import asyncio
            result = asyncio.run(infer_epex(payload))
        else:
            raise ValueError("Onbekende lokale rekenopdracht")
        if operation in ("timestral", "epex") and sys.platform == "linux":
            import resource
            usage = resource.getrusage(resource.RUSAGE_SELF)
            result["_usage"] = {"cpu_s": round(usage.ru_utime + usage.ru_stime, 3),
                                "peak_mib": round(usage.ru_maxrss / 1024, 1)}
        print(json.dumps(result, allow_nan=False))
    except Exception as exc:
        # Fixed public messages, no raw transport URLs, tokens, or training arrays.
        message = str(exc) if isinstance(exc, ValueError) else "Lokale ML-module mislukt (" + type(exc).__name__ + "); controleer data, geheugen en netwerk"
        result = {"error": message}
        if isinstance(exc, ValueError) and isinstance(getattr(exc, "detail", None), dict):
            result["detail"] = exc.detail
        print(json.dumps(result, allow_nan=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
