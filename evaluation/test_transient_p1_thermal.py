import csv
import io
from itertools import permutations
from pathlib import Path
import sys
import unittest

import numpy as np
from scipy.optimize import brentq

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"
sys.path.insert(0, str(SCRIPTS))
from transient_p1_thermal import solve


def csv_bytes(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header.split(","))
    writer.writerows(rows)
    return buf.getvalue().encode("ascii")


def tables(points, cells):
    # Rotate the physical plane out of all coordinate planes, translate it and shuffle native rows/slot winding.
    rotation = np.array([[.36, .48, -.8], [-.8, .6, 0.], [.48, .64, .6]])
    x = np.asarray(points)
    xyz = np.pad(x, ((0, 0), (0, 3-x.shape[1]))) @ rotation.T + [1.3, -2.1, 3.7]
    ids = 10 + 7*np.arange(len(x))
    rows = []
    for i, c in enumerate(cells):
        nodes = ids[c].copy()
        if i % 2 == 0:
            nodes[[0, 1]] = nodes[[1, 0]]
        rows.append([100+3*i, *nodes])
    n = csv_bytes("id,x_m,y_m,z_m", reversed([[i, *p] for i, p in zip(ids, xyz)]))
    e = csv_bytes("id,"+",".join(f"n{i+1}" for i in range(len(cells[0]))), reversed(rows))
    return n, e, ids


def slab(dim, intervals):
    length, width, depth = .08, .025, .018
    shape = (intervals+1, 2) if dim == 2 else (intervals+1, 2, 2)
    ijk = np.array(list(np.ndindex(shape)))
    coords = ijk * np.array([length/intervals, width, depth][:dim])
    def index(v):
        return np.ravel_multi_index(tuple(v), shape)
    cells = []
    for i in range(intervals):
        for order in permutations(range(dim)):
            v = np.zeros(dim, dtype=int)
            v[0] = i
            cell = [index(v)]
            for axis in order:
                v[axis] += 1
                cell.append(index(v))
            cells.append(cell)
    ns, es, ids = tables(coords, cells)

    def section(i):
        if dim == 2:
            return [[int(ids[index((i,j))]) for j in (0, 1)]]
        a,b,c,d = [int(ids[index((i,j,k))]) for j,k in ((0,0),(1,0),(1,1),(0,1))]
        return [[a,b,c], [a,c,d]]

    request = dict(initial_C=20., ambient_C=80., conductivity_W_mK=8., density_kg_m3=1000.,
                   specific_heat_J_kgK=800., h_W_m2K=200., film_facets=section(intervals),
                   scheme="crank_nicolson", steps=256, step_s=.625)
    if dim == 2:
        request["thickness_m"] = depth
    section_nodes, counts = np.unique(section(intervals//2), return_counts=True)
    weights = csv_bytes("native_node_id,normalized_weight", zip(section_nodes, counts/counts.sum()))
    return ns, es, request, weights


def slab_reference():
    # Insulation at x=0, convection at x=L. Bi=hL/k=2, Fo=k*t/(rho*cp*L^2)=1/4.
    roots = [brentq(lambda z: z*np.sin(z)-2*np.cos(z), n*np.pi, (n+.5)*np.pi) for n in range(24)]
    z = np.array(roots)
    amplitudes = 4*np.sin(z)/(2*z+np.sin(2*z)) * np.exp(-.25*z*z)
    return {"probe_C": float(80-60*amplitudes @ np.cos(z/2)),
            "volume_mean_C": float(80-60*amplitudes @ (np.sin(z)/z))}


def slab_result(dim, intervals):
    nodes, elements, req, weights = slab(dim, intervals)
    result, _, _ = solve(nodes, elements, req, weights)
    return result


class TransientP1ThermalTests(unittest.TestCase):
    def test_single_simplex_against_dense_galerkin_matrices(self):
        for dim in (2, 3):
            lengths = np.array([.91,.57,.36][:dim])
            points = np.vstack((np.zeros(dim), np.diag(lengths)))
            n, e, ids = tables(points, [list(range(dim+1))])
            thickness = .07 if dim == 2 else 1.
            volume = np.prod(lengths) / (2 if dim == 2 else 6) * thickness
            area = volume * dim * np.linalg.norm(1/lengths)
            grad = np.vstack((-1/lengths, np.diag(1/lengths)))
            k = 3.1 * volume * (grad @ grad.T)
            # Integrals of linear shape products on a triangle/tetrahedron and its opposite side.
            m = 1150 * 820 * volume * (1+np.eye(dim+1)) / (12 if dim==2 else 20)
            f = np.zeros_like(k)
            f[1:,1:] = 11.9 * area * (1+np.eye(dim)) / (6 if dim==2 else 12)
            for method,theta in (("backward_euler",1.),("crank_nicolson",.5)):
                with self.subTest(dimension=dim, scheme=method):
                    req = dict(conductivity_W_mK=3.1, density_kg_m3=1150., specific_heat_J_kgK=820.,
                               initial_C=10., ambient_C=73., h_W_m2K=11.9, film_facets=[ids[1:].tolist()],
                               steps=11, step_s=300., scheme=method)
                    if dim==2:
                        req["thickness_m"]=thickness
                    u = np.full(dim+1,-63.)
                    for _ in range(req["steps"]):
                        u = np.linalg.solve(m+theta*300*(k+f), (m-(1-theta)*300*(k+f)) @ u)
                    res, returned, field = solve(n,e,req)
                    np.testing.assert_array_equal(returned,ids)
                    np.testing.assert_allclose(field,73+u,rtol=0,atol=2e-11)
                    self.assertGreater(np.ptp(field[1:]),.01)
                    self.assertLess(res["history"][-1]["integrated_convection_out_J"],0)
                    self.assertAlmostEqual(res["geometry"]["film_area_m2"],area,places=13)
                    self.assertAlmostEqual(res["heat_capacity_J_K"],m.sum(),places=8)
                    self.assertLess(res["max_cumulative_energy_imbalance_J"],1e-7)

    def test_rotated_flat_slab_against_continuum_eigenfunction_series(self):
        exact=slab_reference()
        for dim in (2,3):
            with self.subTest(dimension=dim):
                coarse=slab_result(dim,12)["history"][-1]
                fine=slab_result(dim,24)
                endpoint=fine["history"][-1]
                self.assertEqual(endpoint["time_s"],160)
                for key in ("probe_C","volume_mean_C"):
                    error=abs(endpoint[key]-exact[key])
                    self.assertLess(error,.025)
                    self.assertLess(error,abs(coarse[key]-exact[key]))
                self.assertAlmostEqual(fine["geometry"]["film_area_m2"],.025*.018,places=13)
                self.assertAlmostEqual(fine["geometry"]["material_volume_m3"],.08*.025*.018,places=13)
                self.assertLess(fine["max_cumulative_energy_imbalance_J"],1e-8)

    def test_shell_thickness_scales_heat_and_preserves_temperature(self):
        n,e,req,w=slab(2,12)
        original,_,field=solve(n,e,req,w)
        req["thickness_m"] *= 3
        changed,_,new=solve(n,e,req,w)
        np.testing.assert_allclose(new, field, atol=1e-10, rtol=0)
        a,b=original["history"][-1],changed["history"][-1]
        self.assertAlmostEqual(a["probe_C"],b["probe_C"],places=10)
        self.assertAlmostEqual(3*a["integrated_convection_out_J"],b["integrated_convection_out_J"],places=8)

    def test_reject_unbound_internal_and_duplicate_selections(self):
        n,e,req,w=slab(2,2)
        # The middle section is completely inside the two-interval mesh.
        for f in ([[24,31]], [[999,31]], req["film_facets"] * 2):
            with self.subTest(facets=f), self.assertRaises(ValueError):
                solve(n,e,dict(req,film_facets=f),w)
        with self.assertRaisesRegex(ValueError,"Probe weights"):
            solve(n,e,req,b"native_node_id,normalized_weight\n10,0.4\n")


if __name__=="__main__":
    unittest.main()
