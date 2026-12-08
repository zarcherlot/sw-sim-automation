import copy
import csv
import hashlib
import io
import json
from itertools import combinations, permutations
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np
from scipy.optimize import brentq

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "solidworks-static" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from steady_solid_thermal import solve
from solid_buckling import EDGES, read_tet10_tables


def csv_bytes(table, names):
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(names)
    writer.writerows(table)
    return stream.getvalue().encode("ascii")


def cube(raw=False, rotated=False):
    points, ids, cells = [], {}, []

    def node(x):
        key = tuple(x)
        if key not in ids:
            ids[key] = 10 + 3*len(points)
            points.append(key)
        return ids[key]

    for k, p in enumerate(permutations(range(3))):
        corners = np.vstack((np.zeros(3), np.eye(3)[p[0]], np.ones(3)-np.eye(3)[p[2]], np.ones(3)))
        if k % 2:
            corners = corners[[2, 1, 0, 3]]
        mids = [(corners[i]+corners[j])/2 for i,j in combinations(range(4), 2)]
        cells.append([k+1, *map(node, corners), *map(node, reversed(mids))])
    xyz = np.array(points)
    names = []
    for axis in range(3):
        for pos in (0, 1):
            name = "xyz"[axis]+str(pos)
            native = [ids[tuple(x)] for x in xyz if x[axis] == pos]
            spec = dict(id=name, native_node_ids=native, cad_area_m2=1., type="insulated")
            if name == "x0":
                spec.update(type="temperature", temperature_K=320.)
            if name == "x1":
                spec.update(type="convection", ambient_K=270., h_W_m2K=8.)
            names.append(spec)
    trans = xyz.copy()
    if rotated:
        trans = trans @ np.array([[.8,.6,0.],[-.6,.8,0.],[0.,0.,1.]]) + [7.,-9.,2.5]
    m_or_mm = "m" if raw else "mm"
    nodes = csv_bytes([[ids[tuple(x)], *(y if raw else y*1000)] for x,y in zip(xyz,trans)][::-1],
                      ["id", *[a+"_"+m_or_mm for a in "xyz"]])
    if raw:
        for row in cells:
            row.extend([.11,.12,.13,.14,1.])
    header = (["raw_"+str(j) for j in range(1,16)] if raw else ["n"+str(j) for j in range(1,11)])
    elems = csv_bytes(cells, ["id", *header])
    req = dict(conductivity_W_mK=4., faces=names, average_face="x1", cad_volume_m3=1.)
    return nodes, elems, req, dict(zip(ids.values(), xyz))


class SteadySolidThermal(unittest.TestCase):
    def test_two_prescribed_faces_on_the_same_rotated_part(self):
        nodes, elems, request, xyz = cube(rotated=True)
        tip = next(face for face in request["faces"] if face["id"] == "x1")
        tip.pop("h_W_m2K")
        tip.update(type="temperature", temperature_K=tip.pop("ambient_K"))
        report, ids, field, _, _ = solve(nodes, elems, request)
        np.testing.assert_allclose(field, [320 - 50*xyz[node][0] for node in ids], atol=1e-11, rtol=0)
        self.assertAlmostEqual(report["faces"]["x0"]["exclusive_reaction_in_W"], 200)
        self.assertAlmostEqual(report["faces"]["x1"]["exclusive_reaction_in_W"], -200)
        self.assertAlmostEqual(report["balance_in_minus_out_W"], 0)
        adjacent = next(face for face in request["faces"] if face["id"] == "y0")
        adjacent.update(type="temperature", temperature_K=295.)
        with self.assertRaisesRegex(ValueError, "Conflicting prescribed temperatures"):
            solve(nodes, elems, request)

    def test_film_can_anchor_temperature_without_a_prescribed_face(self):
        nodes, elems, request, _ = cube(raw=True)
        base = next(face for face in request["faces"] if face["id"] == "x0")
        base.update(type="insulated")
        base.pop("temperature_K")
        report, _, field, _, _ = solve(nodes, elems, request)
        np.testing.assert_allclose(field, 270., atol=1e-11, rtol=0)
        self.assertAlmostEqual(report["prescribed_reaction_in_W"], 0.)
        self.assertAlmostEqual(report["balance_in_minus_out_W"], 0.)

    def test_existing_static_table_reader_keeps_mm_ids_and_edge_order(self):
        nodes, elems, _, lookup = cube()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"nodes.csv").write_bytes(nodes)
            (root/"tet10.csv").write_bytes(elems)
            ids, xyz_mm, eids, tet, _ = read_tet10_tables(root/"nodes.csv", root/"tet10.csv")
        np.testing.assert_array_equal(ids, sorted(lookup))
        np.testing.assert_array_equal(eids, np.arange(1, 7))
        np.testing.assert_allclose(xyz_mm, [lookup[i]*1000 for i in ids])
        for j, (a, b) in enumerate(EDGES):
            np.testing.assert_allclose(xyz_mm[tet[:, 4+j]], (xyz_mm[tet[:, a]]+xyz_mm[tet[:, b]])/2)

    def test_exact_affine_solution_and_quadratic_face_weights(self):
        # Length and area are 1 in SI, conduction and terminal film are in series.
        q = 50 / (.25 + .125)
        for raw, rotated in [(False,False), (True,True)]:
            with self.subTest(raw=raw):
                nodes, elems, req, lookup = cube(raw, rotated)
                r, ids, field, tip_ids, weights = solve(nodes, elems, req)
                expected = [320 - q/4*lookup[i][0] for i in ids]
                np.testing.assert_allclose(field, expected, atol=2e-11, rtol=0)
                self.assertAlmostEqual(r["convection_out_W"], q, places=10)
                self.assertAlmostEqual(r["base_reaction_in_W"], q, places=10)
                self.assertAlmostEqual(r["area_mean_temperature_K"], 320-q/4, places=10)
                y2 = np.array([lookup[i][1]**2 for i in tip_ids])
                self.assertAlmostEqual(weights.sum(), 1., places=12)
                self.assertAlmostEqual(weights @ y2, 1/3, places=12)
                self.assertGreater(abs(y2.mean()-1/3), 1e-3)

    def test_four_side_film_base_reaction_and_tip(self):
        nodes, elems, req, _ = cube()
        req["faces"][1] = {k:v for k,v in req["faces"][1].items() if k not in ("ambient_K","h_W_m2K")}
        req["faces"][1]["type"] = "insulated"
        for f in req["faces"][2:]:
            f.update(type="convection", ambient_K=270., h_W_m2K=2.)
        r, _, _, _, _ = solve(nodes, elems, req)
        flows = [f["convection_out_W"] for f in r["faces"].values() if f["type"]=="convection"]
        self.assertEqual(len(flows),4)
        self.assertGreater(min(flows),0)
        self.assertEqual(r["faces"]["x1"]["convection_out_W"],0.)
        self.assertGreater(r["film_on_fixed_rows_W"],0.)
        self.assertAlmostEqual(r["base_conduction_rows_W"]+r["film_on_fixed_rows_W"],sum(flows),places=10)
        self.assertAlmostEqual(r["balance_in_minus_out_W"],0.,places=10)
        self.assertGreater(r["faces"]["x1"]["area_standard_deviation_K"],0.)
        # Reversing the temperature difference reverses power and retains closure.
        req["faces"][0]["temperature_K"] = 220.
        cold, *_ = solve(nodes, elems, req)
        self.assertAlmostEqual(cold["base_reaction_in_W"], -r["base_reaction_in_W"], places=10)

    def test_radiating_end_signed_exchange_and_rotated_fourier_vector(self):
        nodes, elems, req, lookup = cube(raw=True, rotated=True)
        tip = req["faces"][1]
        del tip["h_W_m2K"]
        req["sigma_W_m2_K4"] = 5.670374419e-8
        tip.update(type="radiation_to_ambient")
        for base_K, ambient_K, emissivity, view in ((650, 280, .8, .4), (240, 550, .6, .9),
                                                     (300, 300, 1, 1), (320, 0, 0, .8), (310, 600, 1, 0)):
            with self.subTest(ambient=ambient_K, view=view):
                req["faces"][0]["temperature_K"] = base_K
                tip.update(ambient_K=ambient_K, emissivity=emissivity, view_factor=view)
                factor = req["sigma_W_m2_K4"]*emissivity*view
                def residual(T):
                    return 4*(base_K-T) - factor*(T**4-ambient_K**4)
                t = brentq(residual, min(base_K,ambient_K), max(base_K,ambient_K))
                power = 4*(base_K-t)
                r, ids, field, _, _ = solve(nodes, elems, req)
                np.testing.assert_allclose(field, [base_K+(t-base_K)*lookup[i][0] for i in ids], rtol=0, atol=2e-8)
                end = r["faces"]["x1"]
                self.assertAlmostEqual(end["emission_to_ambient_W"], factor*t**4, places=6)
                self.assertAlmostEqual(end["absorption_from_ambient_W"], factor*ambient_K**4, places=6)
                self.assertAlmostEqual(end["radiation_net_out_W"], power, places=6)
                self.assertAlmostEqual(r["base_reaction_in_W"], power, places=6)
                self.assertAlmostEqual(r["balance_in_minus_out_W"], 0., places=6)
                np.testing.assert_allclose(end["area_mean_flux_global_W_m2"], power*np.array([.8,.6,0.]), atol=1e-7, rtol=0)
                self.assertAlmostEqual(end["fourier_out_W"], power, places=6)
                self.assertAlmostEqual(r["faces"]["x0"]["fourier_out_W"], -power, places=6)

    def test_nonuniform_radiation_shared_fixed_rows_and_film(self):
        nodes, elems, req, lookup = cube()
        req["faces"][0]["temperature_K"] = 650.
        sigma = req["sigma_W_m2_K4"] = 5.67e-8
        side = next(f for f in req["faces"] if f["id"] == "y0")
        side.update(type="radiation_to_ambient", ambient_K=300., emissivity=.8, view_factor=.6)
        req["faces"][1].update(ambient_K=280., h_W_m2K=12.)
        # A second environment has its own temperature, epsilon, view and face slice.
        next(f for f in req["faces"] if f["id"] == "z1").update(
            type="radiation_to_ambient", ambient_K=750., emissivity=.5, view_factor=.7)
        r, ids, field, _, _ = solve(nodes, elems, req)
        face = r["faces"]["y0"]
        self.assertGreater(face["area_standard_deviation_K"], 1.)
        self.assertGreater(face["radiation_net_out_W"], 0.)
        self.assertLess(r["faces"]["z1"]["radiation_net_out_W"], 0.)
        # Independent polynomial interpolation and higher-order integration on each
        # triangle of the unit x-z face. This bypasses the solver's nodal basis.
        xz = {i: x[[0,2]] for i, x in lookup.items() if x[1] == 0}
        pt, w = np.polynomial.legendre.leggauss(9)
        pt, w = (pt+1)/2, w/2
        u, v = np.meshgrid(pt, pt, indexing="ij")
        weight = (np.outer(w,w)*(1-u)).ravel()
        def monomials(x,z):
            return np.column_stack([np.ones_like(x),x,z,x*x,x*z,z*z])
        emitted = 0.
        for upper in (False,True):
            group = [i for i,(x,z) in xz.items() if (z >= x if upper else z <= x)]
            vertices = np.array([xz[i] for i in group])
            coeff = np.linalg.solve(monomials(*vertices.T), field[np.searchsorted(ids,group)])
            # The shared diagonal divides the square into z<=x and x<=z.
            a, b = u+(1-u)*v, (1-u)*v
            x, z = (b, a) if upper else (a, b)
            T = monomials(x.ravel(), z.ravel()) @ coeff
            emitted += weight @ T**4 * sigma*.8*.6
        self.assertAlmostEqual(face["emission_to_ambient_W"], emitted, places=7)
        self.assertGreater(abs(emitted - sigma*.8*.6*face["area_mean_K"]**4), 1.)
        self.assertGreater(abs(face["radiation_on_fixed_rows_W"]), 1.)
        self.assertAlmostEqual(r["base_conduction_rows_W"] + r["film_on_fixed_rows_W"] + r["radiation_on_fixed_rows_W"],
                               r["base_reaction_in_W"], places=6)
        self.assertAlmostEqual(r["base_reaction_in_W"], r["convection_out_W"]+r["radiation_net_out_W"], places=6)

    def test_radiation_requires_kelvin_and_physical_coefficients(self):
        nodes, elems, template, _ = cube()
        for prop, value in (("ambient_K",-1), ("emissivity",1.2), ("view_factor",-.1),
                            ("emissivity",float("nan")), ("sigma_W_m2_K4",0), ("ambient_C",20)):
            with self.subTest(prop=prop):
                req = copy.deepcopy(template)
                f = req["faces"][1]
                del f["h_W_m2K"]
                f.update(type="radiation_to_ambient", ambient_K=300., emissivity=1., view_factor=1.)
                if prop == "sigma_W_m2_K4":
                    req[prop] = value
                else:
                    f[prop] = value
                with self.assertRaises(ValueError):
                    solve(nodes, elems, req)

    def test_reject_partial_overlapping_or_unbound_faces(self):
        nodes, elems, original, _ = cube()
        for kind in ("omitted","partial","overlap","bad_area","wrong_source"):
            with self.subTest(kind=kind):
                req=copy.deepcopy(original)
                if kind=="omitted":
                    req["faces"].pop()
                if kind=="partial":
                    req["faces"][1]["native_node_ids"].pop()
                if kind=="overlap":
                    req["faces"].append(dict(req["faces"][0], id="extra"))
                if kind=="bad_area":
                    req["faces"][0]["cad_area_m2"] *= .9
                if kind=="wrong_source":
                    req["elements_sha256"]="0"*64
                with self.assertRaises(ValueError):
                    solve(nodes,elems,req)

    def test_cli_outputs_reproduce_mean_from_nodal_field(self):
        nodes, elems, req, _ = cube(raw=True)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"nodes.csv").write_bytes(nodes)
            (root/"elements.csv").write_bytes(elems)
            req["nodes_sha256"]=hashlib.sha256(nodes).hexdigest()
            (root/"request.json").write_text(json.dumps(req),encoding="utf-8")
            subprocess.run([sys.executable,"-B",str(SCRIPTS/"steady_solid_thermal.py"),"nodes.csv","elements.csv",
                            "request.json","--output","result.json","--fields","field.csv","--weights","weights.csv"],
                           cwd=root,check=True)
            r=json.loads((root/"result.json").read_bytes())
            field=np.loadtxt(root/"field.csv",delimiter=",",skiprows=1)
            weights=np.loadtxt(root/"weights.csv",delimiter=",",skiprows=1)
            ix=np.searchsorted(field[:,0],weights[:,0])
            self.assertAlmostEqual(weights[:,2]@field[ix,1],r["area_mean_temperature_K"],places=10)
            self.assertEqual(r["input_sha256"]["elements"],hashlib.sha256(elems).hexdigest())


if __name__=="__main__":
    unittest.main()
