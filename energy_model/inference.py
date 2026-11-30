"""Selected City NN on the shared, load-dependent driving_v2 dynamics."""
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import os

import numpy as np

from .city_nn_runtime import DEFAULT_MODEL_PATH, predict_trace, validate_runtime_artifact
from .driving_v2 import VERSION, configuration_hash
from .energy_nn import input_vector, predict_raw_from_inputs
from .solver_energy import normalize_leg, simulate_leg

ADAPTER_VERSION = 'aggregate_leg_dynamics_v3_delivery_states'


class ModelUnavailable(RuntimeError):
    pass


@lru_cache(maxsize=4)
def _load(path, modified, size, simulator_sha256):
    try:
        raw = Path(path).read_bytes()
        artifact = json.loads(raw)
        validate_runtime_artifact(artifact)
        # Preserve strict finite-parameter validation from the previous adapter.
        for member in artifact['members']:
            arrays = [member['x_mean'], member['x_scale'], member['y_mean'], member['y_scale'],
                      *member['weights'], *member['biases']]
            if not all(np.isfinite(np.asarray(a, dtype=float)).all() for a in arrays):
                raise ValueError('Non-finite NN parameters')
            if np.any(np.asarray(member['x_scale']) < 0):
                raise ValueError('Negative feature scale')
        return artifact, {'name': 'city_nn', 'model_version': artifact['model_version'],
            'sha256': hashlib.sha256(raw).hexdigest(), 'adapter_version': ADAPTER_VERSION,
            'simulator': VERSION, 'simulator_sha256': simulator_sha256,
            'duration_semantics': 'simulated; provider duration is traffic reference',
            'battery_bound': 'maximum over enumerated feasible delivery loads'}
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError) as exc:
        raise ModelUnavailable('City NN weights are missing, invalid or incompatible with the simulator') from exc


def model():
    path = Path(os.environ.get('ENERGY_NN_PATH') or DEFAULT_MODEL_PATH)
    try:
        stat = path.stat()
    except OSError as exc:
        raise ModelUnavailable('City NN weights are missing or invalid') from exc
    return _load(str(path.resolve()), stat.st_mtime_ns, stat.st_size, configuration_hash())


@lru_cache(maxsize=8192)
def _simulation(distance_m, duration_s, start_m, end_m, weight_lbs, temperature_c, style, simulator_sha256):
    leg = normalize_leg(dict(distance_m=distance_m, duration_seconds=duration_s,
        elevation_from_m=start_m, elevation_to_m=end_m, gross_weight_lb=weight_lbs,
        temperature_c=temperature_c, driving_style=style, has_climate_control=False))
    result = simulate_leg(leg)
    # Keep features/diagnostics, not thousands of sampled points per cached arc.
    return {'physics': result['physics'], 'diagnostics': result['diagnostics']}


def inputs(distance_m, duration_s, start_m, end_m, weight_lbs, temperature_c, style):
    trace = _simulation(distance_m, duration_s, start_m, end_m, weight_lbs,
                        temperature_c, style, configuration_hash())
    features = SimpleNamespace(**asdict(trace['physics'].features),
        simulator_version=VERSION, simulator_config_sha256=trace['diagnostics']['config_sha256'])
    return input_vector(features, temperature_c * 9 / 5 + 32, weight_lbs, start_m / .3048, style)


def forward(inputs, artifact):
    return predict_raw_from_inputs(inputs, artifact)


def predict_details(distance_m, duration_s, start_m, end_m, weight_lbs, temperature_c,
                    style, hvac, loaded_model=None):
    artifact, metadata = loaded_model or model()
    # Every caller, including the CLI, uses the same validation contract.
    leg = normalize_leg(dict(distance_m=distance_m, duration_seconds=duration_s,
        elevation_from_m=start_m, elevation_to_m=end_m, gross_weight_lb=weight_lbs,
        temperature_c=temperature_c, driving_style=style, has_climate_control=hvac))
    propulsion = raw = 0.
    duration = leg['duration_seconds']
    diagnostics = None
    if distance_m > 0:
        trace = _simulation(distance_m, duration_s, start_m, end_m, weight_lbs,
                            temperature_c, style, metadata['simulator_sha256'])
        propulsion, raw = predict_trace(trace, style, temperature_c * 9 / 5 + 32,
                                        weight_lbs, start_m / .3048, artifact)
        duration = trace['physics'].features.duration_seconds
        diagnostics = trace['diagnostics']
    hours = duration / 3600.
    parts = {'propulsion': propulsion, 'base_aux': 5 * hours,
             'epto': 5 * hours, 'hvac': (4 if hvac else 0) * hours}
    return {'energy_kwh': sum(parts.values()), 'components_kwh': parts,
            'duration_seconds': duration, 'reference_duration_seconds': duration_s,
            'raw_propulsion_kwh': raw, 'simulation': diagnostics}


def predict(distance_m, duration_s, start_m, end_m, weight_lbs, temperature_c,
            style, hvac, loaded_model=None):
    result = predict_details(distance_m, duration_s, start_m, end_m, weight_lbs,
                             temperature_c, style, hvac, loaded_model)
    return result['energy_kwh'], result['components_kwh']
