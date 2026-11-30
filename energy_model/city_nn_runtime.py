"""Shared City NN runtime selection; historical training artifacts stay immutable."""
from pathlib import Path

import numpy as np

from .driving_v2 import VERSION, configuration_hash, predict_candidate
from .energy_nn import INPUT_NAMES, predict_propulsion_from_features, predict_raw_from_inputs
from .energy_nn_variants import validate_artifact

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODEL_PATH = ROOT / "energy_nn_results_city_adapted.json"
MODEL_SHA256 = "fddb0e4142c848a695bc4bcf568697654818de3df3027c5a22e7cdeefcca125d"
BASELINE_MODEL_PATH = ROOT / "energy_nn_results_city.json"
BASELINE_SHA256 = "55dc579913123773589f8858293ff7b17313af641292941a9843799430e394d5"
APPROVED_SHA256 = frozenset((MODEL_SHA256, BASELINE_SHA256))
SIMULATOR_SHA256 = "fd649b82a5bcad2a2024960075cf375029c0cc6632bd9809163e9b636ec3464d"


def check_simulator(artifact, config_sha256):
    if artifact.get("model_version") == "energy_nn_v3" or artifact.get("simulator_version"):
        if (artifact.get("simulator_version") != VERSION
                or artifact.get("simulator_config_sha256") != config_sha256):
            raise ValueError("City NN and runtime simulator configuration do not match")


def validate_runtime_artifact(artifact):
    if (not isinstance(artifact, dict) or tuple(artifact.get("input_names", ())) != INPUT_NAMES
            or not artifact.get("members")):
        raise ValueError("Unsupported City NN model schema")
    version = artifact.get("model_version")
    if version == "energy_nn_v3" and artifact.get("variant") == "control":
        validate_artifact(artifact)
    elif version != "energy_nn_v1":
        raise ValueError("Unsupported City NN model version")
    check_simulator(artifact, configuration_hash())
    predict_raw_from_inputs(np.zeros((1, len(INPUT_NAMES))), artifact)


def predict_trace(trace, profile, temperature_f, gross_weight_lb, altitude_ft, artifact):
    if not trace["diagnostics"]["constraint_pass"]:
        raise ValueError("Cannot predict from an invalid driving trace")
    if artifact.get("model_version") == "energy_nn_v3" or artifact.get("simulator_version"):
        return predict_candidate(trace, profile, temperature_f, gross_weight_lb, altitude_ft, artifact)
    return predict_propulsion_from_features(trace["physics"].features, temperature_f,
                                            gross_weight_lb, altitude_ft, profile, artifact)
