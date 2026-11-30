# City NN energy model

The planner, truck limits, charging and incident detours, benchmark, and battery-drain simulation use the selected neural network: `energy_nn_results_city_adapted.json`. There is no runtime model selector or fallback energy predictor. Missing or malformed weights return `503 model_unavailable`; an unsupported `energy_params.model` returns `400`.

## Inference

`energy_model/inference.py` loads the selected `energy_nn_v3` control ensemble and verifies its simulator fingerprint. Each member has 12 normalized inputs, a 32-unit ReLU layer, and one linear output. Members are averaged, then propulsion energy is floored at zero. The artifact is validated for input order, shapes and finite parameters. A request pins the loaded weights for its entire calculation.

The ten physical inputs represent distance, average speed, temperature, load, aerodynamic speed squared, temperature and altitude interactions, weighted ascent/descent, and positive acceleration work. Two indicator inputs distinguish Eco and Normal; both are zero for Aggressive.

Google supplies distance, duration and endpoint elevations, not second-by-second telemetry.
`solver_energy.py` constructs a synthetic leg using the same `driving_v2.simulate()`
as the evaluated source model, with seed 42. Provider duration supplies aggregate
traffic speed. Simulated duration is an output: traces are never rescaled to force
an ETA. Acceleration, braking, coasting, a 150 kW wheel-power assumption and vehicle
mass determine the trajectory. Elevation is interpolated between endpoints.
Posted speed limits remain unknown, so limit-based style speed factors are suppressed.

The simulation cache includes weight, style, distance, original provider duration,
elevations, temperature and simulator fingerprint. Features are recomputed at each
weight; the previous adapter's linear weight-scaling shortcut is no longer used.

Planning costs use the truck's midpoint load. After a route is chosen, energy,
travel time and arrival times are recalculated as its actual cargo is unloaded.
Responses retain original provider `matrices.time`; each returned leg has simulated
`time_s` and original `reference_time_s`. Later solves reuse the original inputs.

Total predicted energy is:

```
max(0, ensemble propulsion prediction)
  + driving_hours * (5 kW base auxiliary + 5 kW ePTO + HVAC)
```

HVAC contributes 4 kW when enabled and zero when disabled. The response breakdown is `propulsion`, `base_aux`, `epto` and `hvac`, all in kWh. Unloading adds service time but no driving energy in this demo.

## Driver defaults and run overrides

Saved driver profiles contain a stable `id`, `name` and usual `driving_style`: `eco`, `normal` or `aggressive`. A vehicle's effective style is its explicit `driving_style_override`, otherwise the assigned driver's snapshotted usual style, otherwise Normal. A run override never updates driver memory. Moving a driver clears the old binding and clears overrides on the changed assignments. Battery packs, capacity and vehicle weight stay attached to the truck.

Style controls acceleration, braking, coasting and speed variation in the shared
simulator. The former fixed 0.9/1.1 cruise-time multipliers have been removed.
There is no fixed percentage energy saving or penalty. Raw traffic matrices are
retained and the simulation is run once for each distinct leg/load/style input.

## How energy relates to the solvers

Every truck gets its own objective cost, time and energy-bound matrices. Energy objectives evaluate each truck at its midpoint load; objective normalization uses common fleet scales so more efficient trucks keep their relative advantage. Routes are evaluated again after solving, with cargo unloading after each delivery, using the same style and weights. Different profiles can change stop assignment, order, travel time and battery feasibility; they need not produce a different route on every input.

Fleet battery constraints enumerate **every feasible discrete delivery load** for
an arc and take the maximum prediction, rounding up to Wh. For ordinary routing,
the states cover equal cargo shares for every possible assigned stop count. This
replaces the old activation-root maximum: with load-dependent motion, network
inputs are no longer affine in weight, so that argument is invalid.

Breakdown rescue enumerates the combinations of remaining own parcels and rescued
parcels. Rolling replans and the drain simulation enumerate remaining cargo levels,
including undelivered/dropped cargo on the return. Only a completed normal delivery
route uses the empty-return shortcut. Custom callers with other cargo policies
must pass their complete `weight_states`; this is not a bound over arbitrary
continuous masses or measured vehicle energy. Enumerating loads costs more than
the previous shortcut, especially on large matrices. Simulation results are cached.
Benchmark and drain-simulation initial plans enumerate only loads permitted by
their hard stop cap. Production fleet planning permits extra stops through a soft
cap, so it must retain all possible stop counts.
For scale, the local 19-stop Plymouth battery benchmark (four trucks) took about
74 seconds with this implementation. Large cold solves can take minutes; deployment
request timeouts must account for this, and the model integration is not a latency
improvement over the previous adapter.

Selected fleet routes and rolling replans receive an actual-load battery recheck.
The drain simulation and rolling replans check the fixed remaining order at its
known loads before rejecting it; only alternative orders need the all-load bounds.
Single-truck TSP alternatives retain their report-and-flag behavior; the reserve
is enforced by the fleet VRP. Infeasible fleet stops are explicitly unserved.

## Weight model

The default truck leaves at 13,000 lb, with four 20 kWh battery packs. Empty weight is 7,000 lb with four packs; adding/removing a pack changes empty weight by 200 kg (440.924 lb). Cargo is gross minus empty weight, spread evenly across the truck's assigned deliveries. A driver assignment never copies historical profile pack/weight fields into the truck.

## Versioning and limitations

Every optimize response includes `energy_model` with name, model version, SHA-256, adapter version and simulator version/fingerprint, plus resolved vehicles and driver snapshots. Send that metadata back as `expected_energy_model` on dependent requests; stale models are rejected instead of mixing old legs with new weights. Saved versions preserve their resolved driver defaults even if driver memory changes later.

The synthetic traces and driver distributions are modeling assumptions. Endpoint elevation does not capture every hill; unknown speed limits cannot establish road safety constraints; predicted Eco savings are not guaranteed. No measured vehicle accuracy or real-world battery guarantee is claimed. Charging/incident detours use the original leg's effective style and the returned road duration. The existing traffic playback and battery-drain demo remain simulations, not telemetry validation.

## Selected model and reproduction

The shipped model SHA-256 is
`fddb0e4142c848a695bc4bcf568697654818de3df3027c5a22e7cdeefcca125d`.
Its simulator configuration SHA-256 is
`fd649b82a5bcad2a2024960075cf375029c0cc6632bd9809163e9b636ec3464d`.
The model preserves the original hidden layers and normalization while adapting
165 output parameters with synthetic driving data. Source snapshot fingerprints
are recorded in `energy_model/source_provenance.json`.

```bash
python -m pip install -r requirements.txt
python simulate_driving_v2.py --profile all
python -m pytest -q tests/test_current_city_nn.py tests/test_nn_drivers.py
```

The CLI prints the exact model path/version/hash, physics-reference energy,
NN energy and per-case error. It runs an explicit synthetic road scenario;
it does not replay the original 300 LA routes. `tests/fixtures/current_city_nn.json`
contains seven outputs generated independently by the source runtime, covering
all three styles, load/power limits, descending, a short leg and stationary load.
Neither command needs licensed traffic data or API keys.

On the source project's 300 known LA routes, this model's total-energy MAPE was
1.091% with recorded traffic and 1.369% with forecast traffic. Those are full-route
simulation-reference results, not guarantees for this Demo's aggregate legs,
new testcases, or real batteries. Some individual cases exceed 4%. Integration
checks establish the same calculations, not a new accuracy result. Keep a friend's
test inputs unchanged when comparing versions; report total/propulsion energy and
reference/forecast input conditions separately.

The previous `energy_nn_results_city.json` remains available via `ENERGY_NN_PATH`
or the CLI's `--network` for explicit weight comparisons on the **current dynamics**.
It does not reproduce the old rescaled-trace adapter. Restart an existing service
to load the updated code. A model with an incompatible simulator is rejected.
