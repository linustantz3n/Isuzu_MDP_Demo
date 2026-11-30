"""Experimental fixed-style driving, separate from the shipped Model F generator.

SI dynamics, explicit speed-limit provenance, no regeneration. The 150 kW wheel
limit is an optimistic bound inferred from motor peak output, not a power curve.
All style constants remain assumptions. No time/distance rescaling is performed.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from typing import Callable

import numpy as np

from .model_f import (G, LB_TO_KG, MILE_TO_M, MPH_TO_MPS, VehicleConfig,
                      air_density_kg_m3, simulate_trace_physics)

VERSION = "fixed_style_dynamics_v1"


@dataclass(frozen=True)
class Style:
    speed_ratio: float
    acceleration_mps2: float
    braking_mps2: float
    coast_seconds: float
    noise_mph: float


STYLES = {"eco": Style(.9, .55, .60, 8., .3),
          "normal": Style(1., .90, .95, 5., .6),
          "aggressive": Style(1.1, 1.30, 1.45, 2., 1.2)}


@dataclass(frozen=True)
class Road:
    length_m: float
    traffic_mph: float
    speed_limit_mph: float | None
    free_flow_mph: float | None = None
    limit_source: str = "unknown"


@dataclass(frozen=True)
class Settings:
    power_kw: float = 150.
    spatial_step_m: float = 4.
    output_step_s: float = .5
    noise_reference_step_s: float = 1.


class InfeasibleTrace(ValueError):
    """A prescribed case cannot be completed under the stated assumptions."""


def configuration():
    return {"simulator_version": VERSION, "styles": {k: asdict(v) for k, v in STYLES.items()},
            "settings": asdict(Settings()), "vehicle": asdict(VehicleConfig()),
            "regen": 0, "power_reference": "https://isuzucv.com/en/nseries/nseries_ev_specifications",
            "power_interpretation": "motor peak used as optimistic wheel bound, not sustained rating",
            "traffic_blend": "clip((traffic/limit - .6)/.4, 0, 1)",
            "noise": "AR(1) rho=.94 on 1s nominal-road-time grid; target only; low-speed and congestion fade",
            "coast": "zero wheel-force passive motion before local braking envelope",
            "limitations": ["uncalibrated styles", "no car-following", "no emergency surprises",
                            "no thermal or torque curve", "no regeneration"]}


def configuration_hash():
    return hashlib.sha256(json.dumps(configuration(), sort_keys=True).encode()).hexdigest()


def target_speed(traffic, limit, style):
    traffic = np.asarray(traffic, dtype=float)
    limit = np.asarray(limit, dtype=float)
    known = np.isfinite(limit) & (limit > 0)
    safe_limit = np.where(known, limit, 1.)
    blend = np.where(known, np.clip((traffic / safe_limit - .6) / .4, 0, 1), 0.)
    target = np.where(known, np.minimum(traffic, safe_limit), traffic)
    return np.maximum(.1, target + (style.speed_ratio - 1) * safe_limit * blend), blend


def _backward_cap(target, x, braking):
    # Squared-speed braking envelope, integrated exactly in distance.
    z = target**2 + 2 * braking * x
    return np.sqrt(np.maximum(0, np.minimum.accumulate(z[::-1])[::-1] - 2 * braking * x))


def _nearest_nodes(x, values):
    """Snap merged sub-micron event coordinates to their retained grid node."""
    right = np.clip(np.searchsorted(x, values), 0, len(x)-1)
    left = np.maximum(right-1, 0)
    return np.where(abs(x[left]-values) <= abs(x[right]-values), left, right)


def _solve(x, target, base, grade, rho, mass, style, settings, cfg, stop_x, boundaries):
    dx = np.diff(x)
    cap = _backward_cap(target, x, style.braking_mps2)
    v = np.zeros(len(x))
    theta = np.arctan(grade)
    resistance = mass * G * (np.sin(theta) + cfg.rolling_resistance * np.cos(theta))
    aero = .5 * cfg.drag_coefficient * cfg.frontal_area_m2 * rho
    events = sorted(set(stop_x.tolist() + [float(z) for z in boundaries]))
    event_i = _nearest_nodes(x, np.asarray(events))
    event_v = base[event_i].copy()
    event_v[np.isin(events, stop_x)] = 0.
    event_cursor = 0
    coast_steps = 0
    for i, step in enumerate(dx):
        speed = v[i]
        while event_cursor < len(events) and events[event_cursor] <= x[i] + 1e-7:
            event_cursor += 1
        desired = min(cap[i+1], np.sqrt(speed*speed + 2*style.acceleration_mps2*step))
        # Preview only local lower-speed boundaries and the next scheduled stop.
        coasting = False
        for e in range(event_cursor, min(event_cursor + 8, len(events))):
            lower = event_v[e]
            if lower >= speed - .5:
                continue
            distance = events[e] - x[i]
            braking_distance = max(0, (speed*speed-lower*lower)/(2*style.braking_mps2))
            if distance <= braking_distance + speed*style.coast_seconds:
                passive_decel = (resistance[i]+aero[i]*speed*speed)/mass
                # Do not release traction so early uphill that passive motion
                # would stop short of the intended event and require a restart.
                can_reach = passive_decel <= 0 or speed*speed-lower*lower >= 2*passive_decel*distance
                # At high speed a light truck can naturally slow faster than
                # the style's comfort bound. Keep some traction in that case.
                coasting = speed > 1 and desired > 0 and can_reach and passive_decel <= style.braking_mps2
                break
        if coasting:
            # Exact quadratic for zero wheel force using interval midpoint speed.
            k = step*aero[i]/(2*mass)
            aa, bb = 1+k, 2*k*speed
            cc = (k-1)*speed*speed + 2*step*resistance[i]/mass
            disc = bb*bb-4*aa*cc
            passive = max(0., (-bb+np.sqrt(max(0., disc)))/(2*aa))
            # Downhill passive acceleration is also subject to driver acceleration.
            desired = min(desired, passive)
            coast_steps += 1
        # Endpoint speed gives a conservative power bound over this interval.
        vmax = max(speed, desired, 1e-8)
        acceleration = (desired*desired-speed*speed)/(2*step)
        power = (mass*acceleration+resistance[i]+aero[i]*vmax*vmax)*vmax
        if power > settings.power_kw*1000:
            allowed = (settings.power_kw*1000/vmax-resistance[i]-aero[i]*vmax*vmax)/mass
            desired = min(desired, np.sqrt(max(0., speed*speed+2*allowed*step)))
        if (desired*desired-speed*speed)/(2*step) < -style.braking_mps2-1e-6:
            raise InfeasibleTrace("local braking requirement exceeds configured service deceleration")
        if speed+desired <= 1e-8:
            raise InfeasibleTrace("vehicle cannot advance under power/grade/coasting constraints")
        v[i+1] = desired
    dt = 2*dx/(v[:-1]+v[1:])
    return v, dt, coast_steps


def simulate(roads: list[Road], driver_profile: str, *, gross_weight_lb: float,
             temperature_f: float = 68., stop_positions_m: tuple = (), stop_waits_s: tuple = (),
             elevation_positions_m=None, elevation_values_m=None, seed: int = 42,
             settings: Settings = Settings(), style: Style | None = None,
             vehicle: VehicleConfig = VehicleConfig(),
             traffic_at_entry: Callable[[int, float], float] | None = None):
    """Generate and integrate a trace. Callback speeds are mph at elapsed edge-entry time.

    Time-varying traffic is solved to a self-consistent edge-entry schedule. Failure
    to converge is explicit; no stale-speed labels are silently accepted.
    """
    if driver_profile not in STYLES:
        raise ValueError("unknown driver profile")
    s = style or STYLES[driver_profile]
    if not roads or gross_weight_lb <= 0 or settings.power_kw <= 0 or settings.spatial_step_m <= 0 or settings.output_step_s <= 0:
        raise ValueError("positive route, weight, power and integration resolution required")
    if s.acceleration_mps2 <= 0 or s.braking_mps2 <= 0 or min(s.coast_seconds, s.noise_mph) < 0:
        raise ValueError("invalid style settings")
    lengths = np.asarray([r.length_m for r in roads], dtype=float)
    traffic = np.asarray([r.traffic_mph for r in roads], dtype=float)
    if not np.all(np.isfinite(lengths)) or np.any(lengths <= 0) or not np.all(np.isfinite(traffic)) or np.any(traffic <= 0):
        raise ValueError("finite positive road lengths and traffic speeds required")
    ends = np.cumsum(lengths)
    starts = np.r_[0., ends[:-1]]
    stops = np.asarray(stop_positions_m, dtype=float)
    waits = np.asarray(stop_waits_s, dtype=float)
    if len(stops) != len(waits) or np.any(np.diff(stops) <= 0) or np.any(stops <= 0) or np.any(stops >= ends[-1]) or np.any(waits < 0):
        raise ValueError("invalid scheduled stops")
    ep = np.asarray(elevation_positions_m if elevation_positions_m is not None else [0., ends[-1]], dtype=float)
    eh = np.asarray(elevation_values_m if elevation_values_m is not None else [0., 0.], dtype=float)
    if len(ep) != len(eh) or len(ep) < 2 or np.any(np.diff(ep) <= 0) or not np.all(np.isfinite(eh)):
        raise ValueError("invalid elevation profile")
    x = np.unique(np.r_[np.arange(0, ends[-1], settings.spatial_step_m), starts, ends, stops, ep[(ep>=0)&(ep<=ends[-1])]])
    # Avoid micron-sized cells at coincident generated events.
    x = x[np.r_[True, np.diff(x)>1e-7]]
    x[0], x[-1] = 0., ends[-1]
    idx = np.minimum(np.searchsorted(ends, x, side="right"), len(roads)-1)
    h = np.interp(x, ep, eh)
    grade = np.diff(h)/np.diff(x)
    rho = air_density_kg_m3(temperature_f, .5*(h[:-1]+h[1:])/.3048)
    limits = np.asarray([np.nan if r.speed_limit_mph is None else r.speed_limit_mph for r in roads])
    stop_x = np.r_[stops, ends[-1]]
    stop_indices = _nearest_nodes(x, stop_x)
    road_indices = _nearest_nodes(x, starts)
    wait_by_node = np.zeros(len(x))
    wait_by_node[_nearest_nodes(x, stops)] = waits
    cumulative_wait = np.cumsum(wait_by_node)
    nominal_t = np.r_[0., np.cumsum(np.diff(x)/np.maximum(traffic[idx[:-1]]*MPH_TO_MPS, 1.))]
    # Fixed reference-time noise field makes spatial refinement and style comparisons paired.
    ng = np.arange(0, nominal_t[-1]+2, settings.noise_reference_step_s)
    rng = np.random.default_rng(seed)
    initial_noise = rng.standard_normal()
    nudges = rng.standard_normal(len(ng))
    from scipy.signal import lfilter
    noise = lfilter([np.sqrt(1-.94**2)], [1., -.94], nudges)
    noise += (.94**np.arange(len(ng))) * initial_noise
    field = np.interp(nominal_t, ng, noise)
    iterations = 1 if traffic_at_entry is None else 20
    for iteration in range(iterations):
        target_mph, blend = target_speed(traffic[idx], limits[idx], s)
        base = target_mph*MPH_TO_MPS
        fade = np.minimum(base/(10*MPH_TO_MPS), 1.)
        # Missing limits: fade by speed only; known congested roads suppress extra wobble.
        road_fade = np.where(np.isfinite(limits[idx]), blend, 1.)
        target = np.maximum(.1, base+s.noise_mph*MPH_TO_MPS*field*fade*road_fade)
        target[0] = target[-1] = 0.
        target[stop_indices] = 0.
        v, dt, coast_steps = _solve(x, target, base, grade, rho, gross_weight_lb*LB_TO_KG,
                                   s, settings, vehicle, stop_x, starts[1:])
        arrival = np.r_[0., np.cumsum(dt)] + cumulative_wait
        if traffic_at_entry is None:
            break
        updated = np.asarray([traffic_at_entry(i, float(arrival[j])) for i,j in enumerate(road_indices)])
        if not np.all(np.isfinite(updated)) or np.any(updated <= 0):
            raise InfeasibleTrace("traffic callback returned invalid speed")
        if np.allclose(updated, traffic, rtol=0, atol=1e-7):
            break
        traffic = updated
    else:
        raise InfeasibleTrace("edge-entry traffic schedule did not converge in 20 passes")
    # Subdivide constant-acceleration intervals in time: preserve integrated distance exactly.
    subdivisions = np.maximum(1, np.ceil(dt/settings.output_step_s).astype(int))
    interval = np.repeat(np.arange(len(dt)), subdivisions)
    offsets = np.arange(subdivisions.sum()) - np.repeat(np.r_[0, np.cumsum(subdivisions)[:-1]], subdivisions)
    fraction = offsets/subdivisions[interval]
    begin = np.r_[0., np.cumsum(dt)[:-1]] + cumulative_wait[:-1]
    times = begin[interval]+fraction*dt[interval]
    speeds = v[interval]+fraction*(v[interval+1]-v[interval])
    position = x[interval]+dt[interval]*(v[interval]*fraction+.5*(v[interval+1]-v[interval])*fraction**2)
    # Add both ends of dwell; start-of-next-motion samples already include dwell end.
    dwell_nodes = np.flatnonzero(wait_by_node > 0)
    times = np.r_[times, arrival[-1], arrival[dwell_nodes]-wait_by_node[dwell_nodes]]
    speeds = np.r_[speeds, 0., np.zeros(len(dwell_nodes))]
    position = np.r_[position, x[-1], x[dwell_nodes]]
    order = np.argsort(times, kind="stable")
    times, speeds, position = times[order], speeds[order], position[order]
    # Include stationary samples so the legacy physics trace-resolution checker remains valid.
    extra_t = np.concatenate([np.arange(arrival[j]-wait_by_node[j]+settings.output_step_s,
                                      arrival[j], settings.output_step_s) for j in dwell_nodes]) if len(dwell_nodes) else np.array([])
    if len(extra_t):
        extra_x = np.interp(extra_t, times, position)
        times, speeds, position = np.r_[times,extra_t], np.r_[speeds,np.zeros(len(extra_t))], np.r_[position,extra_x]
        order = np.argsort(times,kind="stable")
        times,speeds,position = times[order],speeds[order],position[order]
    keep = np.r_[True,np.diff(times)>1e-8]
    times,speeds,position = times[keep],speeds[keep],position[keep]
    elevations = np.interp(position,ep,eh)/.3048
    physics = simulate_trace_physics(times,speeds/MPH_TO_MPS,elevations,temperature_f,gross_weight_lb,
                                    hvac_mode="off",vehicle=vehicle,
                                    base_aux_kw=vehicle.base_aux_kw,epto_kw=vehicle.epto_kw)
    a = np.diff(speeds)/np.diff(times)
    vm = .5*(speeds[:-1]+speeds[1:])
    ds = vm*np.diff(times)
    theta = np.arctan2(np.diff(elevations)*.3048,np.maximum(ds,1e-9))
    density = air_density_kg_m3(temperature_f,.5*(elevations[:-1]+elevations[1:]))
    force = gross_weight_lb*LB_TO_KG*(a+G*(np.sin(theta)+vehicle.rolling_resistance*np.cos(theta))) + .5*vehicle.drag_coefficient*vehicle.frontal_area_m2*density*vm**2
    power = force*vm/1000
    stop_events = []
    for j in stop_indices:
        k = j-1
        while k > 0 and v[k]-v[k-1] <= 1e-8:
            k -= 1
        stop_events.append({"position_m":float(x[j]),"deceleration_start_m":float(x[k]),
            "entry_speed_mph":float(v[k]/MPH_TO_MPS),"deceleration_distance_m":float(x[j]-x[k]),
            "deceleration_seconds":float(dt[k:j].sum())})
    config_hash = configuration_hash()
    if settings != Settings() or s != STYLES[driver_profile] or vehicle != VehicleConfig():
        config_hash = hashlib.sha256(json.dumps({"base":config_hash,"settings":asdict(settings),
            "style":asdict(s),"vehicle":asdict(vehicle)},sort_keys=True).encode()).hexdigest()
    diagnostics = {"simulator_version": VERSION,"config_sha256":config_hash,
        "max_acceleration_mps2":float(a.max()),"max_deceleration_mps2":float(-a.min()),
        "peak_positive_wheel_kw":float(max(0,power.max())),
        "distance_error_fraction":float(abs(ds.sum()-ends[-1])/ends[-1]),
        "stop_position_error_m":float(max([0.]+[abs(x[j]-z) for j,z in zip(stop_indices,stop_x)])),
        "coast_cells":coast_steps,"traffic_iterations":iteration+1,
        "stop_events":stop_events,
        "unknown_speed_limit_segments":int(np.sum(~np.isfinite(limits))),
        "duration_seconds":float(times[-1]),"traffic_entry_speeds_mph":traffic.tolist(),
        "road_entry_elapsed_s":arrival[road_indices].tolist(),
        "constraint_pass":bool(a.max()<=s.acceleration_mps2*1.01 and -a.min()<=s.braking_mps2*1.01
                               and power.max()<=settings.power_kw*1.01 and abs(ds.sum()-ends[-1])/ends[-1]<=.001)}
    return {"times_s":times,"speeds_mph":speeds/MPH_TO_MPS,"distance_m":position,
            "elevations_ft":elevations,"acceleration_mps2":a,"wheel_power_kw":power,
            "physics":physics,"diagnostics":diagnostics}


def predict_candidate(trace_result, driver_profile, temperature_f, gross_weight_lb, baseline_altitude_ft, artifact):
    """Checked experimental inference; old public prediction remains unchanged."""
    from .energy_nn import predict_propulsion_from_features
    from types import SimpleNamespace
    info = trace_result["diagnostics"]
    if artifact.get("simulator_version") != info["simulator_version"] or artifact.get("simulator_config_sha256") != info["config_sha256"]:
        raise ValueError("candidate and trace simulator versions/configurations do not match")
    features = SimpleNamespace(**asdict(trace_result["physics"].features),simulator_version=info["simulator_version"],
                               simulator_config_sha256=info["config_sha256"])
    return predict_propulsion_from_features(features,temperature_f,gross_weight_lb,
                                           baseline_altitude_ft,driver_profile,artifact)
