import copy
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from steady_shell_thermal import solve


def rectangle(order):
    """Two by two cells with nonconsecutive native IDs and shared quadratic midsides."""
    points = {}
    elements = []
    def node(xy):
        return points.setdefault(tuple(xy), 101 + 7 * len(points))
    for x in (0, 1):
        for y in (0, .5):
            a, b, c, d = (x, y), (x+1, y), (x+1, y+.5), (x, y+.5)
            for vertices in ((a,b,c), (a,c,d)):
                ids = [node(v) for v in vertices]
                if order == 6:
                    for i, j in ((0,1),(1,2),(2,0)):
                        ids.append(node(np.mean([vertices[i], vertices[j]], axis=0)))
                elements.append([801+len(elements), *ids])
    nodes = "id,x_m,y_m,z_m\n" + "".join(f"{i},{x},{y},0\n" for (x,y),i in points.items())
    cells = "id," + ",".join(f"n{j+1}" for j in range(order)) + "\n"
    cells += "".join(",".join(map(str,row))+"\n" for row in elements)
    return nodes.encode(), cells.encode(), points


def boundary(points, name, ends, **law):
    segments = []
    union = set()
    for a, b in ends:
        delta = np.subtract(b,a)
        ids = []
        for p, node in points.items():
            offset = np.subtract(p,a)
            along = offset @ delta
            if delta[0]*offset[1] == delta[1]*offset[0] and 0 <= along <= delta @ delta:
                ids.append(node)
        union.update(ids)
        segments.append({"ends_m": [[*a,0],[*b,0]], "native_node_ids": sorted(ids)})
    return {"id":name, "segments":segments, "native_node_ids":sorted(union), **law}


def request(edges, unit="C"):
    return {"conductivity_W_per_m_K":4, "thickness_m":.25, "temperature_unit":unit, "boundaries":edges}


class TestSteadyShellEdgeFlux(unittest.TestCase):
    def test_signed_power_and_consistent_end_weights(self):
        for order in (3,6):
            n, e, points = rectangle(order)
            for q in (-8.,12.):
                with self.subTest(order=order, q=q):
                    left = boundary(points, "in", [((0,.5),(0,0)),((0,1),(0,.5))], inward_heat_flux_W_per_m2=q)
                    right = boundary(points, "sink", [((2,0),(2,1))], temperature_C=30.)
                    res, _, xyz, fields = solve(n,e,request([left,right]))
                    np.testing.assert_allclose(fields["default"][0], 30 + q*(2-xyz[:,0])/4, atol=2e-12, rtol=0)
                    budget = res["scenarios"]["default"]["heat_balance"]
                    self.assertAlmostEqual(budget["prescribed_net_W"], -q*.25, places=12)
                    self.assertAlmostEqual(budget["total_heat_imbalance_W"], 0., places=12)
                    self.assertEqual(budget["total_heat_imbalance_W"], budget["generation_plus_prescribed_minus_ambient_W"])
                    edge = res["edge_heat_flux"]["in"]
                    self.assertAlmostEqual(edge["loaded_area_m2"], .25)
                    power = dict(zip(edge["node_ids"], edge["consistent_nodal_input_W"]))
                    one_end = q*.25*.5*(1/6 if order == 6 else .5)
                    self.assertAlmostEqual(power[points[(0,0)]], one_end)
                    self.assertAlmostEqual(power[points[(0,.5)]], 2*one_end)
                    if order == 6:
                        self.assertAlmostEqual(power[points[(0,.25)]], q*.25*.5*2/3)
                    self.assertAlmostEqual(sum(power.values()), q*.25)
                    self.assertTrue(res["boundary"]["in"]["native_union_node_ids_checked"])

    def test_common_exchange_corner_and_radiation_group(self):
        sigma = 5.670374419e-8
        temp, ambient, eps, h = 303.15, 293.15, .4, 2.5
        qr = eps*sigma*(temp**4-ambient**4)
        qc = h*(temp-ambient)
        n, e, points = rectangle(6)
        for unit in ("C","K"):
            with self.subTest(unit=unit):
                delta = 273.15 if unit == "C" else 0.
                film = boundary(points, "film", [((2,0),(0,0))], inward_heat_flux_W_per_m2=qc,
                                convection_to_ambient={"h_W_per_m2_K":h, f"ambient_temperature_{unit}":ambient-delta})
                rad = boundary(points, "rad", [((2,0),(2,1)),((0,1),(2,1))], inward_heat_flux_W_per_m2=qr,
                               radiation_to_ambient={"ambient_temperature_K":ambient, "emissivity":eps, "sigma_W_per_m2_K4":sigma})
                res, _, _, fields = solve(n,e,request([film,rad],unit))
                scenario = res["scenarios"]["default"]
                np.testing.assert_allclose(fields["default"][0],temp-delta,rtol=0,atol=2e-10)
                self.assertAlmostEqual(scenario["convection"]["boundaries"]["film"]["outward_W"], 2*.25*qc, places=10)
                self.assertAlmostEqual(scenario["radiation"]["boundaries"]["rad"]["outward_W"], 3*.25*qr, places=10)
                self.assertAlmostEqual(scenario["heat_balance"]["total_heat_imbalance_W"], 0., places=10)
                for name in ("film","rad"):
                    self.assertIn(points[(2,0)], res["boundary"][name]["node_ids"])
                self.assertTrue(res["boundary"]["rad"]["native_union_node_ids_checked"])
                self.assertTrue(all(v["native_node_ids_checked"] for v in res["boundary"]["rad"]["segments"]))

    def test_misbound_segment_group_and_conflicting_laws(self):
        n, e, points = rectangle(6)
        left = boundary(points, "in", [((0,0),(0,.5)),((0,.5),(0,1))], inward_heat_flux_W_per_m2=3.)
        right = boundary(points, "sink", [((2,0),(2,1))], temperature_C=0.)
        for error in ("segment","union","overlap","fixed","nonfinite"):
            bad = copy.deepcopy(left)
            if error == "segment":
                bad["segments"][0]["native_node_ids"].pop()
            elif error == "union":
                bad["native_node_ids"].append(points[(2,1)])
            elif error == "overlap":
                bad["segments"].append(bad["segments"][0])
            elif error == "fixed":
                bad["temperature_C"] = 30.
            else:
                bad["inward_heat_flux_W_per_m2"] = float("nan")
            with self.subTest(error=error), self.assertRaises(ValueError):
                solve(n,e,request([bad,right]))

    def test_existing_dirichlet_radiation_strip(self):
        n,e,points = rectangle(6)
        sigma, eps, cool, warm, k = 5.67e-8, .7, 293.15, 333.15, 4.
        left = boundary(points, "hot", [((0,0),(0,1))], temperature_K=warm)
        right = {"id":"radiant","ends_m":[[2,0,0],[2,1,0]],"radiation_to_ambient":{
            "ambient_temperature_K":cool, "emissivity":eps, "sigma_W_per_m2_K4":sigma}}
        result, _, xyz, fields = solve(n,e,request([left,right],"K"))
        field = fields["default"][0]
        end = field[xyz[:,0]==2]
        np.testing.assert_allclose(end,end[0],atol=1e-10,rtol=0)
        self.assertAlmostEqual(k*(warm-end[0])/2, eps*sigma*(end[0]**4-cool**4), places=9)
        self.assertNotIn("edge_heat_flux", result)

    def test_conductivity_table_with_prescribed_flux(self):
        n,e,points = rectangle(6)
        left = boundary(points, "input", [((0,0),(0,1))], inward_heat_flux_W_per_m2=3.)
        right = boundary(points, "sink", [((2,0),(2,1))], temperature_C=20.)
        req = request([left,right])
        del req["conductivity_W_per_m_K"]
        req["conductivity_table"] = {"temperature_unit":"C","points":[[10,1],[50,5]]}
        res, _, xyz, fields = solve(n,e,req)
        potential = 3*(2-xyz[:,0])
        expected = 20 + 2*potential/(2+np.sqrt(4+.2*potential))
        np.testing.assert_allclose(fields["default"][0], expected, atol=1e-11, rtol=0)
        self.assertAlmostEqual(res["scenarios"]["default"]["heat_balance"]["total_heat_imbalance_W"], 0., places=12)


if __name__ == "__main__":
    unittest.main()
