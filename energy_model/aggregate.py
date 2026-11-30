"""Aggregate legs using the same driving_v2 dynamics as the selected City NN."""
from .solver_energy import normalize_leg, simulate_leg


def aggregate_trace(leg):
    result = simulate_leg(normalize_leg(leg))
    return result['times_s'], result['speeds_mph'], result['elevations_ft']
