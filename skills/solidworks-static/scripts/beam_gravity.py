"""Euler–Bernoulli cantilever cross-check for transverse self-weight, in N and mm."""
import argparse
import json
import math
from pathlib import Path

import numpy as np


def contour_properties(curves, join_mm):
    """Length and centroidal line inertia of a single, geometrically connected material midsurface trace."""
    vertices, neighbours, starts, ends = [], [], [], []
    for curve in curves:
        points = np.asarray(curve["points_mm"], dtype=float)
        ids = []
        for point in (points[0], points[-1]):
            matches = [i for i, v in enumerate(vertices) if np.linalg.norm(v - point) <= join_mm]
            if len(matches) > 1:
                raise ValueError("Ambiguous contour endpoint, refine the station or the joining tolerance")
            if matches:
                index = matches[0]
            else:
                index = len(vertices)
                vertices.append(point)
                neighbours.append([])
            ids.append(index)
        neighbours[ids[0]].append(ids[1])
        neighbours[ids[1]].append(ids[0])
        starts.extend(points[:-1])
        ends.extend(points[1:])
    if not vertices or any(len(adj) not in (1, 2) for adj in neighbours):
        raise ValueError("The midsurface trace is empty or branched")
    visited, pending = set(), [0]
    while pending:
        vertex = pending.pop()
        if vertex not in visited:
            visited.add(vertex)
            pending.extend(neighbours[vertex])
    if len(visited) != len(vertices) or sum(len(adj) == 1 for adj in neighbours) not in (0, 2):
        raise ValueError("The station has disconnected midsurface curves")
    p, q = np.asarray(starts), np.asarray(ends)
    increments = q - p
    lengths = np.linalg.norm(increments, axis=1)
    total = float(sum(lengths))
    if not math.isfinite(total) or total <= 0:
        raise ValueError("Zero or nonfinite contour length")
    midpoints = (p + q) / 2
    relative = midpoints - np.average(midpoints, axis=0, weights=lengths)
    second = (relative * lengths[:, None]).T @ relative
    second += ((increments * lengths[:, None]).T @ increments) / 12
    return total, np.trace(second) * np.eye(3) - second


def predict(data, fixed_mm, free_mm, young_mpa, density_kg_m3, gravity_m_s2,
            uniform_midsurface=False, join_mm=0.002, *, end_extension_mm=(0.0, 0.0)):
    if data["axis"] is None:
        section_normal = np.asarray(data.get("section_direction"), dtype=float)
        if section_normal.shape != (3,) or not np.isfinite(section_normal).all() or not math.isclose(
                np.linalg.norm(section_normal), 1, rel_tol=0, abs_tol=1e-10):
            raise ValueError("Section data needs a checked unit normal in model coordinates")
    else:
        section_normal = np.eye(3)["XYZ".index(data["axis"])]
    length = abs(free_mm - fixed_mm)
    direction = np.sign(free_mm - fixed_mm)
    gravity = np.asarray(gravity_m_s2, dtype=float)
    g = np.linalg.norm(gravity)
    if not all(math.isfinite(a) and a > 0 for a in (length, young_mpa, density_kg_m3, g)):
        raise ValueError("Span, elastic modulus, density and transverse gravity must be finite and positive")
    if abs(gravity @ section_normal) > g * 1e-8:
        raise ValueError("This cross-check requires purely transverse gravity")
    if data.get("length_unit") != "mm":
        raise ValueError("Section data must use millimetres")
    if uniform_midsurface:
        if data["solid_count"] != 0 or data["shell_count_including_solid_boundaries"] != 1:
            raise ValueError("Uniform midsurface mode requires one sheet with no solid bodies")
        if not math.isfinite(join_mm) or join_mm <= 0:
            raise ValueError("Endpoint joining tolerance must be positive")
    elif data["solid_count"] != 1:
        raise ValueError("A single verified solid with material sections is required")
    beam = section_normal * direction
    gravity_direction = gravity / g
    bending_direction = np.cross(beam, gravity_direction)
    tangent = bending_direction / np.linalg.norm(bending_direction)
    transverse = np.column_stack((np.cross(tangent, beam), tangent))
    bending_axis = transverse.T @ bending_direction
    records = []
    for section in data["sections"]:
        distance = (section["station_mm"] - fixed_mm) * direction
        if distance < -1e-6 or distance > length + 1e-6:
            raise ValueError("A measured section lies outside the specified cantilever span")
        if uniform_midsurface:
            area_measure, full_tensor = contour_properties(section["curves"], join_mm)
        else:
            parts = section["solid_material_sections"]
            if len(parts) != 1:
                raise ValueError("Each measured station must have one connected material section")
            area_measure = parts[0]["area_mm2"]
            full_tensor = np.asarray(parts[0]["centroidal_inertia_tensor_mm4"])
        inertia = transverse.T @ full_tensor @ transverse
        if np.min(np.linalg.eigvalsh(inertia)) <= 0 or area_measure <= 0:
            raise ValueError("Material section has a nonpositive area or inertia")
        inv_i = np.linalg.solve(inertia, bending_axis)
        flexibility = float(bending_axis @ inv_i)
        records.append((distance, area_measure, flexibility))
    records.sort()
    if len(records) < 2 or any(b[0] <= a[0] for a, b in zip(records, records[1:])):
        raise ValueError("At least two distinct verified cross-sections are required")
    stations, areas, compliance = np.asarray(records).T
    allowance = np.asarray(end_extension_mm, dtype=float)
    if allowance.shape != (2,) or not np.isfinite(allowance).all() or np.any(allowance < 0):
        raise ValueError("Specify finite nonnegative extension limits for fixed and free ends")
    missing = np.maximum([stations[0], length - stations[-1]], 0.)
    if np.any(missing > allowance + 1e-6):
        raise ValueError(f"Section stations do not cover the fixed and free ends (gaps {missing.tolist()} mm). "
                         "Measure the ends or approve explicit constant-section extensions.")

    def integrate(n):
        xi = np.linspace(0, length, n + 1)
        dx = length / n
        q = np.interp(xi, stations, areas) * (density_kg_m3 * g * 1e-9)
        inv_ei = np.interp(xi, stations, compliance) / young_mpa
        shear = 0.0
        moment = np.zeros(n + 1)
        for i in range(n - 1, -1, -1):
            moment[i] = moment[i + 1] + dx * shear + dx**2 * (q[i] / 6 + q[i + 1] / 3)
            shear += dx * (q[i] + q[i + 1]) / 2
        integrand = (length - xi) * moment * inv_ei
        delta = dx / 3 * (integrand[0] + integrand[-1] + 4 * sum(integrand[1:-1:2])
                          + 2 * sum(integrand[2:-1:2]))
        return {"deflection_along_gravity_mm": float(delta), "weight_N": float(shear),
                "root_bending_moment_Nmm": float(moment[0])}

    moderate = integrate(128)
    fine = integrate(256)
    result = {
        "model": "Euler-Bernoulli transverse bending, centroidal load, small displacement",
        "input_step_sha256": data["sha256"], "axis": data["axis"],
        "fixed_mm": fixed_mm, "free_mm": free_mm, "span_mm": length,
        "direction_basis_global": {"longitudinal": beam.tolist(), "gravity": gravity_direction.tolist(),
                                   "longitudinal_cross_gravity": bending_direction.tolist()},
        "young_mpa": young_mpa, "density_kg_m3": density_kg_m3,
        "gravity_m_s2": gravity.tolist(), "section_distances_from_fix_mm": stations.tolist(),
        "areas_mm2": areas.tolist(), "effective_inertias_mm4": (1 / compliance).tolist(),
        "interpolation": "linear area and directional bending flexibility, constant on approved end extensions",
        "end_extension_mm": {"fixed": float(missing[0]), "free": float(missing[1]),
                             "approved_limits": allowance.tolist()},
        "quadrature_128": moderate, "quadrature_256": fine,
        "quadrature_deflection_relative_change": abs(moderate["deflection_along_gravity_mm"] /
                                                    fine["deflection_along_gravity_mm"] - 1),
    }
    if uniform_midsurface:
        result["model"] = "Uniform thin midsurface, bending-only first-order limit; thickness cancels in self-weight deflection"
        result["endpoint_join_mm"] = join_mm
        result["line_lengths_mm"] = result.pop("areas_mm2")
        result["effective_line_inertias_mm3"] = result.pop("effective_inertias_mm4")
        for solution in (moderate, fine):
            solution["weight_per_thickness_N_per_mm"] = solution.pop("weight_N")
            solution["root_moment_per_thickness_Nmm_per_mm"] = solution.pop("root_bending_moment_Nmm")
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("sections", type=Path)
    ap.add_argument("output", type=Path)
    ap.add_argument("--fixed-mm", type=float, required=True)
    ap.add_argument("--free-mm", type=float, required=True)
    ap.add_argument("--young-mpa", type=float, required=True)
    ap.add_argument("--density-kg-m3", type=float, required=True)
    ap.add_argument("--gravity-m-s2", type=float, nargs=3, required=True)
    ap.add_argument("--uniform-midsurface", action="store_true",
                    help="Treat a verified single folded middle surface as a constant-thickness thin wall")
    ap.add_argument("--join-mm", type=float, default=0.002, help="Endpoint tolerance for the midsurface trace")
    ap.add_argument("--end-extension-mm", nargs=2, type=float, metavar=("FIXED", "FREE"), default=(0., 0.),
                    help="Maximum approved constant-section extension at each unmeasured end")
    args = ap.parse_args()
    data = json.loads(args.sections.read_text(encoding="utf-8-sig"))
    result = predict(data, args.fixed_mm, args.free_mm, args.young_mpa,
                     args.density_kg_m3, args.gravity_m_s2, args.uniform_midsurface, args.join_mm,
                     end_extension_mm=args.end_extension_mm)
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(result, out, indent=2, allow_nan=False)
        out.write("\n")


if __name__ == "__main__":
    main()
