# Backend API

Everything is served by [`route_optimizer_backend.py`](../route_optimizer_backend.py) (Flask) on
**http://localhost:5001**. The React app reaches it through `API_BASE` in
[`route-optimizer-frontend/src/api.js`](../route-optimizer-frontend/src/api.js), which is hard-coded
to `http://localhost:5001/api`.

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/health` | GET | `{status, api_key_set}` |
| `/api/set_key` | POST | `{api_key}`. Sets the Google key at runtime instead of using `.env` |
| `/api/geocode` | POST | `{address}` → `{result: {address, formatted_address, lat, lng}}` |
| `/api/geocode_batch` | POST | `{addresses: [...]}` → `{results: [...], errors: [...]}`; `status` is `partial` if any failed |
| **`/api/optimize`** | POST | **The main endpoint.** Solve the routes and estimate energy (below) |
| `/api/directions` | POST | `{locations, order}` → raw Routes API response in `directions`, decoded road geometry in `route` (below) |
| `/api/replan` | POST | Simulate a breakdown on a plan and re-plan the rest of the day (below) |
| `/api/suggest` | POST | Check a solved plan for a problem and test fixes for it |
| `/api/replan_incidents` | POST | `{legs, num_accidents}` → crash hotspots on the route and reroutes for every on/off combination (stop order kept) |
| `/api/reroute_from` | POST | `{position, destination, accidents}` → reroute for a truck already driving |
| `/api/replan_tick` | POST | Drive simulation rolling replan (every 5 sim minutes): each truck keeps the leg it is on; its remaining stops are re-sequenced with the traffic forecast issued at the tick time. A new order is adopted only if it is ≥ 2% cheaper on the goals, and `alert` is set when stops no longer fit the battery. Optional per-truck `drain_estimate` (default 1.0) scales the battery check for the drain what-if; each truck's result reports `drain_estimate`, `need_kwh` and `budget_kwh`. See `replan_tick()` |
| `/api/plan_charging` | POST | `{vehicles: [{vehicle_id, battery_kwh, reserve_pct?, legs}], energy_params}` → one charging stop per truck that would end below its reserve |
| `/api/chat` | POST | Chat assistant. See [chat-assistant.md](chat-assistant.md) |
| `/api/memory` | GET / DELETE | Saved driver profiles. See [chat-assistant.md](chat-assistant.md#driver-memory) |
| `/api/benchmark/scenarios` | GET | Saved benchmark scenarios |
| `/api/benchmark/algorithms` | GET | Registered benchmark algorithms |
| `/api/benchmark/run` | POST | `{scenario_id, max_vehicles=3, algorithms?, ortools_time_limit_s?}` → per-K, per-algorithm metrics |
| `/api/benchmark/fixed_plan` | GET | `?scenario_id=&num_vehicles=` → the fixed stop order for a scenario |
| `/api/benchmark/simulate` | POST | Battery-limited plan driven with extra drain, re-planning at every stop (see `benchmark/simulate.py`) |

Every endpoint returns `"status": "ok"` on success, or `"status": "error"` with a `message`.

---

## `POST /api/directions`

The planner and benchmark/simulation maps use this proxy instead of the legacy
browser `DirectionsService`. The Google server key is read from `GOOGLE_MAPS_API_KEY`;
the browser sends only coordinates and the solver's fixed stop order.

`locations` is a list of `{lat, lng}` objects. `order` contains 2–27 valid location
indices (origin, at most 25 intermediates, destination), defaulting to input order.
Include the starting depot again to close a route; open breakdown routes stay open.
Waypoint reordering is disabled. Invalid input returns 400 before making a Google call.

Success returns `{status: "ok", directions, route}`. `directions` retains the raw
`computeRoutes` response for existing clients. `route` contains:

- `path`: decoded road coordinates, each `{lat, lng}`.
- `distance_m`, `time_s`: Google's road distance and duration.
- `legs`: one entry per consecutive pair in `order`, with the same three fields.

These paths draw the map and position playback/depletion markers; they do not replace
the optimizer's NN estimates or traffic measurements. The frontend shares requests
across maps, caches geometry for five minutes and splits longer routes at a shared
boundary stop without losing leg alignment.

A missing backend key returns 503 (`code: "google_key_missing"`); an upstream timeout
returns 504; rejected or incomplete Google routes return 502 with a message. Failed
requests are retryable and are never substituted with straight-line road geometry.

## `POST /api/optimize`

**Code:** [`optimize_route()`](../route_optimizer_backend.py#L1934).

The steps:

1. Fetch the distance and time matrices from Google, in 10×10 batches, unless the request
   sends back the ones from an earlier solve of the same locations (`precomputed`).
2. Fetch the elevation of every location (same exception).
3. Pick which solvers run.
4. Build the cost matrix from the optimization goals, and solve.
5. For every route, compute distance, time and per-leg energy.
6. If there is more than one vehicle, also solve with OR-Tools and compute per-vehicle energy and battery.

### Request

```json
{
  "locations": [
    {"address": "1400 S Douglass Rd, Anaheim, CA", "lat": 33.8113, "lng": -117.8770, "formatted_address": "..."},
    {"address": "11232 Knott Ave, Stanton, CA",    "lat": 33.8040, "lng": -118.0026, "formatted_address": "..."}
  ],
  "mode": "distance",
  "return_to_start": true,
  "solver": "auto",
  "vehicles": [
    {"id": 1, "name": "Vehicle 1", "weight_lbs": 13000, "battery_packs": 4, "battery_kwh": 80, "driver": "Wang"},
    {"id": 2, "name": "Vehicle 2", "weight_lbs": 15000, "battery_packs": 6, "battery_kwh": 120}
  ],
  "energy_params": {
    "temperature_c": 20,
    "unload_time_min": 30,
    "has_climate_control": true,
    "model": "city_nn"
  },
  "traffic": {"departure": "07:30"},
  "goals": {"distance": "low", "time": "off", "energy": "high", "balance": "off", "battery_reserve_pct": 20},
  "priority_stops": [3],
  "precomputed": {"distance": [[...]], "time": [[...]], "elevations": [...]}
}
```

| Field | Default | Meaning |
|---|---|---|
| `locations` | required | 2–25 geocoded points. **Index 0 is the depot** (start). Each needs `lat` and `lng`; `address` and `formatted_address` are passed through to the output |
| `mode` | `"distance"` | Which matrix the solvers minimize: `"distance"` (metres) or `"time"` (seconds). The UI always sends `"distance"` |
| `return_to_start` | `false` | Closed tour back to the depot. Forced to `true` when there is more than one vehicle. The UI always sends `true` |
| `solver` | `"auto"` | `auto`, `held_karp`, `2opt`, `nearest_neighbor` or `ortools_vrp`. Decides whether Held-Karp runs (see [solvers.md](solvers.md#how-apioptimize-decides-what-to-run)) |
| `vehicles` | `num_vehicles` default vehicles | One entry per truck. Its length is the fleet size K. `weight_lbs` is the gross weight leaving the depot (truck, batteries and cargo). `battery_packs` sets the empty-truck weight. `battery_kwh` is the capacity used in the fleet battery check. `name` and `driver` are passed through to the fleet results. Older clients may send `weight_tonnes` instead of `weight_lbs` |
| `num_vehicles` | 1 | Older form of the fleet size. Ignored when `vehicles` is sent |
| `energy_params.temperature_c` | 20 | Ambient °C, used for every leg |
| `energy_params.unload_time_min` | 30 | Minutes per delivery stop. Adds to time, not energy |
| `energy_params.has_climate_control` | `true` | Adds 4 kW over driving duration |
| `vehicles[].driving_style_override` | `null` | `eco` / `normal` / `aggressive`, or `null` to use the assigned driver’s usual style |
| `vehicles[].driver_id` | `null` | Saved driver ID; moving a driver preserves truck specifications |
| `energy_params.model` | `"city_nn"` | Only City NN is supported |
| `traffic` | `null` | `{"departure": "now"}` or `{"departure": "HH:MM"}`: travel times are Google's traffic prediction for that departure at the depot (the next time its clock reads `HH:MM`). `null`: Google's typical times |
| `traffic_source` | `"google"` | `"forecast"` / `"historical"` / `"ground_truth"`: travel times from the traffic data package instead (overrides `traffic`; reuses matching `precomputed` traffic source and departure); needs `departure_time`. The Held-Karp result then gets `traffic` with the route's travel time driven on the measured speeds |
| `departure_time` | — | `"2025-11-12T07:30"`, for `traffic_source` |
| `energy_params.battery_reserve_pct` | — | Used as `goals.battery_reserve_pct` when the goals set no reserve |
| `energy_params.total_weight_lbs`, `base_weight_lbs` | 19,500 / 7,000 | Effectively unused (see [energy-model.md](energy-model.md#other-inputs-and-what-they-affect)) |
| `algorithms` | (from `solver`) | Explicit list to run (`held_karp` / `optimal`, `nearest_neighbor` / `greedy`, `2opt`). Overrides `solver` |
| `goals` | distance only | Levels `off` / `low` / `medium` / `high` for `distance`, `time`, `energy`, `balance`, plus `battery_reserve_pct` (0–50 = enforce on fleets, default 20 when left out; `null` = report only). What the solvers minimise; see [planning.md](planning.md#optimization-goals). Without `goals`, `mode: "time"` still means "minimise time" |
| `priority_stops` | `[]` | Location indices (1 … n−1) to serve before the other stops on their truck |
| `precomputed` | — | `{distance, time, elevations, traffic}` as returned by an earlier solve of the **same** locations. Skips every Google call. Ignored if the shapes do not match `locations`, or if its `traffic` departure differs from the request's |

What the vehicle defaults mean: 13,000 lbs, 4 packs and 80 kWh. One pack is 20 kWh and 200 kg.
The empty truck weighs 7,000 lbs at 4 packs. The details are in [energy-model.md](energy-model.md#weight-model).

### Response

Besides the results, the response carries `matrices` (Google's distance and time matrices,
**before** the driving style is applied, so a re-solve that sends them back does not apply it
twice), `elevations`, `goals`, `priority_stops`, resolved `vehicles`, `energy_model`, and `traffic`:
`null`, or `{departure, departure_ts, departure_local, time_zone}`, the departure the travel times
were priced for (`time_zone` is the depot's, from the Google Time Zone API, or "server local time").

```
{
  "status": "ok",
  "mode": "distance",
  "num_locations": 6,
  "results": {
    "optimal":  <route>,      Held-Karp, or the 2-opt/NN stand-in (then "substituted_for": "held_karp")
    "greedy":   <route>,      nearest neighbor
    "2opt":     <route>,
    "ortools_fleet": <fleet>  only when there is more than one vehicle
  },
  "comparison": {...},        greedy vs optimal savings
  "solver":     {...},        what ran and why
  "energy_params": {...},     the conditions used
  "matrices": {"distance": [[m]], "time": [[s]]}
}
```

**`<route>`**: a single-vehicle route over all stops, using vehicle 1's weight and packs.

| Field | Meaning |
|---|---|
| `order` | Indices into `locations`, starting at 0 |
| `cost` | The solver's objective, in matrix units (m or s) |
| `algorithm`, `solve_time_ms` | Which solver ran and how long it took |
| `ordered_locations` | `locations` in visiting order |
| `total_distance_m`, `total_distance_mi` | Including the return to the depot |
| `travel_time_s` | Driving time |
| `unload_time_s` | `unload_time_min × number of stops` |
| `total_time_s`, `total_time_min` | Driving time plus unloading time |
| `total_energy_kwh`, `avg_energy_per_km`, `avg_energy_per_mile` | Sum over the legs |
| `weight_params` | `{total_weight_lbs, base_weight_lbs, cargo_weight_lbs, weight_per_stop_lbs, num_delivery_stops}` |
| `legs[]` | One per leg (below); the last one has `return_leg: true` |
| `google_maps_url` | Opens the route in Google Maps |
| `return_to_start` | Echo of the request |
| `battery_capacity_kwh`, `battery_remaining_kwh`, `battery_remaining_pct`, `battery_depleted` | Vehicle 1's battery against this route. Checked, not enforced: one truck has to visit every stop |
| `battery_reserve_pct`, `battery_reserve_ok` | Present when a reserve is set |
| `battery_depletion` | Where the battery runs out, or `null` if it lasts: `{leg_index, fraction, distance_into_leg_m, distance_left_m, from, to, from_depot, to_depot, at_s, capacity_kwh, route_energy_kwh}`. `fraction` is how far into leg `leg_index`; approximate, because the energy is spread evenly along the leg |
| `eta_s` | Arrival time at each location, in seconds after dispatch (unload time included) |

**`legs[]`** (single-vehicle routes):

| Field | Meaning |
|---|---|
| `from`, `to` | Location objects |
| `distance_m`, `distance_mi`, `distance_km` | Leg distance |
| `time_s`, `time_min` | Leg driving time |
| `avg_speed_kmh`, `avg_speed_mph` | The `v` used in the energy model |
| `elevation_from_m`, `elevation_to_m`, `elevation_gain_m` | `h` and `Δh` in the energy model |
| `vehicle_weight_lbs`, `vehicle_weight_tonnes` | `W` for this leg |
| `energy_kwh`, `energy_per_km`, `energy_per_mile` | The leg's energy |
| `energy_breakdown` | `propulsion`, `base_aux`, `epto`, `hvac` in kWh |
| `return_leg` | `true` on the leg back to the depot |

**`<fleet>`** (`results.ortools_fleet`):

| Field | Meaning |
|---|---|
| `num_vehicles_requested`, `num_vehicles_used` | Empty trucks are dropped |
| `routes[]` | One per truck that has stops (below) |
| `total_distance_m`, `total_distance_mi` | All trucks combined |
| `makespan_s`, `makespan_min` | When the last truck finishes (driving + unloading); trucks leave together |
| `travel_makespan_s` | The longest driving time of any one truck |
| `total_travel_time_s`, `total_unload_time_s`, `total_driver_time_s` | Sums over trucks. Driver time is a proxy for labour cost |
| `total_energy_kwh`, `avg_energy_per_mile` | All trucks combined |
| `solve_time_ms` | OR-Tools solve time |
| `unserved` | `[{index, location}]`: stops no truck could take within the battery reserve. Empty without a reserve |
| `goals`, `weights` | The goals used and the weights they became |

**`routes[]`**: `vehicle_index` (position in the request's `vehicles`), `vehicle_id`, `vehicle_name`, `driver`,
`vehicle_config` `{total_weight_lbs, cargo_weight_lbs, weight_per_stop_lbs, battery_kwh, battery_packs}`,
`order` (location indices, depot at both ends), `stop_kinds` (one per location: `depot` / `stop`, and after a
breakdown also `done` / `pickup` / `rescue`), `eta_s`, `ordered_locations`, `total_distance_m/_mi`, `travel_time_s`,
`unload_time_s`, `total_time_s/_min`, `num_delivery_stops`, `total_energy_kwh`, `battery_capacity_kwh`,
`battery_remaining_kwh`, `battery_remaining_pct`, `battery_depleted`, `battery_reserve_pct/_ok` (with a reserve),
`battery_depletion` (as for single-vehicle routes),
`google_maps_url`, and `legs[]`. Fleet legs are a lighter version of the single-vehicle legs:
`from`, `to`, `distance_m/_mi`, `time_s/_min`, `vehicle_weight_lbs/_tonnes`, `energy_kwh`, `return_leg`, `to_kind`.
Each route keeps its own vehicle's weight, packs and driver, and trucks left without stops are dropped.

**`comparison`**: present when both `optimal` and `greedy` ran. Contains `distance_saved_m/_mi/_percent`,
`time_saved_s/_min/_percent` and `energy_saved_kwh/_percent`, each computed as greedy minus optimal.

**`solver`**:

| Field | Meaning |
|---|---|
| `requested` | The setting that was sent |
| `effective` | What it resolved to |
| `algorithms` | The TSP solvers that ran |
| `fallback_baseline` | The solver used as a stand-in if Held-Karp did not run |
| `held_karp_estimate_ms` | Predicted Held-Karp runtime |
| `note` | Why Held-Karp was skipped, if it was |
| `baseline_solver`, `baseline_label`, `baseline_exact` | Which solver's route `results.optimal` holds, and whether it is the proven optimum |

**`energy_params`**: `temperature_c`, `temperature_f`, `vehicle_weight_tonnes`, `vehicle_weight_lbs` (vehicle 1), `has_climate_control`, `model`.

Also at the top level: `elevations` (metres, one per location; send them back with the
matrices as `precomputed`), `goals` (the goals used, with `weights`) and `priority_stops`.
The routes' `cost` fields are in the goals' objective units, not metres, unless the goals
are the default distance-only ones.

### Example

```bash
curl -s -X POST http://localhost:5001/api/optimize -H "Content-Type: application/json" -d '{
  "locations": [
    {"address": "Ann Arbor, MI",  "lat": 42.2808, "lng": -83.7430},
    {"address": "Detroit, MI",    "lat": 42.3314, "lng": -83.0458},
    {"address": "Ypsilanti, MI",  "lat": 42.2411, "lng": -83.6130}
  ],
  "return_to_start": true,
  "vehicles": [{"id": 1, "weight_lbs": 15000, "battery_packs": 6, "battery_kwh": 120}],
  "energy_params": {"temperature_c": 5, "has_climate_control": true}
}'
```

This needs `GOOGLE_MAPS_API_KEY` in `.env`. Each call makes `ceil(n/25)²` Routes API route-matrix
requests and one Elevation request, where n is the number of locations. Geocoding happens
earlier, in the UI's "Validate Addresses" step.

---

## `POST /api/suggest`

Checks a solved plan for a problem and tests fixes for it ([`suggest_fix`](../route_optimizer_backend.py#L1832)). The page calls
it after every solve; see [chat-assistant.md](chat-assistant.md#suggestions-after-each-solve).

**Request:** the `/api/optimize` request that produced the plan, plus `precomputed` (its matrices
and elevations, as the optimize response returned them), `results` (the optimize response's
`results`) and `lang` (`en`). Without `precomputed` nothing is checked, so the endpoint
never makes Google calls.

**Response:** `{"status": "ok", "suggestion": null}` when the plan has no problem, else

| Field | Meaning |
|---|---|
| `kind` | `battery`, `unserved`, `thin` or `imbalance` |
| `problem` | The problem in words, with its numbers |
| `tried` | `[{axis, label, ok, result}]`: each fix tried, in order, and whether it solved the problem |
| `fix` | `{axis, value, label, effect}` for the first fix that worked, or `null` |
| `message` | The chat message: problem, what was tried, the fix and its measured effect, "Apply it? (yes / no)" |
| `pending` | `{question, axis, queued: [change]}` to echo to `/api/chat`, so "yes" applies the fix; `null` without a fix |

## `POST /api/replan`

**Code:** [`replan_route()`](../route_optimizer_backend.py#L2365) →
[`replan_breakdown()`](../route_optimizer_backend.py#L1298). The model behind it is
explained in [planning.md](planning.md#breakdown-re-planning).

Simulates one truck breaking down part-way through a plan, and re-plans the rest of the day.

```json
{
  "locations": [...],                  same as /api/optimize; index 0 is the depot
  "vehicles": [...],                   same as /api/optimize
  "energy_params": {...},
  "goals": {...},                      the reserve, if any, also limits the re-plan
  "plan": [{"vehicle_index": 0, "order": [0, 2, 1, 3, 0]},
           {"vehicle_index": 1, "order": [0, 5, 4, 0]}],
  "event": {"vehicle_index": 1, "after_stop": 1, "spare_truck": false},
  "precomputed": {"distance": [[...]], "time": [[...]], "elevations": [...]},
  "lang": "en"
}
```

| Field | Meaning |
|---|---|
| `plan` | The routes being driven: `routes[].vehicle_index` and `routes[].order` from `/api/optimize`. For a single-truck plan, `[{"vehicle_index": 0, "order": optimal.order + [0]}]` |
| `event.vehicle_index` | The truck that breaks down |
| `event.after_stop` | Stops it completed first. 0 = it broke down leaving the depot |
| `event.at_minute` | Instead of `after_stop`: minutes after dispatch |
| `event.spare_truck` | Allow a spare truck from the depot. Always allowed for a single-truck plan |
| `precomputed` | Optional; without it the matrices and elevations are fetched from Google |

**Response:** `{"status": "ok", "nothing": false, "message": "...", "results": {"ortools_fleet": <fleet>}}`.
The fleet has the `/api/optimize` shape. It covers the whole day, from dispatch, and adds:

- per route: `status` (`broken_down`, `rescue`, `continues`, `spare`), with `stop_kinds` marking
  stops already delivered or under way (`done`), cargo pickups at the breakdown site
  (`pickup`) and stranded stops (`rescue`). The broken truck's route ends where it stopped,
  and its `total_time_s` is the moment of the breakdown;
- `unserved`: stops nobody could take, plus any the plan had already left unserved
  (`before_breakdown: true`);
- `disruption`: `{vehicle_index, vehicle_label, after_stop, at_s, crash_site, stranded,
  reassigned: [{location, to}], spare_used, was_makespan_s, transfer_min_per_order, message}`.

If the truck had already finished its deliveries at that moment, the response is
`{"status": "ok", "nothing": true, "message": "..."}`.

## Driver and model snapshots

Resolved vehicles and routes include `driver_id`, `driver_snapshot` (`id`, `name`,
`driving_style`), `driver_default_style`, `driving_style_override`,
`effective_driving_style` and `style_source` (`driver`, `run_override`, `default`).
A driver can be assigned only once per run. Unassigned trucks default to Normal.
GET `/api/memory` returns profiles including stable IDs and usual styles.

`energy_model` contains `name`, `model_version`, `sha256`, `adapter_version`,
`simulator`, `simulator_sha256`, `duration_semantics` and `battery_bound`.
Leg `time_s` is simulated at the actual load; `reference_time_s` preserves the
provider traffic input. The top-level `matrices.time` remains the original provider
matrix for subsequent solves. `energy_model.model_version` defaults to `energy_nn_v3`.
Send it as `expected_energy_model` to dependent optimize, suggest, charging, incident
or breakdown calls. Stale snapshots return 409; missing/invalid NN weights return 503
with `code: model_unavailable`. Other energy model selections return 400.

`/api/suggest` accepts `plan_context`, an opaque identifier for the current settings.
Its pending confirmation includes that identifier and the NN metadata. Echo the
current identifier in `/api/chat`'s `form_state.plan_context`; stale confirmations
produce no changes. The verified fix can be `vehicle_style_overrides` with value
`[{"vehicle_id": 2, "driving_style_override": "eco"}]`.

`/api/benchmark/simulate` accepts `vehicle_styles`, one style per truck in order.
Results include each truck's `effective_driving_style` and top-level model metadata.
The algorithm benchmark uses `energy_params.driving_style` uniformly across its
comparison runs; planner requests use per-vehicle overrides instead.
