"""Driver-aware extension of the route-level Model E regression.

Model E-Driver deliberately keeps the old Model E style: route-summary terms
are combined by one shared linear model.  Driver profiles do not select a
different coefficient set.  Instead, their generated speed traces change the
average speed, the distance-weighted aerodynamic speed, cumulative climbing,
and positive acceleration work supplied to the regression.

Unlike the historical Model E, time-based auxiliary loads are added exactly
after propulsion is predicted, and propulsion is clamped at zero.  The public
interface uses miles, mph, degF, lb, ft, kWh, and kWh/mile.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import math
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from .model_f import (
    HVAC_MODES,
    PLAUSIBILITY_BAND_KWH_PER_MILE,
    TraceFeatures,
    VehicleConfig,
    resolve_hvac_kw,
    simulate_trace_physics,
)


MODEL_VERSION = "model_e_driver_v1"
REFERENCE_TEMPERATURE_F = 68.0

# The centering/scaling below changes only coefficient units, not the linear
# function class.  Centering temperature makes b0 and the v_aero^2 main effect
# interpretable at 68 degF.  klb/kft keep the numerical scales reasonable.
FEATURE_NAMES = (
    "distance_miles",
    "average_speed_mph_distance_miles",
    "temperature_delta_f_distance_miles",
    "weight_klb_distance_miles",
    "aero_speed_squared_mph2_distance_miles",
    "aero_speed_squared_temperature_delta_distance",
    "aero_speed_squared_altitude_kft_distance",
    "weight_klb_elevation_gain_kft",
    "weight_klb_elevation_loss_kft",
    "positive_acceleration_work_kwh",
)

_DEFAULT_RESULTS = Path(__file__).resolve().parent.parent / "model_e_driver_results.json"


def _finite(name: str, value: float, *, minimum: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if minimum is not None and result < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return result


def feature_values(
    trace: TraceFeatures,
    temperature_f: float,
    gross_weight_lb: float,
    baseline_altitude_ft: float,
) -> dict[str, float]:
    """Build the ten Model E-Driver total-route regression terms.

    ``aerodynamic_speed_squared_mph2`` is calculated from the trace as
    ``sum(v^3 dt) / sum(v dt)``.  It therefore replaces every historical
    occurrence of average-speed squared rather than being added beside it.
    """
    distance = _finite("distance_miles", trace.distance_miles, minimum=0.0)
    average_speed = _finite("average_speed_mph", trace.average_speed_mph, minimum=0.0)
    aero_speed_squared = _finite(
        "aerodynamic_speed_squared_mph2",
        trace.aerodynamic_speed_squared_mph2,
        minimum=0.0,
    )
    temperature_delta = _finite("temperature_f", temperature_f) - REFERENCE_TEMPERATURE_F
    weight_klb = _finite("gross_weight_lb", gross_weight_lb, minimum=1.0) / 1000.0
    altitude_kft = _finite("baseline_altitude_ft", baseline_altitude_ft) / 1000.0
    gain_kft = _finite("elevation_gain_ft", trace.elevation_gain_ft, minimum=0.0) / 1000.0
    loss_kft = _finite("elevation_loss_ft", trace.elevation_loss_ft, minimum=0.0) / 1000.0

    return {
        "distance_miles": distance,
        "average_speed_mph_distance_miles": average_speed * distance,
        "temperature_delta_f_distance_miles": temperature_delta * distance,
        "weight_klb_distance_miles": weight_klb * distance,
        "aero_speed_squared_mph2_distance_miles": aero_speed_squared * distance,
        "aero_speed_squared_temperature_delta_distance": (
            aero_speed_squared * temperature_delta * distance
        ),
        "aero_speed_squared_altitude_kft_distance": (
            aero_speed_squared * altitude_kft * distance
        ),
        "weight_klb_elevation_gain_kft": weight_klb * gain_kft,
        "weight_klb_elevation_loss_kft": weight_klb * loss_kft,
        "positive_acceleration_work_kwh": _finite(
            "acceleration_work_kwh", trace.acceleration_work_kwh, minimum=0.0
        ),
    }


def feature_vector(
    trace: TraceFeatures,
    temperature_f: float,
    gross_weight_lb: float,
    baseline_altitude_ft: float,
) -> np.ndarray:
    values = feature_values(trace, temperature_f, gross_weight_lb, baseline_altitude_ft)
    return np.asarray([values[name] for name in FEATURE_NAMES], dtype=float)


def load_model_e_driver(path: str | Path | None = None) -> dict:
    artifact_path = _DEFAULT_RESULTS if path is None else Path(path)
    with open(artifact_path, "r", encoding="utf-8") as handle:
        artifact = json.load(handle)
    if artifact.get("model_version") != MODEL_VERSION:
        raise ValueError(f"unsupported Model E-Driver artifact version in {artifact_path}")
    if tuple(artifact.get("feature_names", ())) != FEATURE_NAMES:
        raise ValueError(f"Model E-Driver feature schema mismatch in {artifact_path}")
    coefficients = artifact.get("coefficients")
    if not isinstance(coefficients, Mapping) or set(coefficients) != set(FEATURE_NAMES):
        raise ValueError(f"Model E-Driver coefficients are missing or malformed in {artifact_path}")
    artifact["source"] = str(artifact_path)
    return artifact


def predict_propulsion_from_features(
    trace: TraceFeatures,
    temperature_f: float,
    gross_weight_lb: float,
    baseline_altitude_ft: float,
    artifact: Mapping,
) -> tuple[float, float]:
    vector = feature_vector(trace, temperature_f, gross_weight_lb, baseline_altitude_ft)
    beta = np.asarray([float(artifact["coefficients"][name]) for name in FEATURE_NAMES])
    raw = float(vector @ beta)
    return max(0.0, raw), raw


def _ood_warnings(artifact: Mapping, values: Mapping[str, float]) -> list[str]:
    result = []
    domain = artifact.get("training_domain", {})
    for name, value in values.items():
        limits = domain.get(name)
        if limits and not (float(limits[0]) <= float(value) <= float(limits[1])):
            result.append(f"{name}_outside_training_domain")
    return result


def predict_from_trace(
    timestamps_seconds: Sequence[float],
    speeds_mph: Sequence[float],
    elevations_ft: Sequence[float],
    temperature_f: float,
    gross_weight_lb: float,
    *,
    hvac_mode: str | float = "off",
    base_aux_kw: float | None = None,
    epto_kw: float | None = None,
    model: Mapping | None = None,
    model_path: str | Path | None = None,
) -> dict:
    """Predict Model E-Driver energy from an observed or generated trace."""
    artifact = load_model_e_driver(model_path) if model is None else dict(model)
    vehicle_raw = artifact.get("vehicle_config", {})
    vehicle = VehicleConfig(**{
        name: vehicle_raw[name]
        for name in asdict(VehicleConfig())
        if name in vehicle_raw
    })
    base_kw = vehicle.base_aux_kw if base_aux_kw is None else _finite(
        "base_aux_kw", base_aux_kw, minimum=0.0
    )
    epto = vehicle.epto_kw if epto_kw is None else _finite("epto_kw", epto_kw, minimum=0.0)
    hvac_kw = resolve_hvac_kw(hvac_mode, artifact.get("hvac_modes", HVAC_MODES))
    physics = simulate_trace_physics(
        timestamps_seconds,
        speeds_mph,
        elevations_ft,
        temperature_f,
        gross_weight_lb,
        hvac_mode=hvac_kw,
        base_aux_kw=base_kw,
        epto_kw=epto,
        vehicle=vehicle,
    )
    propulsion, raw_propulsion = predict_propulsion_from_features(
        physics.features,
        temperature_f,
        gross_weight_lb,
        float(elevations_ft[0]),
        artifact,
    )
    total = propulsion + physics.base_aux_kwh + physics.epto_kwh + physics.hvac_kwh
    distance = physics.features.distance_miles
    low, high = artifact.get(
        "plausibility_band_kwh_per_mile", PLAUSIBILITY_BAND_KWH_PER_MILE
    )
    rate = total / distance if distance > 0 else None
    if rate is None:
        plausibility = "not_available"
    elif rate < low:
        plausibility = "below_reference_band"
    elif rate > high:
        plausibility = "above_reference_band"
    else:
        plausibility = "within_reference_band"
    warnings = list(physics.warnings)
    warnings.extend(_ood_warnings(artifact, {
        "distance_miles": physics.features.distance_miles,
        "average_speed_mph": physics.features.average_speed_mph,
        "aerodynamic_speed_squared_mph2": physics.features.aerodynamic_speed_squared_mph2,
        "temperature_f": float(temperature_f),
        "gross_weight_lb": float(gross_weight_lb),
        "baseline_altitude_ft": float(elevations_ft[0]),
    }))
    return {
        "model_version": artifact["model_version"],
        "energy_kwh": total,
        "kwh_per_mile": rate,
        "components_kwh": {
            "propulsion": propulsion,
            "base_aux": physics.base_aux_kwh,
            "epto": physics.epto_kwh,
            "hvac": physics.hvac_kwh,
        },
        "raw_propulsion_kwh": raw_propulsion,
        "regression_terms": feature_values(
            physics.features, temperature_f, gross_weight_lb, float(elevations_ft[0])
        ),
        "behavior_metrics": asdict(physics.features),
        "plausibility": {
            "status": plausibility,
            "reference_band_kwh_per_mile": [float(low), float(high)],
            "is_training_constraint": False,
        },
        "warnings": sorted(set(warnings)),
    }


__all__ = [
    "FEATURE_NAMES",
    "MODEL_VERSION",
    "REFERENCE_TEMPERATURE_F",
    "feature_values",
    "feature_vector",
    "load_model_e_driver",
    "predict_from_trace",
    "predict_propulsion_from_features",
]
