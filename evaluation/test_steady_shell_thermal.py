import csv
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from numpy.polynomial import Polynomial
from scipy.optimize import brentq

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"
sys.path.insert(0, str(SCRIPTS))
from steady_shell_thermal import solve
from rectangular_point_heat import green_temperature
from thermal_conductivity import ConductivityTable, element_potential_range
from audit_shell_heat_input import audit as audit_shell_heat_input


def csv_bytes(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue().encode()


def triangle_tables(points, triangles, slots, transform):
    coords = {node_id: np.array(xy, dtype=float) for node_id, xy in points.items()}
    mids = {}
    connectivity = []
    for i, tri in enumerate(triangles):
        row = [101 + i, *tri]
        if slots == 6:
            edge_ids = []
            for j, a in enumerate(tri):
                b = tri[(j + 1) % 3]
                key = tuple(sorted((a, b)))
                if key not in mids:
                    middle_id = max(coords) + 7
                    mids[key] = middle_id
                    coords[middle_id] = (coords[a] + coords[b]) * .5
                edge_ids.append(mids[key])
            # Exercise arbitrary native midside slots.
            row.extend([edge_ids[2], edge_ids[0], edge_ids[1]])
        connectivity.append(row)
    nodes = csv_bytes(["id", "x_m", "y_m", "z_m"], ([i, *transform(p)] for i, p in coords.items()))
    elements = csv_bytes(["id", *(f"n{i}" for i in range(1, slots + 1))], connectivity)
    return nodes, elements, coords


def xyz(p):
    return [*p, 0.]


def edge(name, a, b, temperature, transform=xyz):
    return {"id": name, "ends_m": [transform(a), transform(b)], "temperature_C": temperature}


def request(boundaries, **extras):
    return dict(thickness_m=.2, conductivity_W_per_m_K=5., boundaries=boundaries, **extras)


class SteadyShellThermalTests(unittest.TestCase):
    def test_vertex_watts_and_split_film_in_both_orders(self):
        points = {10*y+x+1: (x,y) for y in range(3) for x in range(3)}
        tris = [tri for a in (1,2,11,12) for tri in ((a,a+1,a+11),(a,a+11,a+10))]
        ends = [([0,2,0],[1,2,0]),([2,2,0],[1,2,0])]
        source = {"id":"heater", "xyz_m":[1,1,0], "native_node_ids":[12], "power_W":15}
        film = {"convection_to_ambient":{"h_W_per_m2_K":3,"ambient_temperature_C":20}}
        for slots in (3,6):
            with self.subTest(slots=slots):
                n,e,coords = triangle_tables(points,tris,slots,xyz)
                segments = [{"ends_m":pair, "native_node_ids":[i for i,(x,y) in coords.items()
                             if y==2 and j<=x<=j+1]} for j,pair in enumerate(ends)]
                grouped = {"id":"roof", "segments":segments, **film}
                r = request([grouped], vertex_heat_sources=[source], rectangular_point_reference={"exclude_radius_m":0.5})
                result,ids,_,fields = solve(n,e,r)
                s = result["scenarios"]["default"]
                detail = result["vertex_heat_sources"]["heater"]
                self.assertEqual(detail["node_id"],12)
                self.assertEqual(len(detail["incident_element_ids"]),6)
                self.assertEqual(detail["nearest_other_node_m"],1. if slots==3 else .5)
                self.assertAlmostEqual(s["vertex_source_temperature_C"]["heater"],fields["default"][0][ids==12].item())
                exchange = s["convection"]["boundaries"]["roof"]
                self.assertAlmostEqual(exchange["outward_W"],15)
                self.assertAlmostEqual(sum(a["outward_W"] for a in exchange["segments"]),15)
                self.assertAlmostEqual(exchange["length_weighted_mean_temperature_C"],20+15/(3*2*.2))
                self.assertEqual(s["heat_balance"]["volumetric_source_net_W"],0)
                self.assertEqual(s["heat_balance"]["vertex_source_net_W"],15)
                self.assertLess(abs(s["heat_balance"]["generation_plus_prescribed_minus_ambient_W"]),1e-10)
                ref = s["rectangular_point_reference"]
                self.assertIsNone(ref["continuum_source_temperature"])
                self.assertAlmostEqual(ref["logarithmic_coefficient_K"],15/(2*np.pi*.2*5))
                self.assertAlmostEqual(ref["mean_top_temperature_C"],exchange["length_weighted_mean_temperature_C"])
                self.assertEqual(ref["compared_nodes"],len(ids)-1)
                separate = [dict(id=str(i),**seg,**film) for i,seg in enumerate(segments)]
                split,_,_,alt = solve(n,e,{**r,"boundaries":separate})
                np.testing.assert_allclose(alt["default"][0],fields["default"][0],rtol=0,atol=1e-10)
                for i,seg in enumerate(exchange["segments"]):
                    self.assertAlmostEqual(seg["outward_W"],split["scenarios"]["default"]["convection"]["boundaries"][str(i)]["outward_W"])

    def test_vertex_selection_and_rectangle_scope(self):
        pts = {1:(0,0),2:(1,0),3:(1,1),4:(0,1),5:(.5,.5)}
        n,e,coords = triangle_tables(pts,[(1,2,5),(2,3,5),(3,4,5),(4,1,5)],6,xyz)
        source = {"id":"point","xyz_m":xyz(pts[5]),"native_node_ids":[5],"power_W":8}
        film = {"id":"top","ends_m":[xyz(pts[3]),xyz(pts[4])],
                "convection_to_ambient":{"h_W_per_m2_K":8,"ambient_temperature_C":0}}
        r = request([film],vertex_heat_sources=[source],heat_sources=[{"id":"face","element_ids":[101],"power_W":2}])
        s = solve(n,e,r)[0]["scenarios"]["default"]["heat_balance"]
        self.assertAlmostEqual(s["total_generation_W"],10)
        self.assertAlmostEqual(s["convection_net_out_W"],10)
        self.assertAlmostEqual(s["volumetric_source_net_W"],2)
        mid = next(i for i,p in coords.items() if np.array_equal(p,[.5,0]))
        for invalid in [{"native_node_ids":[4]},{"native_node_ids":[5,4]},{"xyz_m":[.51,.5,0]},
                        {"xyz_m":[.5,0,0],"native_node_ids":[mid]},{"area_m2":1}]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                solve(n,e,{**r,"vertex_heat_sources":[{**source,**invalid}]})
        ref = {"rectangular_point_reference":{"exclude_radius_m":0.1}}
        with self.assertRaisesRegex(ValueError,"one point source"):
            solve(n,e,{**r,**ref})
        side = {**film,"ends_m":[xyz(pts[1]),xyz(pts[4])]}
        with self.assertRaisesRegex(ValueError,"entire top"):
            solve(n,e,{**r,**ref,"heat_sources":[],"boundaries":[side]})

    def test_rectangle_series_mean_and_local_singularity(self):
        w,h,kx,ky,t,p,film,ambient = 3.,2.,2.,7.,.4,11.,4.,250.
        src = np.array([1.1,.7])
        def temperature(x,y):
            return green_temperature(np.column_stack((x,y)),w,h,src,kx,ky,t,p,film,ambient,100)
        z,weights = np.polynomial.legendre.leggauss(64)
        x = w*(1+z)/2
        for y in (0.,1.4,h):
            mean = weights @ temperature(x,np.full_like(x,y))/2
            self.assertAlmostEqual(mean,ambient+p/(w*t)*(1/film+(h-max(y,src[1]))/ky),places=10)
        delta = np.array([2e-7,1e-7])
        near = temperature(src[0]+delta,np.full(2,src[1]))
        self.assertAlmostEqual(near[1]-near[0],p*np.log(2)/(2*np.pi*t*np.sqrt(kx*ky)),places=6)

    def test_affine_temperature_flux_and_projection_in_both_orders(self):
        corners = {30: (0, 0), 7: (2, 0), 100: (2, 1), 21: (0, 1), 60: (1, .5)}
        triangles = [(30, 7, 60), (100, 7, 60), (100, 21, 60), (21, 30, 60)]
        u = np.array([1., 1., 0.]) / np.sqrt(2)
        v = np.array([-1., 1., 2.]) / np.sqrt(6)

        def transform(p):
            return (np.array([5., -3., 1.]) + p[0] * u + p[1] * v).tolist()

        for slots in (3, 6):
            with self.subTest(slots=slots):
                n, e, coords = triangle_tables(corners, triangles, slots, transform)
                boundaries = [
                    edge("cold", (0, 1), (0, 0), 10, transform),
                    edge("warm", (2, 0), (2, 1), 50, transform),
                    edge("lower", (0, 0), (2, 0), None, transform),
                    edge("upper", (2, 1), (0, 1), None, transform),
                ]
                for item, x in zip(boundaries[:2], [0, 2]):
                    item["native_node_ids"] = [i for i, p in coords.items() if p[0] == x]
                r = request(boundaries, require_complete_boundary=True,
                            probes=[{"id": "middle", "xyz_m": transform([1, .5])},
                                    {"id": "inside", "xyz_m": transform([.8, .15]), "sampling": "element_shape"},
                                    {"id": "shared", "xyz_m": transform([.35, .175]), "sampling": "element_shape"}])
                result, ids, _, fields = solve(n, e, r)
                s = result["scenarios"]["default"]
                self.assertEqual(result["mesh"]["element"], f"Tri{slots}")
                self.assertAlmostEqual(result["mesh"]["area_m2"], 2)
                self.assertEqual(s["probes"]["middle"]["node_id"], 60)
                self.assertAlmostEqual(s["probes"]["middle"]["temperature_C"], 30)
                inside, shared = (s["probes"][name] for name in ("inside", "shared"))
                self.assertEqual(inside["containing_element_ids"], [101])
                self.assertEqual(shared["containing_element_ids"], [101, 104])
                self.assertEqual(shared["element_id"], 101)
                self.assertAlmostEqual(inside["temperature_C"], 26)
                self.assertAlmostEqual(shared["temperature_C"], 17)
                for sample in (inside, shared):
                    self.assertEqual(len(sample["element_node_ids"]), slots)
                    self.assertAlmostEqual(sum(sample["shape_weights"]), 1)
                    np.testing.assert_allclose(sample["xyz_m"], sample["requested_xyz_m"], atol=1e-12, rtol=0)
                np.testing.assert_allclose(fields["default"][0], [10 + 20 * coords[i][0] for i in ids], atol=1e-12, rtol=0)
                for tag, expected in (("cold", 20), ("warm", -20), ("lower", 0), ("upper", 0)):
                    self.assertAlmostEqual(s["fourier_outward_edge_flow_W"][tag], expected)
                self.assertAlmostEqual(s["heat_balance"]["supplied_W"], 20)
                self.assertLess(abs(s["heat_balance"]["prescribed_net_W"]), 1e-11)
                for name, location in (("mesh", transform([-.15, .2])),
                                       ("plane", (np.array(transform([.8, .15])) + .001 * np.cross(u, v)).tolist())):
                    with self.assertRaisesRegex(ValueError, f"outside the shell {name}"):
                        solve(n, e, {**r, "probes": [{"id": "out", "xyz_m": location, "sampling": "element_shape"}]})
                with self.assertRaisesRegex(ValueError, "uniquely located native mesh node"):
                    solve(n, e, {**r, "probes": [{"id": "off_node", "xyz_m": transform([.8, .15])}]})
                with self.assertRaisesRegex(ValueError, "edges uncovered"):
                    solve(n, e, {**r, "boundaries": boundaries[:-1]})
                boundaries[0]["native_node_ids"] = [30]
                with self.assertRaisesRegex(ValueError, "projected node coverage differ"):
                    solve(n, e, r)

    def test_explicit_corner_cases_and_shared_temperature_reactions(self):
        points = {12: (0, 0), 25: (1, 0), 36: (0, 1)}
        for slots in (3, 6):
            with self.subTest(slots=slots):
                n, e, _ = triangle_tables(points, [(12, 25, 36)], slots, xyz)
                r = request([edge("cold", (0, 0), (1, 0), 0), edge("hot", (0, 1), (0, 0), 100)])
                if slots == 6:
                    r["probes"] = [{"id": "free", "xyz_m": [.5, .5, 0.]}]
                with self.assertRaisesRegex(ValueError, "explicitly resolve.*12"):
                    solve(n, e, r)
                r["corner_cases"] = [{"id": f"corner{i}", "assignments_C": {"12": i}} for i in (0, 50, 100)]
                out, ids, _, fields = solve(n, e, r)
                self.assertEqual(set(out["conflicting_corners"]), {"12"})
                self.assertEqual(out["unlisted_natural_edge_count"], 1)
                for i in (0, 50, 100):
                    s = out["scenarios"][f"corner{i}"]
                    self.assertEqual(fields[f"corner{i}"][0][ids == 12].item(), i)
                    self.assertLess(abs(s["heat_balance"]["prescribed_net_W"]), 1e-12)
                    shared, = s["heat_balance"]["shared_boundary_node_reactions"]
                    self.assertEqual(shared["node_id"], 12)
                    if slots == 6:
                        self.assertAlmostEqual(s["probes"]["free"]["temperature_C"], 50)

    def test_disconnected_component_requires_its_own_prescribed_boundary(self):
        points = {1: (0, 0), 2: (1, 0), 3: (0, 1), 4: (2, 0), 5: (3, 0), 6: (2, 1)}
        n, e, _ = triangle_tables(points, [(1, 2, 3), (4, 5, 6)], 3, xyz)
        fixed = edge("anchor", (0, 0), (1, 0), 30.)
        with self.assertRaisesRegex(ValueError, "disconnected shell component"):
            solve(n, e, request([fixed]))
        r = request([fixed, edge("second", (2, 0), (3, 0), 30.)])
        out, _, _, fields = solve(n, e, r)
        np.testing.assert_array_equal(fields["default"][0], 30.)
        self.assertEqual(out["scenarios"]["default"]["heat_balance"]["relative_closure"], 0.)

    def test_grouped_fixed_edges_have_one_temperature_and_verified_node_union(self):
        points = {12: (0, 0), 25: (2, 0), 36: (2, 1), 44: (0, 1)}
        n, e, coords = triangle_tables(points, [(12, 25, 36), (12, 36, 44)], 6, xyz)
        endpoints = [((0, 0), (2, 0)), ((2, 1), (2, 0)), ((2, 1), (0, 1))]
        predicates = [lambda p: p[1] == 0, lambda p: p[0] == 2, lambda p: p[1] == 1]
        segments = [{"ends_m": [xyz(a), xyz(b)], "native_node_ids": [i for i, p in coords.items() if select(p)]}
                    for (a, b), select in zip(endpoints, predicates)]
        union = sorted({i for segment in segments for i in segment["native_node_ids"]})
        cold = {"id": "cold", "temperature_C": 0, "segments": segments, "native_node_ids": union}
        hot = edge("hot", (0, 1), (0, 0), 100)
        hot["native_node_ids"] = [i for i, p in coords.items() if p[0] == 0]
        r = request([cold, hot], require_complete_boundary=True,
                    corner_cases=[{"id": "half", "assignments_C": {"12": 50, "44": 50}},
                                  {"id": "mixed", "assignments_C": {"12": 0, "44": 100}}])
        out, ids, _, fields = solve(n, e, r)
        self.assertEqual(out["unlisted_natural_edge_count"], 0)
        self.assertEqual(out["boundary"]["cold"]["node_ids"], union)
        self.assertEqual(out["boundary"]["cold"]["mesh_edges"], 3)
        self.assertEqual(out["boundary"]["cold"]["length_m"], 5.)
        self.assertTrue(out["boundary"]["cold"]["native_union_node_ids_checked"])
        self.assertTrue(all(s["native_node_ids_checked"] for s in out["boundary"]["cold"]["segments"]))
        self.assertEqual(set(out["conflicting_corners"]), {"12", "44"})
        self.assertEqual(out["corner_heat_flow"]["affected_boundary_ids"], ["cold", "hot"])
        for scenario, assigned in (("half", [50., 50.]), ("mixed", [0., 100.])):
            balance = out["scenarios"][scenario]["heat_balance"]
            self.assertEqual({row["node_id"] for row in balance["shared_boundary_node_reactions"]}, {12, 44})
            self.assertLess(abs(balance["prescribed_net_W"]), 1e-10)
            self.assertEqual(fields[scenario][0][np.isin(ids, [12, 44])].tolist(), assigned)
        with self.assertRaisesRegex(ValueError, "projected node coverage differ"):
            solve(n, e, {**r, "boundaries": [{**cold, "native_node_ids": union[1:]}, hot]})
        with self.assertRaisesRegex(ValueError, "segments overlap"):
            solve(n, e, {**r, "boundaries": [{**cold, "segments": [*segments, segments[0]]}, hot]})

    def test_cli_exports_nodal_fields_and_source_digests(self):
        points = {12: (0, 0), 25: (1, 0), 36: (0, 1)}
        n, e, _ = triangle_tables(points, [(12, 25, 36)], 3, xyz)
        r = request([edge("fixed", (0, 0), (1, 0), 30)])
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            originals = {"nodes": n, "elements": e, "request": json.dumps(r).encode()}
            inputs = [folder / key for key in originals]
            for p, data in zip(inputs, originals.values()):
                p.write_bytes(data)
            report, fields = folder / "result.json", folder / "fields.csv"
            subprocess.run([sys.executable, "-B", SCRIPTS / "steady_shell_thermal.py", *inputs,
                            "--output", report, "--fields", fields], check=True, capture_output=True)
            receipt = json.loads(report.read_bytes())
            self.assertEqual(receipt["input_sha256"], {k: hashlib.sha256(d).hexdigest() for k, d in originals.items()})
            with fields.open(newline="", encoding="utf-8") as f:
                data = list(csv.DictReader(f))
            self.assertEqual([int(d["id"]) for d in data], list(points))
            self.assertEqual([float(d["default_temperature_C"]) for d in data], [30., 30., 30.])
            self.assertEqual([float(d["default_net_heat_into_shell_W"]) for d in data], [0., 0., 0.])

    def test_cli_exports_consistent_source_weights_with_cad_and_mesh_volume(self):
        points = {12: (0, 0), 25: (2, 0), 36: (0, 1)}
        for slots in (3, 6):
            with self.subTest(slots=slots), TemporaryDirectory() as folder:
                folder = Path(folder)
                n, e, coords = triangle_tables(points, [(12, 25, 36)], slots, xyz)
                segments = [{"ends_m": [xyz(points[a]), xyz(points[b])]} for a, b in ((12, 25), (25, 36), (36, 12))]
                cad_area = 1.00000005
                r = request([{"id": "fixed", "temperature_C": 0, "segments": segments}],
                            heat_sources=[{"id": "face", "element_ids": [101], "native_node_ids": list(coords),
                                           "area_m2": cad_area, "power_W": 12}])
                inputs = [folder / name for name in ("nodes.csv", "elements.csv", "request.json")]
                for file, content in zip(inputs, (n, e, json.dumps(r).encode())):
                    file.write_bytes(content)
                result, weights = folder / "result.json", folder / "weights.csv"
                subprocess.run([sys.executable, "-B", SCRIPTS / "steady_shell_thermal.py", *inputs,
                                "--output", result, "--source-weights", weights], check=True, capture_output=True)
                report = json.loads(result.read_text(encoding="utf-8"))
                heat = report["heat_sources"]["face"]
                self.assertAlmostEqual(heat["volume_m3"], .2)
                self.assertEqual(heat["cad_area_m2"], cad_area)
                self.assertAlmostEqual(heat["cad_equivalent_volumetric_power_W_per_m3"], 12 / (.2 * cad_area))
                self.assertAlmostEqual(heat["volumetric_power_W_per_m3"], 60)
                self.assertAlmostEqual(heat["assembled_power_W"], 12)
                with weights.open(newline="", encoding="utf-8") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual([int(row["shape_index"]) for row in rows], list(range(1, slots + 1)))
                self.assertEqual({int(row["node_id"]) for row in rows}, set(coords))
                self.assertEqual({row["element_id"] for row in rows}, {"101"})
                integrated = [float(row["integral_N_dV_m3"]) for row in rows]
                if slots == 6:
                    self.assertEqual(integrated[:3], [0., 0., 0.])
                np.testing.assert_allclose(integrated[-3:], [.2/3]*3, atol=1e-14, rtol=0)
                self.assertAlmostEqual(sum(float(row["consistent_heat_W"]) for row in rows), 12)
                balance = report["scenarios"]["default"]["heat_balance"]
                self.assertAlmostEqual(balance["prescribed_net_W"], -12)
                self.assertAlmostEqual(balance["generation_plus_prescribed_minus_ambient_W"], 0)

    def test_radiation_recovers_analytic_strip_and_signed_exchange(self):
        corners = {10: (0, 0), 20: (2, 0), 30: (2, 1), 40: (0, 1)}
        triangles = [(10, 20, 30), (10, 30, 40)]
        sigma = 5.67e-8
        eps = .8
        for slots in (3, 6):
            for unit, hot_K, ambient_K in (("K", 500., 300.), ("C", 300., 500.)):
                with self.subTest(slots=slots, unit=unit):
                    n, e, coords = triangle_tables(corners, triangles, slots, xyz)
                    shift = 273.15 if unit == "C" else 0.
                    radiating = {"id": "radiating", "ends_m": [[2, 0, 0], [2, 1, 0]],
                                 "native_node_ids": [i for i, p in coords.items() if p[0] == 2],
                                 "radiation_to_ambient": {"ambient_temperature_K": ambient_K, "emissivity": eps,
                                                          "sigma_W_per_m2_K4": sigma, "view_factor": 1}}
                    boundaries = [{"id": "fixed", "ends_m": [[0, 0, 0], [0, 1, 0]],
                                   f"temperature_{unit}": hot_K - shift}, radiating]
                    r = request(boundaries, temperature_unit=unit, probes=[{"id": "end", "xyz_m": [2, 0, 0]}])

                    def scalar_residual(temperature_K):
                        return 5 / 2 * (hot_K - temperature_K) - eps * sigma * (temperature_K**4 - ambient_K**4)

                    end = brentq(scalar_residual, min(hot_K, ambient_K), max(hot_K, ambient_K))
                    power = (.2 * 1.) * eps * sigma * (end**4 - ambient_K**4)
                    out, ids, _, fields = solve(n, e, r)
                    scenario = out["scenarios"]["default"]
                    edge_report = scenario["radiation"]["boundaries"]["radiating"]
                    balance = scenario["heat_balance"]
                    self.assertEqual(out["temperature_unit"], unit)
                    self.assertTrue(out["boundary"]["radiating"]["native_node_ids_checked"])
                    self.assertAlmostEqual(scenario["probes"]["end"][f"temperature_{unit}"], end - shift, places=8)
                    np.testing.assert_allclose(fields["default"][0],
                                               [hot_K + (end - hot_K) * coords[i][0] / 2 - shift for i in ids],
                                               atol=1e-8, rtol=0)
                    self.assertAlmostEqual(edge_report["radiating_area_m2"], .2)
                    self.assertAlmostEqual(edge_report["outward_W"], power, places=8)
                    self.assertAlmostEqual(edge_report["length_weighted_mean_temperature_K"], end, places=8)
                    self.assertAlmostEqual(scenario["fourier_outward_edge_flow_W"]["radiating"], power, places=8)
                    self.assertAlmostEqual(balance["prescribed_net_W"], power, places=8)
                    self.assertLess(balance["relative_closure"], 1e-10)

    def test_nonuniform_tri6_radiation_integrates_quartic_temperature_along_edge(self):
        points = {1: (0, 0), 2: (2, 0), 3: (2, 1), 4: (0, 1)}
        n, e, coordinates = triangle_tables(points, [(1, 2, 3), (1, 3, 4)], 6, xyz)
        r = request([
            {"id": "hot", "ends_m": [[0, 0, 0], [2, 0, 0]], "temperature_K": 780},
            {"id": "warm", "ends_m": [[0, 1, 0], [2, 1, 0]], "temperature_K": 400},
            {"id": "radiating", "ends_m": [[2, 0, 0], [2, 1, 0]],
             "radiation_to_ambient": {"ambient_temperature_K": 300, "emissivity": .65, "sigma_W_per_m2_K4": 5.67e-8}},
        ], temperature_unit="K")
        out, ids, _, fields = solve(n, e, r)
        end_samples = sorted((coordinates[i][1], t) for i, t in zip(ids, fields["default"][0]) if coordinates[i][0] == 2)
        a, middle, b = [temperature for _, temperature in end_samples]
        self.assertGreater(abs(middle - (a + b) / 2), 1)
        edge_temperature = Polynomial([a, 4 * middle - b - 3 * a, 2 * (a + b - 2 * middle)])
        integral = (edge_temperature**4).integ()
        expected = .2 * .65 * 5.67e-8 * (integral(1.) - integral(0.) - 300**4)
        scenario = out["scenarios"]["default"]
        self.assertAlmostEqual(scenario["radiation"]["boundaries"]["radiating"]["outward_W"], expected, places=9)
        self.assertAlmostEqual(scenario["heat_balance"]["prescribed_net_W"], expected, places=8)

    def test_radiation_rejects_unsupported_view_factor_or_temperature_units(self):
        points = {1: (0, 0), 2: (1, 0), 3: (0, 1)}
        n, e, _ = triangle_tables(points, [(1, 2, 3)], 3, xyz)
        ambient = {"ambient_temperature_K": 300, "emissivity": .8, "sigma_W_per_m2_K4": 5.67e-8}
        hot = edge("fixed", (0, 0), (0, 1), 250)
        radiating = {"id": "radiating", "ends_m": [[1, 0, 0], [0, 1, 0]]}
        for invalid in ({"ambient_temperature_K": -10}, {"view_factor": .8}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "nonnegative ambient kelvin"):
                solve(n, e, request([hot, {**radiating, "radiation_to_ambient": {**ambient, **invalid}}]))
        with self.assertRaisesRegex(ValueError, "same edge cannot prescribe"):
            solve(n, e, request([hot, {**radiating, "temperature_C": 50, "radiation_to_ambient": ambient}]))
        with self.assertRaisesRegex(ValueError, "consistent units"):
            solve(n, e, request([hot, {**radiating, "radiation_to_ambient": ambient}], temperature_unit="K"))

    def test_orthotropic_strip_with_two_robin_edges_in_both_orders(self):
        corners = {10: (0, 0), 20: (2, 0), 30: (2, 1), 40: (0, 1)}
        triangles = [(10, 30, 40), (10, 20, 30)]
        u = np.array([1., 1., 0.]) / np.sqrt(2)
        v = np.array([-1., 1., 2.]) / np.sqrt(6)

        def transform(p):
            return (np.array([5., -3., 1.]) + p[0] * u + p[1] * v).tolist()

        flux = (70 - 20) / (1 / 3 + 2 / 8 + 1 / 4)

        def exact(x):
            return 20 + flux / 3 + x * flux / 8

        for slots in (3, 6):
            with self.subTest(slots=slots):
                nodes, elements, coords = triangle_tables(corners, triangles, slots, transform)
                boundaries = [
                    {"id": "cold", "ends_m": [transform([0, 0]), transform([0, 1])],
                     "native_node_ids": [i for i, p in coords.items() if p[0] == 0],
                     "convection_to_ambient": {"h_W_per_m2_K": 3, "ambient_temperature_C": 20}},
                    {"id": "warm", "ends_m": [transform([2, 0]), transform([2, 1])],
                     "convection_to_ambient": {"h_W_per_m2_K": 4, "ambient_temperature_C": 70}},
                    edge("bottom", (0, 0), (2, 0), None, transform),
                ]
                r = {"thickness_m": .2,
                     "orthotropic_conductivity": {"principal_W_per_m_K": [8, 31], "axes_global": [u.tolist(), v.tolist()]},
                     "boundaries": boundaries,
                     "probes": [{"id": "edge", "boundary_id": "bottom", "xyz_m": transform([.37, 0])}]}
                out, ids, _, fields = solve(nodes, elements, r)
                scenario = out["scenarios"]["default"]
                tensor = out["material"]["sheet_conductance_tensor_W_per_K"]
                self.assertGreater(abs(tensor[0][1]), 0.5)
                np.testing.assert_allclose(fields["default"][0], [exact(coords[i][0]) for i in ids], atol=1e-11, rtol=0)
                probe = scenario["probes"]["edge"]
                self.assertEqual(probe["sampling"], "edge_shape")
                np.testing.assert_allclose(probe["xyz_m"], transform([.37, 0]), atol=1e-13, rtol=0)
                self.assertAlmostEqual(probe["temperature_C"], exact(.37))
                convecting = scenario["convection"]["boundaries"]
                self.assertAlmostEqual(convecting["cold"]["convecting_area_m2"], .2)
                self.assertAlmostEqual(convecting["cold"]["outward_W"], .2 * flux)
                self.assertAlmostEqual(convecting["warm"]["outward_W"], -.2 * flux)
                self.assertAlmostEqual(scenario["fourier_outward_edge_flow_W"]["cold"], .2 * flux)
                self.assertLess(scenario["heat_balance"]["relative_closure"], 1e-12)

                normal = np.cross(u, v)
                invalid = {**r, "orthotropic_conductivity": {"principal_W_per_m_K": [8, 31],
                                                           "axes_global": [u.tolist(), normal.tolist()]}}
                with self.assertRaisesRegex(ValueError, "lie in the shell plane"):
                    solve(nodes, elements, invalid)
                with self.assertRaisesRegex(ValueError, "one geometrically matched segment"):
                    solve(nodes, elements, {**r, "probes": [{"id": "off", "boundary_id": "bottom",
                                                           "xyz_m": transform([.37, .2])}]})

    def test_split_face_power_and_quadratic_probe(self):
        corners = {1: (0, 0), 2: (1, 0), 3: (3, 0), 4: (0, 1), 5: (1, 1), 6: (3, 1)}
        triangles = [(1, 2, 5), (1, 5, 4), (2, 3, 6), (2, 6, 5)]
        for slots in (3, 6):
            with self.subTest(slots=slots):
                n, e, coords = triangle_tables(corners, triangles, slots, xyz)
                r = request([
                    {"id": "end", "ends_m": [[3, 0, 0], [3, 1, 0]],
                     "convection_to_ambient": {"h_W_per_m2_K": 12, "ambient_temperature_K": 283.15}},
                    {"id": "bottom", "ends_m": [[0, 0, 0], [3, 0, 0]], "temperature_K": None},
                ], temperature_unit="K", heat_sources=[
                    {"id": "small", "element_ids": [101, 102], "area_m2": 1, "power_W": 20,
                     "native_node_ids": [i for i, p in coords.items() if p[0] <= 1]},
                    {"id": "large", "element_ids": [103, 104], "area_m2": 2, "volumetric_power_W_per_m3": 50,
                     "native_node_ids": [i for i, p in coords.items() if p[0] >= 1]},
                ], probes=[{"id": "between", "boundary_id": "bottom", "xyz_m": [2.3, 0, 0]},
                           {"id": "seam", "boundary_id": "bottom", "xyz_m": [1, 0, 0]}])
                out, ids, _, fields = solve(n, e, r)
                scenario = out["scenarios"]["default"]
                balance = scenario["heat_balance"]
                self.assertAlmostEqual(out["heat_sources"]["small"]["volume_m3"], .2)
                self.assertAlmostEqual(out["heat_sources"]["small"]["volumetric_power_W_per_m3"], 100)
                self.assertAlmostEqual(out["heat_sources"]["large"]["power_W"], 20)
                self.assertAlmostEqual(balance["volumetric_source_net_W"], 40)
                self.assertAlmostEqual(balance["convection_net_out_W"], 40)
                self.assertLess(abs(balance["generation_plus_prescribed_minus_ambient_W"]), 1e-10)
                self.assertEqual(scenario["probes"]["seam"]["node_id"], 2)
                if slots == 6:
                    def exact(x):
                        # Integral from x to the convecting end of the exact 1-D outward flux / k.
                        drop = 100 * (3 - max(x, 1)) + 25 * (4 - (max(x, 1) - 1)**2)
                        return 283.15 + 200 / 12 + (drop + 50 * max(0, 1 - x*x)) / 5
                    np.testing.assert_allclose(fields["default"][0], [exact(coords[i][0]) for i in ids], atol=1e-10, rtol=0)
                    self.assertAlmostEqual(scenario["probes"]["between"]["temperature_K"], exact(2.3))
                r["heat_sources"][1]["element_ids"] = [102, 103, 104]
                with self.assertRaisesRegex(ValueError, "non-overlapping mesh element"):
                    solve(n, e, r)

    def test_oriented_edge_distance_and_consistent_film_at_a_fixed_corner(self):
        corners = {1: (0, 0), 2: (2, 0), 3: (2, 1), 4: (0, 1)}
        transform = lambda p: [2.5, -1 + p[1], .4 + p[0]]
        for slots in (3, 6):
            with self.subTest(slots=slots):
                n, e, coords = triangle_tables(corners, [(1, 3, 2), (1, 4, 3)], slots, transform)
                boundaries = [edge("base", (0, 0), (2, 0), 80, transform)]
                for name, start, end, h, ambient in (("side", (2, 1), (2, 0), 3, 20),
                                                      ("cap", (0, 1), (2, 1), 7, 30)):
                    boundaries.append({"id": name, "ends_m": [transform(start), transform(end)],
                                       "convection_to_ambient": {"h_W_per_m2_K": h, "ambient_temperature_C": ambient}})
                probe = {"id": "station", "boundary_id": "side", "distance_from_start_m": .7}
                r = request(boundaries, probes=[probe, {**probe, "id": "corner", "distance_from_start_m": 1.}])
                out, ids, _, fields = solve(n, e, r)
                t, reactions = (dict(zip(ids, column)) for column in fields["default"])
                scenario = out["scenarios"]["default"]
                at = scenario["probes"]["station"]
                np.testing.assert_allclose(at["requested_xyz_m"], transform((2, .3)), atol=1e-14)
                self.assertEqual(at["cad_ends_m"], boundaries[1]["ends_m"])
                probe_values = [t[i] for i in at["segment_node_ids"]]
                self.assertAlmostEqual(np.dot(at["shape_weights"], probe_values), at["temperature_C"])
                # Independent interpolation from physical y, exercising a reversed CAD edge.
                side_nodes = sorted((p[1], t[i], i) for i, p in coords.items() if p[0] == 2)
                y, values, side_ids = map(np.array, zip(*side_nodes))
                basis = [np.prod(.3 - np.delete(y, i)) / np.prod(y[i] - np.delete(y, i)) for i in range(len(y))]
                self.assertAlmostEqual(np.dot(basis, values), at["temperature_C"])
                self.assertEqual(scenario["probes"]["corner"]["node_id"], 2)
                films = scenario["convection"]["boundaries"]
                row, = films["side"]["prescribed_node_rows"]
                self.assertEqual(row["node_id"], 2)
                self.assertEqual(films["cap"]["prescribed_node_rows"], [])
                self.assertEqual(row["prescribed_boundaries"], ["base"])
                htL = 3 * .2
                # Ordered by height: bottom endpoint, optional midpoint, top endpoint.
                expected = htL * (np.array([2, 1])/6 if slots == 3 else np.array([4, 2, -1])/30)
                coeffs = dict(zip(row["coupled_node_ids"], row["robin_row_W_per_K"]))
                np.testing.assert_allclose([coeffs[i] for i in side_ids], expected, atol=1e-15)
                self.assertAlmostEqual(row["integral_N_dA_m2"], .2/(2 if slots == 3 else 6))
                self.assertAlmostEqual(row["ambient_load_W"], sum(expected)*20)
                self.assertAlmostEqual(row["convection_outward_W"], expected @ (values-20))
                self.assertAlmostEqual(row["total_prescribed_reaction_W"], reactions[2])
                balance = scenario["heat_balance"]
                self.assertAlmostEqual(balance["convection_on_prescribed_nodes_W"], row["convection_outward_W"])
                self.assertAlmostEqual(balance["prescribed_net_W"], films["side"]["outward_W"] + films["cap"]["outward_W"])
                self.assertAlmostEqual(balance["prescribed_reaction_excluding_convection_W"] + row["convection_outward_W"],
                                       balance["prescribed_net_W"])
                for invalid in ({**probe, "distance_from_start_m": 1.1}, {**probe, "xyz_m": transform((2, .3))}):
                    with self.assertRaisesRegex(ValueError, "distance"):
                        solve(n, e, {**r, "probes": [invalid]})

    def test_explicit_edge_trace_near_and_at_a_shared_vertex(self):
        points = {1: (0, 0), 2: (1, 0), 3: (2, 0), 4: (0, 1), 5: (1, 1), 6: (2, 1)}
        n, e, _ = triangle_tables(points, [(1, 2, 5), (1, 5, 4), (2, 3, 6), (2, 6, 5)], 6, xyz)
        r = request([edge("left", (0, 0), (0, 1), 10), edge("right", (2, 0), (2, 1), 50),
                     edge("base", (0, 0), (2, 0), None)])
        d = 1 + 5e-8
        probe = {"boundary_id": "base", "distance_from_start_m": d}
        r["probes"] = [{"id": "node", **probe}, {"id": "trace", **probe, "sampling": "edge_shape"},
                       {"id": "shared", **probe, "distance_from_start_m": 1, "sampling": "edge_shape"}]
        out, _, _, _ = solve(n, e, r)
        samples = out["scenarios"]["default"]["probes"]
        self.assertEqual(samples["node"]["node_id"], 2)
        self.assertAlmostEqual(samples["node"]["distance_to_requested_m"], d-1)
        self.assertAlmostEqual(samples["trace"]["temperature_C"], 10 + 20*d, places=11)
        self.assertAlmostEqual(samples["shared"]["temperature_C"], 30)

    def test_robin_and_radiation_share_an_edge(self):
        points = {1: (0, 0), 2: (2, 0), 3: (2, 1), 4: (0, 1)}
        n, e, _ = triangle_tables(points, [(1, 2, 3), (1, 3, 4)], 6, xyz)
        sigma, emissivity, film = 5.67e-8, .8, 12
        r = request([
            {"id": "warm", "ends_m": [[0, 0, 0], [0, 1, 0]], "temperature_K": 600},
            {"id": "end", "ends_m": [[2, 0, 0], [2, 1, 0]],
             "convection_to_ambient": {"h_W_per_m2_K": film, "ambient_temperature_K": 300},
             "radiation_to_ambient": {"ambient_temperature_K": 300, "emissivity": emissivity, "sigma_W_per_m2_K4": sigma}},
        ], temperature_unit="K", probes=[{"id": "end", "xyz_m": [2, 0, 0]}])

        def outflow(t):
            return film * (t - 300) + emissivity * sigma * (t**4 - 300**4)

        exact = brentq(lambda t: 5 / 2 * (600 - t) - outflow(t), 300, 600)
        out, _, _, _ = solve(n, e, r)
        scenario = out["scenarios"]["default"]
        self.assertAlmostEqual(scenario["probes"]["end"]["temperature_K"], exact, places=9)
        balance = scenario["heat_balance"]
        self.assertAlmostEqual(balance["prescribed_net_W"], .2 * outflow(exact), places=8)
        self.assertAlmostEqual(balance["convection_net_out_W"], .2 * film * (exact - 300), places=8)
        self.assertLess(abs(balance["generation_plus_prescribed_minus_ambient_W"]), 1e-9)


class KirchhoffShellTests(unittest.TestCase):
    def test_deck_powers_match_native_slots_and_face_partition(self):
        points = {1:(0,0), 2:(1,0), 3:(1,1), 4:(0,1)}
        nodes, elements, coords = triangle_tables(points, [(1,2,3),(1,3,4)], 6, xyz)
        parsed = list(csv.reader(io.StringIO(elements.decode())))[1:]
        lines = ["C* Units = 0", "C* pièce"]
        lines.extend(f"ND, {i}, {x} {y} 0" for i,(x,y) in coords.items())
        lines.extend(f"EL, {row[0]}, RG 1, 6 {' '.join(row[1:])}" for row in parsed)
        lines.extend(["A_THERMAL, S","HXEL, 101, 8 5, 101 1","HXEL, 102, 12 5, 102 1"])
        req = {"thickness_m":.2, "heat_sources":[{"id":"A","power_W":4,"element_ids":[101]},
                                                  {"id":"B","power_W":6,"element_ids":[102]}]}
        deck = "\n".join(lines).encode("latin-1")
        audit = audit_shell_heat_input(nodes,elements,deck,req)
        self.assertAlmostEqual(audit["deck_total_W"],10)
        self.assertAlmostEqual(audit["faces"]["A"]["deck_average_generation_W_per_m3"],40)
        self.assertAlmostEqual(audit["faces"]["B"]["deck_minus_request_W"],0)
        with self.assertRaisesRegex(ValueError,"cover exactly"):
            audit_shell_heat_input(nodes,elements,"\n".join(lines[:-1]).encode("latin-1"),req)
        with self.assertRaisesRegex(ValueError,"one constant"):
            audit_shell_heat_input(nodes,elements,deck+b"\nHXEL, 102, 12 5, 102 1",req)

    def test_piecewise_inverse_probe_and_heat_reaction(self):
        points = {1: (0, 0), 2: (2, 0), 3: (2, 1), 4: (0, 1)}
        nodes, elements, _ = triangle_tables(points, [(1, 2, 3), (1, 3, 4)], 6, xyz)
        table = {"temperature_unit": "C", "points": [[0, 2], [10, 6], [20, 6], [30, 4]]}
        for unit, shift in (("C", 0.), ("K", 273.15)):
            with self.subTest(unit=unit):
                r = {"temperature_unit": unit, "thickness_m": .2, "conductivity_table": table,
                     "heat_sources": [{"id":"sheet", "element_ids":[101,102], "volumetric_power_W_per_m3":60}],
                     "boundaries": [{"id":"fixed", "ends_m":[[2,0,0],[2,1,0]], "temperature_"+unit:shift}],
                     "probes":[{"id":"inside", "sampling":"element_shape", "xyz_m":[1.5,.35,0]},
                               {"id":"end", "xyz_m":[0,0,0]}]}
                report, _, _, _ = solve(nodes, elements, r)
                result = report["scenarios"]["default"]
                # U(x)=30(4-x^2). Constant k on [10,20] and descending k above 20.
                self.assertAlmostEqual(result["probes"]["inside"]["temperature_"+unit], shift+10+(52.5-40)/6.)
                end_dt = brentq(lambda dt: 6*dt-.1*dt**2-20, 0, 10)
                self.assertAlmostEqual(result["probes"]["end"]["temperature_"+unit], shift+20+end_dt)
                self.assertAlmostEqual(result["probes"]["inside"]["potential_above_base_W_per_m"],52.5)
                self.assertAlmostEqual(result["heat_balance"]["prescribed_net_W"],-24.)
                with self.assertRaisesRegex(ValueError,"outside"):
                    solve(nodes, elements, {**r, "heat_sources":[{"id":"high","element_ids":[101,102],"power_W":100}]})
                film = {"id":"film","ends_m":[[0,0,0],[0,1,0]],
                        "convection_to_ambient":{"h_W_per_m2_K":2,"ambient_temperature_"+unit:shift}}
                solved, _, _, _ = solve(nodes,elements,{**r, "boundaries":r["boundaries"]+[film]})
                actual = solved["scenarios"]["default"]
                curve = ConductivityTable(table, unit)
                wall = brentq(lambda t: curve.potential(t+shift)/2 + 2*t - 60, 0, 30)
                self.assertAlmostEqual(actual["probes"]["end"]["temperature_"+unit], wall+shift, places=8)
                balance = actual["heat_balance"]
                self.assertAlmostEqual(balance["convection_net_out_W"], .2*2*wall, places=8)
                self.assertLess(abs(balance["generation_plus_prescribed_minus_ambient_W"]), 1e-9)

    def test_temperature_dependent_conductivity_and_radiation(self):
        points = {1: (0, 0), 2: (2, 0), 3: (2, 1), 4: (0, 1)}
        nodes, elements, _ = triangle_tables(points, [(1,2,3),(1,3,4)], 6, xyz)
        table = {"temperature_unit": "K", "points": [[250,2],[500,7]]}
        curve = ConductivityTable(table,"K")
        sigma = 5.670374419e-8
        req = {"temperature_unit":"K", "thickness_m":.2, "conductivity_table":table,
               "boundaries":[{"id":"hot","ends_m":[[0,0,0],[0,1,0]],"temperature_K":400},
                             {"id":"radiating","ends_m":[[2,0,0],[2,1,0]],
                              "radiation_to_ambient":{"emissivity":.6,"sigma_W_per_m2_K4":sigma,"ambient_temperature_K":275}}],
               "probes":[{"id":"end","xyz_m":[2,0,0]}]}
        report, _, _, _ = solve(nodes,elements,req)
        result = report["scenarios"]["default"]
        def radiation(t):
            return .6*sigma*(t**4-275**4)
        exact = brentq(lambda t: (curve.potential(400)-curve.potential(t))/2-radiation(t),275,400)
        self.assertAlmostEqual(result["probes"]["end"]["temperature_K"],exact,places=7)
        self.assertAlmostEqual(result["heat_balance"]["radiation_net_out_W"],.2*radiation(exact),places=7)
        self.assertLess(abs(result["heat_balance"]["prescribed_minus_radiation_W"]),1e-9)

    def test_curve_knots_domain_and_off_node_extrema(self):
        curve = ConductivityTable({"temperature_unit":"K", "points":[[273.15,4],[283.15,2],[303.15,2]]},"C")
        np.testing.assert_allclose(curve.potential([0,10,30]), [0,30,70], atol=1e-12)
        np.testing.assert_allclose(curve.temperature([0,30,70]), [0,10,30], atol=1e-12)
        for points in ([[0,2],[10,0]], [[0,2],[0,4]], [[0,2],[10,float("nan")]]):
            with self.assertRaises(ValueError):
                ConductivityTable({"temperature_unit":"C","points":points},"C")
        rs = np.array([[0,0],[1,0],[0,1],[.5,0],[.5,.5],[0,.5]])
        conn = np.arange(6).reshape(1,6)
        for peak in (np.array([.25,.25]), np.array([.25,0])):
            values = 1-np.sum((rs-peak)**2,axis=1)
            self.assertLess(max(values),1)
            self.assertAlmostEqual(element_potential_range(values,conn)[1],1.)
            self.assertAlmostEqual(element_potential_range(-values,conn)[0],-1.)
