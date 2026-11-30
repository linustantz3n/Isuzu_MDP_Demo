#!/usr/bin/env python3
"""Run driving_v2 with the selected output-layer-adapted City NN.

Normal is the default style. Use --network to compare historical weights.
The default weights are shared with planning and LA Replay.
"""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from energy_model.driving_v2 import STYLES, Road, simulate
from energy_model.energy_nn import load_energy_nn
from energy_model.city_nn_runtime import DEFAULT_MODEL_PATH, predict_trace
from energy_model.model_f import MILE_TO_M


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile",choices=(*STYLES,"all"),default="normal")
    parser.add_argument("--distance-miles",type=float,default=3.)
    parser.add_argument("--speed-limit-mph",type=float,default=35.)
    parser.add_argument("--traffic-mph",type=float,default=35.)
    parser.add_argument("--gross-weight-lb",type=float,default=19500.)
    parser.add_argument("--temperature-f",type=float,default=68.)
    parser.add_argument("--stops-per-mile",type=float,default=1.)
    parser.add_argument("--stop-wait-s",type=float,default=20.)
    parser.add_argument("--seed",type=int,default=20261104)
    prediction=parser.add_mutually_exclusive_group()
    prediction.add_argument("--network",type=Path,
        default=DEFAULT_MODEL_PATH,
        help="NN weights; default: City NN with adapted output layers")
    prediction.add_argument("--physics-only",action="store_true",help="skip NN prediction")
    a=parser.parse_args()
    if a.distance_miles<=0 or a.stops_per_mile<0 or a.stop_wait_s<0:
        parser.error("positive distance and nonnegative stop settings required")
    stops=np.arange(1/a.stops_per_mile,a.distance_miles,1/a.stops_per_mile)*MILE_TO_M if a.stops_per_mile else np.array([])
    model=None if a.physics_only else load_energy_nn(a.network)
    output=[]
    for profile in STYLES if a.profile=="all" else (a.profile,):
        r=simulate([Road(a.distance_miles*MILE_TO_M,a.traffic_mph,a.speed_limit_mph,None,"explicit_demo_limit")],
            profile,gross_weight_lb=a.gross_weight_lb,temperature_f=a.temperature_f,
            stop_positions_m=stops,stop_waits_s=np.full(len(stops),a.stop_wait_s),seed=a.seed)
        p=r["physics"]
        row={"profile":profile,"physics_total_kwh":p.total_kwh,"physics_propulsion_kwh":p.propulsion_kwh,
            "duration_seconds":p.features.duration_seconds,"diagnostics":r["diagnostics"]}
        if model:
            predicted,_=predict_trace(r,profile,a.temperature_f,a.gross_weight_lb,0.,model)
            total = predicted + p.base_aux_kwh + p.epto_kwh + p.hvac_kwh
            error_pct = 100 * (total - p.total_kwh) / p.total_kwh
            row.update(network=str(a.network.resolve()),network_version=model["model_version"],
                       network_sha256=hashlib.sha256(a.network.read_bytes()).hexdigest(),
                       reference="simulated_physics_total_kwh",
                       total_energy_error_pct=error_pct,
                       total_energy_absolute_error_pct=abs(error_pct),
                       nn_propulsion_kwh=predicted,nn_total_kwh=predicted+p.base_aux_kwh+p.epto_kwh+p.hvac_kwh)
        output.append(row)
    print(json.dumps(output,indent=2))


if __name__=="__main__":
    main()
