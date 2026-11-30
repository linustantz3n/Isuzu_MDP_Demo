"""Shared City NN energy accounting for planning, charging and simulation."""
import math
from contextvars import ContextVar
from functools import wraps
from energy_model import inference

DRIVING_STYLES = ('eco', 'normal', 'aggressive')
_session = ContextVar('energy_model', default=None)


def energy_metadata():
    return dict((_session.get() or inference.model())[1])


def energy_session(fn):
    """Pin the weights for a whole planning operation, including nested calls."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if _session.get() is not None:
            return fn(*args, **kwargs)
        token = _session.set(inference.model())
        try:
            return fn(*args, **kwargs)
        finally:
            _session.reset(token)
    return wrapped


def validate_energy_params(params):
    if (params or {}).get('model', 'city_nn') != 'city_nn':
        raise ValueError('Only City NN is supported; remove the legacy energy model selection')


def validate_style(style):
    if style not in DRIVING_STYLES:
        raise ValueError('Driving style must be eco, normal or aggressive')
    return style


def styled_matrices(matrices, style):
    """Provider times stay unchanged; driving style is applied by driving_v2."""
    validate_style(style)
    return matrices


def predict_leg_details(distance_m, duration_s, start_m, end_m, weight_lbs, temperature_c,
                        style='normal', hvac=True):
    validate_style(style)
    return inference.predict_details(distance_m, duration_s, start_m, end_m, weight_lbs,
                                     temperature_c, style, hvac, loaded_model=_session.get())


def predict_leg(distance_m, duration_s, start_m, end_m, weight_lbs, temperature_c,
                style='normal', hvac=True):
    result = predict_leg_details(distance_m, duration_s, start_m, end_m, weight_lbs,
                                 temperature_c, style, hvac)
    return result['energy_kwh'], result['components_kwh']


def planning_matrices(raw, elevation_m, weight_lbs, temperature_c, style='normal', hvac=True):
    """Representative-load travel times for optimization; retain provider inputs."""
    dist, reference = raw['distance'], raw.get('reference_time', raw['time'])
    elevation = elevation_m or [0.] * len(dist)
    times = [[0.] * len(dist) for _ in dist]
    for i, row in enumerate(dist):
        for j, distance in enumerate(row):
            if i == j:
                continue
            duration = reference[i][j]
            if not finite(distance) or not finite(duration):
                times[i][j] = duration
                continue
            times[i][j] = predict_leg_details(distance, duration, elevation[i], elevation[j],
                weight_lbs, temperature_c, style, hvac)['duration_seconds']
    return {**raw, 'time': times, 'reference_time': reference}


def calculate_energy_consumption(distance_km, avg_speed_kmh, temperature_c, vehicle_weight_tonnes,
                                 altitude_diff_m, altitude_m, has_climate_control=True, driving_style='normal'):
    duration = distance_km / avg_speed_kmh * 3600 if avg_speed_kmh > 0 else 0.
    prediction = predict_leg_details(distance_km * 1000, duration, altitude_m, altitude_m + altitude_diff_m,
                                    vehicle_weight_tonnes * LBS_PER_TONNE, temperature_c, driving_style,
                                    has_climate_control)
    total, parts = prediction['energy_kwh'], prediction['components_kwh']
    miles = distance_km / 1.609344
    return {'energy_kwh': total, 'energy_per_km': total / distance_km if distance_km else 0.,
            'energy_per_mile': total / miles if miles else 0.,
            'kwh_per_mile': total / miles if miles else 0.,
            'miles_per_kwh': miles / total if total else 0., 'breakdown': parts,
            'duration_seconds': prediction['duration_seconds'],
            'reference_duration_seconds': duration}


def estimate_average_speed(distance_m, time_s):
    return distance_m / time_s * 3.6 if time_s else 0.


LBS_PER_TONNE = 2204.62
DEFAULT_BATTERY_RESERVE_PCT = 20.0


def battery_limit_wh(battery_kwh: float, reserve_pct: float) -> int:
    """Energy (Wh) a truck may use before it reaches its reserve."""
    usable = max(0.0, 1 - reserve_pct / 100) * battery_kwh
    return int(math.floor(usable * 1000))


def finite(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def energy_matrix_kwh(
    dist: list,
    time: list,
    elevation_m: list,
    weight_lbs: float,
    temperature_c: float,
    has_climate_control: bool = True,
    driving_style: str = 'normal',
) -> list:
    """City NN energy (kWh) for every ordered pair of locations at one truck
    weight. An unroutable pair (no finite distance or time) is inf."""
    n = len(dist)
    elev = elevation_m or [0.0] * n
    out = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            d, t = dist[i][j], time[i][j]
            if not (finite(d) and finite(t)):
                out[i][j] = float('inf')
                continue
            out[i][j] = calculate_energy_consumption(
                distance_km=d / 1000,
                avg_speed_kmh=estimate_average_speed(d, t),
                temperature_c=temperature_c,
                vehicle_weight_tonnes=weight_lbs / LBS_PER_TONNE,
                altitude_diff_m=elev[j] - elev[i],
                altitude_m=elev[i],
                has_climate_control=has_climate_control,
                driving_style=driving_style,
            )["energy_kwh"]
    return out


UNROUTABLE_WH = 10 ** 9   # energy of an arc that cannot be driven: more than any battery


def delivery_weight_states(loaded_weight_lbs, base_weight_lbs, max_stops):
    """Every load of an equal-cargo delivery route with 1..max_stops stops.

    These are exact discrete planner states, not samples of a continuous interval.
    Other cargo policies (rescue pickups or already-loaded routes) supply their own states.
    """
    cargo = max(0., loaded_weight_lbs - base_weight_lbs)
    return tuple(sorted({base_weight_lbs, loaded_weight_lbs} | {
        base_weight_lbs + cargo * left / count
        for count in range(1, max_stops + 1) for left in range(1, count)}))


def energy_upper_bound_matrix_wh(dist, time, elevation_m, loaded_weight_lbs, base_weight_lbs,
                                  temperature_c, has_climate_control=True, driving_style='normal',
                                  empty_return=True, weight_states=None):
    """Maximum NN prediction across all feasible discrete delivery loads.

    Dynamics depend on load: the former affine-input/activation-root argument
    no longer applies. Enumerate every load the planner can actually use, rather
    than claim that endpoint evaluations bound an arbitrary continuous interval.
    Custom pickup/dropped-cargo policies must supply their full state set.
    """
    elev = elevation_m or [0.] * len(dist)
    weights = tuple(sorted(set(weight_states if weight_states is not None else
        delivery_weight_states(loaded_weight_lbs, base_weight_lbs, len(dist)-1))))
    if not weights or any(not finite(w) or isinstance(w, bool) or w <= 0 for w in weights):
        raise ValueError('Finite positive delivery weight states required')
    out = [[0] * len(dist) for _ in dist]
    for i in range(len(dist)):
        for j in range(len(dist)):
            if i == j:
                continue
            d, t = dist[i][j], time[i][j]
            if not finite(d) or not finite(t):
                out[i][j] = UNROUTABLE_WH
                continue
            states = (base_weight_lbs,) if empty_return and j == 0 else weights
            maximum = max(predict_leg(d, t, elev[i], elev[j], w, temperature_c,
                                      driving_style, has_climate_control)[0] for w in states)
            out[i][j] = math.ceil(maximum * 1000 + 1e-6) if maximum else 0
    return out
