"""Transient conduction in straight-sided planar Tri6 shells with prescribed edge temperatures."""
import numpy as np

from planar_displacement import QUADRATURE
from steady_shell_thermal import edge_shape, load_mesh, sampling_points, select_boundary, stiffness
from steady_solid_thermal import local_matrix, number
from transient_p1_thermal import SCHEMES, boundary_facets, constrained_factor, implicit_steps, main, read_probe, require
from transient_shell_enthalpy import enthalpy_response
from transient_shell_source import integration_intervals, shell_sources, source_curve, source_steps, time_value
from triangle_shape import shape


def shell_capacity(mesh, volume_capacity, thickness):
    # Products of two quadratic basis functions require fourth-degree triangle quadrature.
    reference = np.zeros((6, 6))
    for r, s, weight in QUADRATURE:
        N, _ = shape(np.array([1-r-s, r, s]), 6)
        reference += weight*np.outer(N, N)
    capacities = .5*abs(mesh.det)*thickness*volume_capacity
    return local_matrix(mesh.nodes, capacities[:, None, None]*reference, len(mesh.ids))


def end_flux_operator(mesh, edges, conductivity):
    rows, weights, lengths = [], [], []
    for edge in edges:
        e = edge.element
        a, b = mesh.xy[edge.ends(mesh)]
        dx, dy = b-a
        length = np.hypot(dx, dy)
        normal = np.sign(mesh.det[e])*np.array([dy, -dx])/length
        # The normal derivative is affine along a straight Tri6 edge.
        endpoints = []
        for station in (0., 1.):
            _, deriv = edge_shape(mesh, edge, station)
            endpoints.append(-conductivity*(deriv @ mesh.inverse[e] @ normal))
        rows.append(mesh.nodes[e])
        weights.append(endpoints)
        lengths.append(length)
    return np.asarray(rows), np.asarray(weights), np.asarray(lengths)


def surface_flux(field, operator, thickness, cad_area):
    rows, weights, lengths = operator
    q = np.einsum("eij,ej->ei", weights, field[rows])
    power = float((lengths @ q.mean(axis=1))*thickness)
    absolute = abs(q)
    mean_magnitude = absolute.mean(axis=1)
    cross = ((q[:, 0] < 0) & (q[:, 1] > 0)) | ((q[:, 0] > 0) & (q[:, 1] < 0))
    # A constant edge temperature makes the tangential derivative zero. Integrate |q_n|
    # on each side of an interior zero before averaging the vector magnitude.
    mean_magnitude[cross] -= absolute[cross, 0]*absolute[cross, 1]/absolute[cross].sum(axis=1)
    return {"outward_power_W": power, "outward_mean_mesh_W_m2": power/(thickness*lengths.sum()),
            "outward_mean_CAD_W_m2": power/cad_area, "resultant_mean_mesh_W_m2": float(lengths @ mean_magnitude/lengths.sum()),
            "outward_one_sided_range_W_m2": [float(q.min()), float(q.max())]}


def endpoint_storage_rate(history, dt):
    # A separate derivative of integrated temperature uses only completed time steps.
    if len(history) >= 5:
        weights = np.array([25, -48, 36, -16, 3])/12
    elif len(history) >= 3:
        weights = np.array([3, -4, 1])/2
    else:
        weights = np.array([1, -1])
    values = [row["storage_change_J"] for row in history[-len(weights):][::-1]]
    return float(weights @ values/dt), len(weights)


def temperature_boundaries(boundaries, end):
    """Bind geometry at the initial right limit. Keep the absolute Celsius histories for integration."""
    allowed = {"id", "temperature_C", "ends_m", "segments", "native_node_ids", "time_factors", "time_temperature_C"}
    selected, laws, knots = [], {}, set()
    require(isinstance(boundaries, list), "Expected an array of thermal boundaries.")
    for boundary in boundaries:
        require(isinstance(boundary, dict) and boundary.keys() <= allowed and isinstance(boundary.get("id"), str),
                "Expected prescribed temperatures or explicitly adiabatic edges")
        absolute = "time_temperature_C" in boundary
        scaled = "time_factors" in boundary
        require(absolute != ("temperature_C" in boundary) and not (absolute and scaled),
                "Choose a Celsius temperature with optional factors, or an absolute Celsius table.")
        item = dict(boundary)
        if scaled or absolute:
            key = "time_factors" if scaled else "time_temperature_C"
            times, values = source_curve(item.pop(key), end, key)
            if scaled:
                base = number(item["temperature_C"], "base temperature_C")
                values = [base*v for v in values]
            require(np.all(np.isfinite(values)), "Prescribed temperatures must be finite.")
            laws[item["id"]] = (np.asarray(times, dtype=float), np.asarray(values, dtype=float))
            knots.update(t for t in times if 0 < t < end)
            item["temperature_C"] = values[0]
        selected.append(item)
    return selected, laws, knots


def boundary_values(prescriptions, fixed, laws, end, initial):
    """Two affine laws that agree at their combined breakpoints agree throughout the shared interval."""
    curves, indices, representative = [], {}, []
    checked = set()
    for row in fixed:
        names = list(prescriptions[row])
        for name, value in prescriptions[row].items():
            if name not in indices:
                indices[name] = len(curves)
                curves.append(laws.get(name, ([0., float(end)], [value, value])))
        primary = indices[names[0]]
        representative.append(primary)
        for other_name in names[1:]:
            other = indices[other_name]
            pair = tuple(sorted((primary, other)))
            if pair in checked:
                continue
            a, b = curves[primary], curves[other]
            points = np.union1d(np.union1d(a[0], b[0]), [float(end)])
            points = points[points <= float(end)]
            require(np.allclose(np.interp(points, *a), np.interp(points, *b), rtol=1e-14, atol=1e-14),
                    f"Conflicting prescribed temperatures on a shared node: {names[0]}, {other_name}.")
            checked.add(pair)

    def at(time):
        values = np.array([np.interp(float(time), times, temps) for times, temps in curves])
        return values[representative] - initial

    return at


def solve(node_bytes, element_bytes, req, probe_bytes=None):
    required = {"thickness_m", "conductivity_W_mK", "density_kg_m3",
                "boundaries", "initial_C", "scheme", "step_s", "steps"}
    capacity_keys = {"specific_heat_J_kgK", "specific_heat_table_J_kgK"}
    allowed = required | capacity_keys | {"plane_tolerance_m", "probes", "require_complete_boundary",
                                          "heat_sources", "sample_times_s", "enthalpy_quadrature_refinement"}
    require(isinstance(req, dict) and required <= req.keys() <= allowed and len(req.keys() & capacity_keys) == 1,
            "Incomplete request or unsupported transient shell condition")
    thickness, k, rho, dt = [number(req[key], key) for key in ("thickness_m", "conductivity_W_mK", "density_kg_m3", "step_s")]
    tabulated_cp = "specific_heat_table_J_kgK" in req
    require(tabulated_cp or "enthalpy_quadrature_refinement" not in req, "Enthalpy quadrature requires tabulated specific heat.")
    tol = number(req.get("plane_tolerance_m", 1e-9), "plane_tolerance_m")
    steps, scheme = req["steps"], req["scheme"]
    require(min(thickness, k, rho, dt, tol)>0 and type(steps) is int and steps>0, "Invalid material, geometry or time discretization")
    sourced = "heat_sources" in req
    end_time = time_value(dt)*steps
    boundaries, laws, temperature_knots = temperature_boundaries(req["boundaries"], end_time)
    timed = sourced or bool(laws)
    if tabulated_cp:
        supported_schemes = ("backward_euler", "sdirk2")
    else:
        cp = number(req["specific_heat_J_kgK"], "specific_heat_J_kgK")
        require(cp > 0, "Specific heat must be positive.")
        supported_schemes = SCHEMES if timed else ("backward_euler", "bdf2")
    require(scheme in supported_schemes, f"Supported schemes for this loading: {', '.join(supported_schemes)}.")
    require(timed or "sample_times_s" not in req, "Additional sample times require timed loads.")
    initial = number(req["initial_C"], "initial_C")
    mesh = load_mesh(node_bytes, element_bytes, tol)
    require(mesh.nodes.shape[1] == 6, "Expected a straight-sided six-node shell mesh")
    boundary_facets(mesh.nodes[:, :3])
    groups, cover, prescriptions, natural = select_boundary(mesh, {**req, "boundaries": boundaries}, tol)
    require((sourced or prescriptions) and (laws or all(len(set(values.values())) == 1 for values in prescriptions.values())),
            "Missing or conflicting prescribed temperatures")
    fixed = np.array(sorted(prescriptions), dtype=int)
    prescribed = np.array([next(iter(prescriptions[i].values()))-initial for i in fixed])
    prescribed_at = boundary_values(prescriptions, fixed, laws, end_time, initial) if laws else None
    free = np.setdiff1d(np.arange(len(mesh.ids)), fixed)
    ends = {name: end_flux_operator(mesh, groups[name], k)
            for name, item in cover.items() if item["temperature_C"] is not None}
    for item in req["boundaries"]:
        if item["id"] in laws:
            # Discard the initial ordinate used only to bind an absolute-temperature edge.
            if "time_temperature_C" in item:
                del cover[item["id"]]["temperature_C"]
            cover[item["id"]].update({key: item[key] for key in ("temperature_C", "time_factors", "time_temperature_C")
                                      if key in item}, initial_right_limit_C=laws[item["id"]][1][0])
    for name, (_, _, lengths) in ends.items():
        cover[name].update(CAD_area_m2=thickness*cover[name]["length_m"], mesh_area_m2=thickness*lengths.sum())
    probes = sampling_points(mesh, groups, req.get("probes", []), tol, cover)
    weighted = None if probe_bytes is None else read_probe(probe_bytes, mesh.ids, quadratic=True)
    heat = stiffness(mesh, k*thickness)
    geometry = {"element_type": "Tri6", "nodes": len(mesh.ids), "elements": len(mesh.nodes),
                "material_volume_m3": float(.5*abs(mesh.det).sum()*thickness),
                "max_midside_error_m": mesh.midside_error_m, "max_plane_error_m": mesh.plane_error_m}
    probe_info = {name: data[2] for name, data in probes.items()}

    def read_flux(field):
        return {name: surface_flux(field, op, thickness, cover[name]["CAD_area_m2"]) for name, op in ends.items()}

    if tabulated_cp:
        supply, source_info, knots = shell_sources(mesh,req["heat_sources"],thickness,tol,end_time) if sourced else (None,{},set())
        intervals = integration_intervals(dt,steps,knots | temperature_knots,req.get("sample_times_s",[]))
        result, ids, field = enthalpy_response(mesh,heat,req,fixed,prescribed,probes,weighted,read_flux,intervals,
                                               supply=supply,prescribed_at=prescribed_at)
        result.update(geometry=geometry,boundaries=cover,probes=probe_info,heat_sources=source_info)
        return result, ids, field
    mass = shell_capacity(mesh, rho*cp, thickness)
    storage = np.asarray(mass.sum(axis=0)).ravel()
    u = np.zeros(len(mesh.ids))
    history = [{"time_s": 0., "state": "uniform_before_step", "storage_change_J": 0.,
                "volume_mean_C": initial, "probe_temperatures_C": {name: initial for name in probes}}]
    if weighted is not None:
        history[0]["probe_C"] = initial
    max_free = max_balance = 0.
    if timed:
        if sourced:
            supply, source_info, knots = shell_sources(mesh, req["heat_sources"], thickness, tol, end_time)
        else:
            zero_load = np.zeros_like(u)
            supply, source_info, knots = lambda t: zero_load, {}, set()
        if laws and np.any(prescribed):
            # Apply a jump at 0+ without imparting an impulse to free heat-capacity rows.
            u[fixed] = prescribed
            u[free] = constrained_factor(mass, free, fixed, prescribed)(np.zeros(len(free)))
        events = source_steps(mass, heat, u, fixed, prescribed, dt, steps, supply, knots | temperature_knots,
                              req.get("sample_times_s", []), prescribed_at, scheme=scheme)
        natural_free = np.array(sorted(natural - set(fixed)), dtype=int)
        natural_weights = {}
        for name, edges in groups.items():
            if name in ends:
                continue
            rows, normals, lengths = end_flux_operator(mesh, edges, k)
            natural_weights[name] = (rows, thickness * lengths[:, None] * normals.mean(axis=1))
        generated = curve_integral = max_energy = max_adiabatic = 0.
        outlet = -float(storage @ u)
        start_power = float(supply(0).sum())
        history[0].update(generated_J=0., prescribed_out_J=0., energy_balance_J=0.,
                          source_right_limit_W=start_power, source_curve_integral_J=0., source_quadrature_error_J=0.)
        if laws:
            history[0]["initial_boundary_impulse_into_J"] = -outlet
    else:
        events = ((step*dt, dt, True, new, evaluation, rate, None, 0.)
                  for step, new, evaluation, rate in implicit_steps(mass, heat, dt, steps, scheme, u, fixed, prescribed))
    for time, width, committed, u, evaluation, rate, forcing, endpoint_power in events:
        residual = mass @ rate + heat @ evaluation
        source_power = 0.
        if forcing is not None:
            residual -= forcing
            source_power = float(forcing.sum())
        reaction = float(residual[fixed].sum())
        storage_rate = float(storage @ rate)
        balance = storage_rate-reaction-source_power
        flux = read_flux(u)
        row = {"time_s": time, "storage_change_J": float(storage @ u), "volume_mean_C": initial+float(storage @ u/storage.sum()),
               "storage_discrete_rate_W": storage_rate, "prescribed_reaction_into_W": reaction, "balance_W": balance,
               "endpoint_prescribed_edges": flux, "gradient_power_into_W": -sum(f["outward_power_W"] for f in flux.values()),
               "probe_temperatures_C": {name: initial+float(np.dot(weights, u[rows])) for name, (rows, weights, _) in probes.items()}}
        if weighted is not None:
            row["probe_C"] = initial+float(weighted @ u)
        if timed:
            # Each interval lies inside one affine segment. A partial sample starts at the last accepted state.
            mean_power = .5*(start_power + endpoint_power)
            curve_energy = curve_integral + width*mean_power
            energy_in = generated + width*source_power
            energy_out = outlet - width*reaction
            adiabatic = float(np.max(abs(residual[natural_free]), initial=0.))
            error = energy_in - energy_out - row["storage_change_J"]
            row.update(state="integration_endpoint" if committed else "exact_partial_step", interval_s=width,
                       source_interval_mean_W=mean_power, source_endpoint_W=endpoint_power, source_quadrature_W=source_power,
                       source_curve_integral_J=curve_energy, source_quadrature_error_J=energy_in-curve_energy,
                       generated_J=energy_in, prescribed_out_J=energy_out, energy_balance_J=error,
                       adiabatic_outward_fourier_W={name: float(np.sum(weights*u[rows]))
                                                   for name, (rows, weights) in natural_weights.items()},
                       max_adiabatic_free_residual_W=adiabatic)
            if committed:
                generated, outlet = energy_in, energy_out
                curve_integral, start_power = curve_energy, endpoint_power
            max_energy = max(max_energy, abs(error))
            max_adiabatic = max(max_adiabatic, adiabatic)
        history.append(row)
        max_free = max(max_free, float(np.max(abs(residual[free]), initial=0.)))
        max_balance = max(max_balance, abs(balance))
    result = {"source": "independent transient Tri6 finite-element solution", "scheme": scheme,
              "first_step": scheme if timed else "backward_euler",
              "step_s": dt, "steps": steps, "heat_capacity_J_K": float(storage.sum()), "boundaries": cover,
              "geometry": geometry, "probes": probe_info, "history": history,
              "max_free_residual_W": max_free, "max_step_energy_imbalance_W": max_balance}
    if timed:
        result.update(heat_sources=source_info, interior_source_knots_s=sorted(map(float, knots)),
                      source_quadrature="right_endpoint" if scheme == "backward_euler" else "trapezoidal",
                      integrated_steps=sum(r.get("state") == "integration_endpoint" for r in history),
                      max_cumulative_energy_imbalance_J=max_energy, max_adiabatic_free_residual_W=max_adiabatic)
        if laws:
            result["interior_temperature_knots_s"] = sorted(map(float, temperature_knots))
    else:
        stored_rate, count = endpoint_storage_rate(history, dt)
        result.update(endpoint_storage_derivative_W=stored_rate, endpoint_storage_difference_points=count,
                      endpoint_gradient_minus_storage_W=history[-1]["gradient_power_into_W"] - stored_rate)
    return result, mesh.ids, initial+u


if __name__ == "__main__":
    main(solve)
