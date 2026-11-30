"""Experimental categorical, continuous-behavior and shared-head MLP inference.

All variants predict propulsion kWh; the physics simulator and auxiliary loads
are unchanged. Continuous inputs describe the sampled simulator behavior, not
observed driver telemetry. No silent imputation of these inputs is performed.
"""
from collections.abc import Mapping

import numpy as np

from .model_e_driver import FEATURE_NAMES, feature_vector

VERSION = "energy_nn_v3"
PROFILES = ("eco", "normal", "aggressive")
PARAMETERS = ("speed_ratio", "acceleration_mphps", "deceleration_mphps",
              "coast_lead_seconds", "speed_noise_mph")
VARIANTS = ("control", "onehot3", "continuous", "shared_heads")


def specification(variant):
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant: {variant}")
    profiles = PROFILES[:2] if variant == "control" else PROFILES
    suffix = tuple("behavior_" + p for p in PARAMETERS) if variant == "continuous" else tuple("profile_" + p for p in profiles)
    names = tuple(FEATURE_NAMES) + suffix
    n_inputs = 10 if variant == "shared_heads" else len(names)
    n_outputs = 3 if variant == "shared_heads" else 1
    return {"model_version": VERSION, "variant": variant, "input_names": list(names),
            "profile_order": list(PROFILES), "target_unit": "kwh", "output_unit": "kwh",
            "feature_transform": "identity", "status": "experimental",
            "architecture": {"layers": [n_inputs, 32, n_outputs], "activation": "relu",
                "n_members": 5, "routing": "select profile head" if n_outputs == 3 else "single output",
                "parameters_per_member": n_inputs*32 + 32 + 32*n_outputs + n_outputs}}


def validate_artifact(artifact):
    expected = specification(artifact.get("variant"))
    for key in ("model_version", "input_names", "profile_order", "target_unit", "feature_transform"):
        if artifact.get(key) != expected[key]:
            raise ValueError(f"variant artifact mismatch: {key}")
    if not artifact.get("members"):
        raise ValueError("variant artifact has no members")
    width, hidden, outputs = expected["architecture"]["layers"]
    for member in artifact["members"]:
        if (np.shape(member["x_mean"]) != (width,) or np.shape(member["x_scale"]) != (width,)
            or len(member["weights"]) != 2 or len(member["biases"]) != 2
            or np.shape(member["weights"][0]) != (width, hidden)
            or np.shape(member["weights"][1]) != (hidden, outputs)
            or np.shape(member["biases"][0]) != (hidden,)
            or np.shape(member["biases"][1]) != (outputs,)):
            raise ValueError("variant member dimensions mismatch")


def variant_input_vector(trace, temperature_f, gross_weight_lb, altitude_ft, profile, artifact, *, behavior=None):
    profile = profile.lower()
    if profile not in PROFILES:
        raise ValueError("unknown driver profile")
    base = feature_vector(trace, temperature_f, gross_weight_lb, altitude_ft)
    variant = artifact["variant"]
    if variant == "continuous":
        values = []
        for name in PARAMETERS:
            if behavior is not None:
                value = behavior[name] if isinstance(behavior, Mapping) else getattr(behavior, name)
            else:
                value = getattr(trace, "behavior_" + name, None)
            if value is None:
                raise ValueError(f"continuous model requires explicit behavior parameter {name}")
            values.append(float(value))
        if not np.all(np.isfinite(values)):
            raise ValueError("behavior parameters must be finite")
        return np.concatenate([base, values])
    order = PROFILES[:2] if variant == "control" else PROFILES
    return np.concatenate([base, [float(profile == p) for p in order]])


def network_inputs(raw, artifact):
    matrix = np.atleast_2d(np.asarray(raw, dtype=float))
    if matrix.ndim != 2 or matrix.shape[1] != len(artifact["input_names"]) or not np.all(np.isfinite(matrix)):
        raise ValueError("invalid variant inputs")
    heads = None
    if artifact["variant"] == "shared_heads":
        flags = matrix[:, 10:13]
        if not np.all((flags == 0) | (flags == 1)) or not np.all(flags.sum(axis=1) == 1):
            raise ValueError("exactly one profile head must be selected")
        heads = flags.argmax(axis=1)
        matrix = matrix[:, :10]
    return matrix, heads


def predict_variant(raw, artifact):
    matrix, heads = network_inputs(raw, artifact)
    predictions = []
    with np.errstate(over="ignore", invalid="ignore"):
        for member in artifact["members"]:
            a = (matrix - member["x_mean"]) / np.where(np.asarray(member["x_scale"]) == 0, 1, member["x_scale"])
            for i, (w, b) in enumerate(zip(member["weights"], member["biases"])):
                a = a @ np.asarray(w) + np.asarray(b)
                if i < len(member["weights"]) - 1:
                    a = np.maximum(a, 0)
            y = a[np.arange(len(a)), heads] if heads is not None else a[:, 0]
            predictions.append(y * member["y_scale"] + member["y_mean"])
        output = np.mean(predictions, axis=0)
    if not np.all(np.isfinite(output)):
        raise RuntimeError("variant NN produced a non-finite prediction")
    return output
