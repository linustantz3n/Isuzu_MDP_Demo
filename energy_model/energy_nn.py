"""Neural-network propulsion predictor (pure NumPy inference).

The network takes the ten Model E-Profile route features plus two driver
flags (Eco and Normal; Aggressive is both flags at zero) and predicts
propulsion energy in kWh.  It replaces the
coefficient tables, not the exact auxiliary-load add-on: Base, ePTO, and HVAC
energy stay ``kW * hours`` and are added after propulsion.

The artifact stores one or more independently trained members.  Their
predictions are averaged, which removes most of the run-to-run variation seen
when a single network is trained from one random start.  Each member holds a
feature scaler, a target scaler, and a stack of dense layers (ReLU between
layers, linear output).  An empty hidden stack is a plain linear model.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping

import numpy as np

from .model_e_driver import FEATURE_NAMES, feature_vector
from .model_f import TraceFeatures


MODEL_VERSION = "energy_nn_v1"
EXPERIMENT_MODEL_VERSION = "energy_nn_v2"
PROFILE_NAMES = ("eco", "normal", "aggressive")
# Two flags are enough for three profiles: the third is implied when both are zero.
FLAG_PROFILES = PROFILE_NAMES[:2]
INPUT_NAMES = tuple(FEATURE_NAMES) + tuple(f"profile_{name}" for name in FLAG_PROFILES)
BEHAVIOR_INPUT_NAMES = ("stops_per_mile", "idle_fraction", "speed_std_mph")


def load_energy_nn(path: str | Path | None = None) -> dict:
    if path is None:
        # Import lazily: the shared runtime also imports this inference module.
        from .city_nn_runtime import DEFAULT_MODEL_PATH
        path = DEFAULT_MODEL_PATH
    artifact_path = Path(path)
    with open(artifact_path, "r", encoding="utf-8") as handle:
        artifact = json.load(handle)
    if artifact.get("model_version") == "energy_nn_v3":
        from .energy_nn_variants import validate_artifact
        validate_artifact(artifact)
        return artifact
    if artifact.get("model_version") not in (MODEL_VERSION, EXPERIMENT_MODEL_VERSION):
        raise ValueError(f"unsupported energy NN artifact version in {artifact_path}")
    expected = INPUT_NAMES
    if artifact["model_version"] == EXPERIMENT_MODEL_VERSION:
        if artifact.get("extra_behavior_features"):
            expected += BEHAVIOR_INPUT_NAMES
        if artifact.get("feature_transform") not in ("identity", "per_mile"):
            raise ValueError("unsupported energy NN feature transform")
        if artifact.get("target_unit") not in ("kwh", "kwh_per_mile"):
            raise ValueError("unsupported energy NN target unit")
    if tuple(artifact.get("input_names", ())) != expected:
        raise ValueError(f"energy NN input schema mismatch in {artifact_path}")
    if not artifact.get("members"):
        raise ValueError(f"energy NN artifact has no trained members in {artifact_path}")
    return artifact


def input_vector(
    trace: TraceFeatures,
    temperature_f: float,
    gross_weight_lb: float,
    baseline_altitude_ft: float,
    driver_profile: str,
    *,
    artifact: Mapping | None = None,
    behavior=None,
) -> np.ndarray:
    if artifact is not None and artifact.get("simulator_version"):
        if (getattr(trace, "simulator_version", None) != artifact["simulator_version"] or
            getattr(trace, "simulator_config_sha256", None) != artifact.get("simulator_config_sha256")):
            raise ValueError("candidate requires matching simulator version and configuration metadata")
    if artifact is not None and artifact.get("model_version") == "energy_nn_v3":
        from .energy_nn_variants import variant_input_vector
        return variant_input_vector(trace, temperature_f, gross_weight_lb, baseline_altitude_ft,
                                    driver_profile, artifact, behavior=behavior)
    profile = driver_profile.lower()
    if profile not in PROFILE_NAMES:
        raise ValueError(f"driver_profile must be one of {PROFILE_NAMES}")
    flags = np.asarray([float(profile == name) for name in FLAG_PROFILES])
    vector = np.concatenate(
        [feature_vector(trace, temperature_f, gross_weight_lb, baseline_altitude_ft), flags]
    )
    if artifact is not None and artifact.get("extra_behavior_features", False):
        vector = np.concatenate([vector, [float(getattr(trace, name)) for name in BEHAVIOR_INPUT_NAMES]])
    return vector


def transform_inputs(inputs: np.ndarray, artifact: Mapping) -> np.ndarray:
    """Raw physical inputs -> network inputs; shared by training and inference."""
    matrix = np.atleast_2d(np.asarray(inputs, dtype=float)).copy()
    width = len(INPUT_NAMES) + (len(BEHAVIOR_INPUT_NAMES) if artifact.get("extra_behavior_features") else 0)
    if matrix.ndim != 2 or matrix.shape[1] != width:
        raise ValueError(f"expected {width} inputs")
    if not np.all(np.isfinite(matrix)):
        raise ValueError("energy NN inputs must be finite")
    if artifact.get("feature_transform", "identity") == "per_mile":
        if np.any(matrix[:, 0] <= 0):
            raise ValueError("per-mile inputs require positive distance")
        matrix[:, 1:len(FEATURE_NAMES)] /= matrix[:, :1]
    return matrix


def _member_forward(inputs: np.ndarray, member: Mapping) -> np.ndarray:
    mean = np.asarray(member["x_mean"], dtype=float)
    scale = np.asarray(member["x_scale"], dtype=float)
    activations = (inputs - mean) / np.where(scale == 0.0, 1.0, scale)
    weights, biases = member["weights"], member["biases"]
    last = len(weights) - 1
    for index, (weight, bias) in enumerate(zip(weights, biases)):
        activations = activations @ np.asarray(weight, dtype=float) + np.asarray(bias, dtype=float)
        if index < last:
            activations = np.maximum(activations, 0.0)
    return activations.reshape(len(inputs)) * float(member["y_scale"]) + float(member["y_mean"])


def predict_raw_from_inputs(inputs: np.ndarray, artifact: Mapping) -> np.ndarray:
    """Predict raw propulsion kWh from untransformed inputs, for v1 or v2."""
    if artifact.get("model_version") == "energy_nn_v3":
        from .energy_nn_variants import predict_variant
        return predict_variant(inputs, artifact)
    matrix = np.atleast_2d(np.asarray(inputs, dtype=float))
    transformed = transform_inputs(matrix, artifact)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        outputs = np.mean([_member_forward(transformed, member) for member in artifact["members"]], axis=0)
        if artifact.get("target_unit", "kwh") == "kwh_per_mile":
            if np.any(matrix[:, 0] <= 0):
                raise ValueError("per-mile output requires positive distance")
            outputs *= matrix[:, 0]
    if not np.all(np.isfinite(outputs)):
        raise RuntimeError("energy NN produced a non-finite prediction")
    return outputs


def predict_propulsion_from_features(
    trace: TraceFeatures,
    temperature_f: float,
    gross_weight_lb: float,
    baseline_altitude_ft: float,
    driver_profile: str,
    artifact: Mapping,
    *,
    behavior=None,
) -> tuple[float, float]:
    """Return ``(propulsion_kwh, raw_kwh)``; propulsion is floored at zero."""
    vector = input_vector(trace, temperature_f, gross_weight_lb, baseline_altitude_ft, driver_profile,
                          artifact=artifact, behavior=behavior)
    raw = float(predict_raw_from_inputs(vector, artifact)[0])
    return max(0.0, raw), raw
