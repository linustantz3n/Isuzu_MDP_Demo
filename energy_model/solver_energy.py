"""City NN adapter for aggregate solver legs, not measured driving traces."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from threading import RLock

from .city_nn_runtime import DEFAULT_MODEL_PATH, check_simulator, predict_trace, validate_runtime_artifact
from .driving_v2 import Road, STYLES, VERSION, configuration_hash, simulate
from .model_f import MPH_TO_MPS

ADAPTER_VERSION = "aggregate_leg_dynamics_v2"
MAX_BATCH = 128
ASSUMPTIONS = [
    "Synthetic endpoint-to-endpoint trace; no inferred intermediate stops.",
    "Shared driving_v2 dynamics; no post-simulation speed or duration scaling.",
    "Input duration supplies distance/time traffic speed; returned duration is simulated.",
    "Posted speed limit is unknown unless supplied; it is not inferred from average speed.",
    "Elevation interpolated between endpoints; intermediate hills are unknown.",
    "Fixed traffic snapshot; no regeneration or unloading energy.",
    "Per-leg NN use requires separate validation; original route accuracy does not transfer.",
]


class EnergyError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def normalize_leg(leg):
    if not isinstance(leg, dict):
        raise EnergyError("bad_request", "Each leg must be an object")
    result = {}
    for key in ("distance_m", "duration_seconds", "elevation_from_m", "elevation_to_m",
                "gross_weight_lb", "temperature_c"):
        value = leg.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise EnergyError("bad_request", f"{key} must be a finite number")
        result[key] = float(value)
    d, t = result["distance_m"], result["duration_seconds"]
    if not 0 <= d <= 1_000_000 or not 0 <= t <= 86400 or (d > 0 and t <= 0):
        raise EnergyError("bad_request", "Leg distance must be 0–1000 km and duration 0–24 h; driving requires positive duration")
    if d == 0 and result["elevation_from_m"] != result["elevation_to_m"]:
        raise EnergyError("bad_request", "A zero-distance leg cannot change elevation")
    if result["gross_weight_lb"] <= 0 or result["temperature_c"] <= -273.15:
        raise EnergyError("bad_request", "Positive vehicle weight and temperature above absolute zero required")
    style = leg.get("driving_style", "normal")
    if not isinstance(style, str) or style not in STYLES:
        raise EnergyError("bad_request", "Unknown driving_style")
    hvac = leg.get("has_climate_control", True)
    if not isinstance(hvac, bool):
        raise EnergyError("bad_request", "has_climate_control must be boolean")
    result.update(driving_style=style, has_climate_control=hvac)
    limit = leg.get("speed_limit_mph")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, float))
                              or not math.isfinite(limit) or limit <= 0):
        raise EnergyError("bad_request", "speed_limit_mph must be positive and finite when supplied")
    result["speed_limit_mph"] = float(limit) if limit is not None else None
    return result


def simulate_leg(leg):
    """Use the same dynamics as LA Replay with explicitly aggregate road inputs.

    The provider ETA is a traffic-speed reference, not a required arrival time.
    Missing road limits/stops are not fabricated to force the trace to that ETA.
    """
    distance = leg["distance_m"]
    limit = leg.get("speed_limit_mph")
    result = simulate(
        [Road(distance, distance / leg["duration_seconds"] / MPH_TO_MPS, limit,
              limit_source="supplied" if limit is not None else "unknown")],
        leg["driving_style"], gross_weight_lb=leg["gross_weight_lb"],
        temperature_f=leg["temperature_c"] * 9 / 5 + 32, seed=42,
        # A collinear midpoint also permits acceleration/braking on legs <4 m.
        elevation_positions_m=[0., distance / 2, distance],
        elevation_values_m=[leg["elevation_from_m"],
                           (leg["elevation_from_m"] + leg["elevation_to_m"]) / 2,
                           leg["elevation_to_m"]])
    if not result["diagnostics"]["constraint_pass"]:
        raise ValueError("Shared driving simulation failed its dynamics checks")
    return result


def aggregate_trace(leg):
    """Compatibility trace interface; duration is now a simulation result."""
    result = simulate_leg(leg)
    return result["times_s"], result["speeds_mph"], result["elevations_ft"]


def predict_leg(leg, artifact):
    duration = leg["duration_seconds"]
    diagnostics = None
    warnings = ["synthetic_aggregate_trace", "endpoint_elevation_only", "aggregate_traffic_speed"]
    raw = propulsion = 0.
    if leg["distance_m"] > 0:
        simulation = simulate_leg(leg)
        physics, diagnostics = simulation["physics"], simulation["diagnostics"]
        duration = physics.features.duration_seconds
        propulsion, raw = predict_trace(simulation, leg["driving_style"],
            leg["temperature_c"] * 9 / 5 + 32, leg["gross_weight_lb"],
            leg["elevation_from_m"] / .3048, artifact)
        warnings += list(physics.warnings)
        if leg.get("speed_limit_mph") is None:
            warnings.append("unknown_speed_limit")
        if not math.isclose(duration, leg["duration_seconds"], abs_tol=.1):
            warnings.append("simulated_duration_differs_from_reference")
    if raw < 0:
        warnings.append("negative_nn_output_clamped")
    hours = duration / 3600
    components = {"propulsion": propulsion, "base_aux": 5 * hours,
                  "epto": 5 * hours, "hvac": (4 if leg["has_climate_control"] else 0) * hours}
    total = sum(components.values())
    if not math.isfinite(total):
        raise ValueError("Non-finite energy prediction")
    return {"energy_kwh": total, "components_kwh": components, "raw_propulsion_kwh": raw,
            "distance_m": leg["distance_m"], "duration_seconds": duration,
            "reference_duration_seconds": leg["duration_seconds"],
            "simulation": diagnostics,
            "warnings": sorted(set(warnings))}


class SolverEnergy:
    """Reload changed weights and cache only predictions with matching fingerprints."""
    def __init__(self, model_path=None):
        self.model_path = Path(model_path or DEFAULT_MODEL_PATH)
        self.artifact = None
        self.fingerprint = None
        self.cache = OrderedDict()
        self.lock = RLock()

    def _model(self):
        try:
            raw = self.model_path.read_bytes()
            fingerprint = hashlib.sha256(raw).hexdigest()
            if fingerprint != self.fingerprint:
                artifact = json.loads(raw)
                validate_runtime_artifact(artifact)
                self.artifact, self.fingerprint = artifact, fingerprint
                self.cache.clear()
            check_simulator(self.artifact, configuration_hash())
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, IndexError) as exc:
            raise EnergyError("model_unavailable", "City NN weights unavailable or invalid", 503) from exc
        return {"name": "city_nn", "model_version": self.artifact["model_version"],
                "sha256": self.fingerprint, "adapter_version": ADAPTER_VERSION,
                "simulator": VERSION, "simulator_sha256": configuration_hash(),
                "duration_semantics": "simulated; input duration is traffic reference"}

    def predict(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("legs"), list) or len(payload["legs"]) > MAX_BATCH:
            raise EnergyError("bad_request", f"Expected a legs array with at most {MAX_BATCH} items")
        legs, ids = [], []
        for item in payload["legs"]:
            leg = normalize_leg(item)
            leg_id = item.get("id")
            if not isinstance(leg_id, str) or not leg_id or len(leg_id) > 100 or leg_id in ids:
                raise EnergyError("bad_request", "Leg IDs must be unique, nonempty strings of at most 100 characters")
            legs.append(leg)
            ids.append(leg_id)
        with self.lock:
            model = self._model()
            if payload.get("expected_model") is not None and payload["expected_model"] != model:
                raise EnergyError("model_changed", "Energy model changed during planning; retry the solve", 503)
            predictions = []
            for leg_id, leg in zip(ids, legs):
                key = (json.dumps(model, sort_keys=True), json.dumps(leg, sort_keys=True))
                if key not in self.cache:
                    try:
                        result = predict_leg(leg, self.artifact)
                    except (ValueError, RuntimeError, OverflowError, KeyError, TypeError) as exc:
                        raise EnergyError("prediction_failed", f"Unable to predict leg {leg_id}", 422) from exc
                    self.cache[key] = result
                    if len(self.cache) > 8192:
                        self.cache.popitem(last=False)
                self.cache.move_to_end(key)
                predictions.append({"id": leg_id, **deepcopy(self.cache[key])})
        return {"status": "ok", "model": model, "legs": predictions, "assumptions": ASSUMPTIONS}
