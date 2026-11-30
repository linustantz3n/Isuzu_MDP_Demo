"""Integration checks against the evaluated source runtime and load policies."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

import energy
from energy_model import inference
from energy_model.city_nn_runtime import DEFAULT_MODEL_PATH, MODEL_SHA256
from energy_model.driving_v2 import configuration_hash
import route_optimizer_backend as backend

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / 'tests/fixtures/current_city_nn.json').read_text())


@pytest.mark.parametrize('case', GOLDEN['cases'], ids=lambda c: c['input']['id'])
def test_matches_independent_source_runtime(case):
    leg = case['input']
    result = energy.predict_leg_details(leg['distance_m'], leg['duration_seconds'],
        leg['elevation_from_m'], leg['elevation_to_m'], leg['gross_weight_lb'],
        leg['temperature_c'], leg['driving_style'], leg['has_climate_control'])
    assert result['energy_kwh'] == pytest.approx(case['energy_kwh'], rel=1e-10)
    assert result['duration_seconds'] == pytest.approx(case['duration_seconds'], rel=1e-10)
    assert result['components_kwh'] == pytest.approx(case['components_kwh'], rel=1e-10)
    assert result['reference_duration_seconds'] == leg['duration_seconds']
    if result['simulation']:
        assert result['simulation']['constraint_pass']


def test_default_model_and_simulator_are_identical_to_evaluated_source():
    from energy_model.energy_nn import load_energy_nn
    metadata = energy.energy_metadata()
    assert hashlib.sha256(DEFAULT_MODEL_PATH.read_bytes()).hexdigest() == MODEL_SHA256
    assert metadata['sha256'] == GOLDEN['model_sha256'] == MODEL_SHA256
    assert metadata['model_version'] == 'energy_nn_v3'
    assert metadata['simulator_sha256'] == configuration_hash()
    assert load_energy_nn() == inference.model()[0]


def test_mass_affects_motion_and_auxiliary_energy():
    args = (10000, 350, 0, 0)
    light = energy.predict_leg_details(*args, 7000, 20, 'aggressive')
    heavy = energy.predict_leg_details(*args, 19500, 20, 'aggressive')
    assert heavy['duration_seconds'] > light['duration_seconds']
    assert heavy['simulation']['peak_positive_wheel_kw'] <= 151.5
    for row in (light, heavy):
        assert row['components_kwh']['base_aux'] == pytest.approx(5 * row['duration_seconds'] / 3600)


def test_planning_does_not_apply_old_cruise_multiplier_or_reuse_simulated_eta():
    raw = {'distance': [[0, 10000], [10000, 0]], 'time': [[0, 350], [350, 0]]}
    saved = deepcopy(raw)
    plan = energy.planning_matrices(raw, [0, 0], 13000, 20, 'aggressive')
    repeated = energy.planning_matrices(plan, [0, 0], 13000, 20, 'aggressive')
    assert plan == repeated
    assert raw == saved
    direct = energy.predict_leg_details(10000, 350, 0, 0, 13000, 20, 'aggressive')
    assert plan['time'][0][1] == direct['duration_seconds']
    assert plan['reference_time'] == raw['time']
    assert energy.styled_matrices(raw, 'aggressive') == raw


def test_incompatible_model_is_rejected(monkeypatch, tmp_path):
    artifact = json.loads(DEFAULT_MODEL_PATH.read_text())
    artifact['simulator_config_sha256'] = 'incompatible'
    path = tmp_path / 'model.json'
    path.write_text(json.dumps(artifact))
    monkeypatch.setenv('ENERGY_NN_PATH', str(path))
    with pytest.raises(inference.ModelUnavailable):
        energy.energy_metadata()


def test_request_keeps_one_model_when_file_changes(monkeypatch, tmp_path):
    path = tmp_path / 'model.json'
    path.write_bytes(DEFAULT_MODEL_PATH.read_bytes())
    monkeypatch.setenv('ENERGY_NN_PATH', str(path))

    @energy.energy_session
    def operation():
        before = energy.energy_metadata()
        artifact = json.loads(path.read_text())
        artifact['members'][0]['y_mean'] += 1
        path.write_text(json.dumps(artifact))
        assert energy.energy_metadata() == before
        return before

    before = operation()
    assert energy.energy_metadata()['sha256'] != before['sha256']


def test_load_states_cover_every_equal_delivery_route_and_rescue_return():
    states = energy.delivery_weight_states(13000, 7000, 6)
    for stops in range(1, 7):
        weight = 13000.
        for _ in range(stops + 1):
            assert min(abs(weight - state) for state in states) < 1e-8
            weight -= 6000 / stops
    rescue_states = [7000 + own * 800 + rescued * 1200
                     for own in range(4) for rescued in range(3)]
    bound = energy.energy_upper_bound_matrix_wh([[0, 1000], [1000, 0]],
        [[0, 60], [60, 0]], None, max(rescue_states), 7000, 20,
        empty_return=False, weight_states=rescue_states)
    for weight in rescue_states:
        assert energy.predict_leg(1000, 60, 0, 0, weight, 20)[0] * 1000 <= bound[1][0]


def test_selected_route_time_energy_and_reference_inputs_agree():
    data = {'locations': [{'address': str(i), 'lat': i, 'lng': 0} for i in range(3)],
        'vehicles': [{'id': 1, 'battery_packs': 4, 'weight_lbs': 13000,
                      'driving_style_override': 'aggressive'}],
        'return_to_start': True, 'algorithms': ['held_karp'],
        'precomputed': {'distance': [[0, 2000, 3000], [2000, 0, 1000], [3000, 1000, 0]],
                        'time': [[0, 90, 120], [90, 0, 60], [120, 60, 0]], 'elevations': [0, 10, 20]}}
    result = backend.optimize_payload(data)
    route = result['results']['optimal']
    assert result['matrices']['time'] == data['precomputed']['time']
    assert route['travel_time_s'] == pytest.approx(sum(x['time_s'] for x in route['legs']))
    for leg in route['legs']:
        prediction = energy.predict_leg_details(leg['distance_m'], leg['reference_time_s'],
            leg['elevation_from_m'], leg['elevation_to_m'], leg['vehicle_weight_lbs'], 20, 'aggressive')
        assert leg['time_s'] == pytest.approx(prediction['duration_seconds'])
        assert leg['energy_kwh'] == pytest.approx(prediction['energy_kwh'])
    assert route['legs'][-1]['vehicle_weight_lbs'] == 7000


def test_benchmark_hard_stop_cap_excludes_unreachable_loads(monkeypatch):
    from benchmark.energy import battery_limit, resolve_params
    # A 9,000 lb load is reachable after two of three equal deliveries, but
    # never on a route capped at two stops (13,000 -> 10,000 -> 7,000 lb).
    monkeypatch.setattr(energy, 'predict_leg', lambda d, t, a, b, w, *args:
        (20 if abs(w - 9000) < 1e-8 else 1, {}))
    dist = [[0 if i == j else 1000 for j in range(4)] for i in range(4)]
    times = [[d / 10 for d in row] for row in dist]
    params = resolve_params({'battery_kwh': 80})
    capped, _ = battery_limit(dist, times, None, params, max_stops=2)
    uncapped, _ = battery_limit(dist, times, None, params)
    assert capped[1][2] == 1001
    assert uncapped[1][2] == 20001


def test_drain_check_preserves_a_feasible_order_at_its_actual_loads(monkeypatch):
    import importlib
    simulation = importlib.import_module('benchmark.simulate')
    from benchmark.energy import resolve_params
    matrix = [[0 if i == j else 1000 for j in range(3)] for i in range(3)]
    scenario = {'locations': [{'address': str(i)} for i in range(3)],
                'distance_m': matrix, 'time_s': matrix}
    ctx = simulation._Context(scenario, resolve_params({'battery_kwh': 10}), matrix)
    weights = []
    def leg_prediction(d, t, h, a, b, weight, params):
        weights.append(weight)
        return 1.
    monkeypatch.setattr(simulation, 'leg_energy_kwh', leg_prediction)
    monkeypatch.setattr(simulation, 'energy_upper_bound_matrix_wh',
        lambda *args, **kwargs: [[v * 10 for v in row] for row in matrix])
    result = simulation._check(ctx, 1, 4., [2], [], [1], 2, 3000., 1., 1., 1., 1)
    assert weights == [10000., 7000.]
    assert result['action'] == 'continue'
    assert result['remaining_after'] == [2] and result['dropped'] == []
    assert result['predicted_need_kwh'] == 2.
