import csv
import io
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"skills/solidworks-static/scripts"))
from steady_shell_thermal import load_mesh, select_boundary, stiffness
from transient_shell_dirichlet import end_flux_operator, shell_capacity, solve, surface_flux


L, W = .4, .08
ORIGIN = np.array([.3, -1.2, .55])
BASIS = np.array([[.6, .8, 0.], [0., 0., 1.]])


def xyz(x, y):
    return (ORIGIN + np.array([x,y]) @ BASIS).tolist()


def csv_data(header, rows):
    stream = io.StringIO()
    w = csv.writer(stream)
    w.writerow(header.split(","))
    w.writerows(rows)
    return stream.getvalue().encode("ascii")


def strip(nx):
    ny = 2
    nodes, cells, by_pair = [], [], {}
    def node(i,j):
        key = (i,j)
        if key not in by_pair:
            by_pair[key] = 11+3*len(nodes)
            nodes.append([by_pair[key], *xyz(L*i/(2*nx), W*j/(2*ny))])
        return by_pair[key]
    for i in range(0,2*nx,2):
        for j in range(0,2*ny,2):
            a,b,c,d = (i,j),(i+2,j),(i+2,j+2),(i,j+2)
            for corners in ((a,b,c),(a,d,c)):  # opposite winding with shuffled midsides
                middle = [tuple((s+t)//2 for s,t in zip(corners[m],corners[n])) for m,n in ((2,0),(0,1),(1,2))]
                cells.append([7+5*len(cells), *(node(*v) for v in (*corners,*middle))])
    bounds = [{"id":name,"ends_m":[xyz(x,0),xyz(x,W)],"temperature_C":85.,
               "native_node_ids":sorted(n for (i,_),n in by_pair.items() if i==end)}
              for name,x,end in (("left",0,0),("right",L,2*nx))]
    req = dict(thickness_m=.011, conductivity_W_mK=1.6, density_kg_m3=25., specific_heat_J_kgK=4.,
               boundaries=bounds, initial_C=18., scheme="bdf2", step_s=.00625, steps=80,
               probes=[{"id":"plane_center","xyz_m":xyz(L/4,W/2),"sampling":"element_shape"}])
    return csv_data("id,x_m,y_m,z_m", reversed(nodes)), csv_data("id,n1,n2,n3,n4,n5,n6", reversed(cells)), req


class Tri6TransientDirichletTests(unittest.TestCase):
    def test_cooling_and_heating_against_full_slab_series(self):
        for end in (85., -15.):
            errors = []
            for nx in (8, 24):
                n,e,r = strip(nx)
                for b in r["boundaries"]:
                    b["temperature_C"] = end
                result,_,_ = solve(n,e,r)
                dt, k, jump = r["step_s"],r["conductivity_W_mK"],end-r["initial_C"]
                odd = np.arange(1,50,2)
                decay = np.exp(-(odd*np.pi/L)**2*(k/(25*4))*dt*r["steps"])
                exact_T = end-4*jump/np.pi*np.sum(np.sin(odd*np.pi/4)*decay/odd)
                exact_q = 4*k*jump/L*decay.sum()
                row = result["history"][-1]
                left = row["endpoint_prescribed_edges"]["left"]
                q = -left["outward_mean_CAD_W_m2"]
                self.assertLess(abs(row["probe_temperatures_C"]["plane_center"]-exact_T), .015)
                errors.append(abs(q/exact_q-1))
                self.assertAlmostEqual(left["resultant_mean_mesh_W_m2"],abs(q),places=9)
                self.assertAlmostEqual(-left["outward_power_W"],q*W*r["thickness_m"],places=12)
                self.assertLess(result["max_free_residual_W"],1e-10)
                self.assertLess(result["max_step_energy_imbalance_W"],1e-10)
                self.assertEqual(result["endpoint_storage_difference_points"],5)
            self.assertLess(errors[1], errors[0])
            self.assertLess(errors[1], .002)
            self.assertLess(abs(result["endpoint_gradient_minus_storage_W"]/row["gradient_power_into_W"]),.002)

    def test_first_step_uses_uniform_initial_temperatures_on_all_rows(self):
        n,e,r = strip(2)
        r.update(steps=1, step_s=.013)
        mesh = load_mesh(n,e,1e-9)
        _,_,conditions,_ = select_boundary(mesh,r,1e-9)
        fixed = np.array(sorted(conditions))
        free = np.setdiff1d(np.arange(len(mesh.ids)),fixed)
        M = shell_capacity(mesh,100.,r["thickness_m"]).toarray()
        A = M + r["step_s"]*stiffness(mesh,r["conductivity_W_mK"]*r["thickness_m"]).toarray()
        U = np.zeros(len(mesh.ids))
        U[fixed] = 85.-18.
        U[free] = np.linalg.solve(A[np.ix_(free,free)],-A[np.ix_(free,fixed)]@U[fixed])
        result, ids, field = solve(n,e,r)
        np.testing.assert_array_equal(ids,mesh.ids)
        np.testing.assert_allclose(field,18.+U,atol=1e-10,rtol=0)
        self.assertEqual(result["history"][0]["state"],"uniform_before_step")
        r["boundaries"][0]["native_node_ids"].pop()
        with self.assertRaisesRegex(ValueError,"node coverage"):
            solve(n,e,r)

    def test_resultant_over_edge_with_normal_flux_reversal(self):
        n,e,r = strip(2)
        mesh = load_mesh(n,e,1e-9)
        groups,_,_,_ = select_boundary(mesh,r,1e-9)
        x,y = (mesh.xyz-ORIGIN) @ BASIS[0], (mesh.xyz-ORIGIN) @ BASIS[1]
        op = end_flux_operator(mesh,groups["left"],r["conductivity_W_mK"])
        # Zero strictly inside the first boundary mesh edge.
        zero = W/5
        res = surface_flux(x*(y-zero),op,r["thickness_m"],W*r["thickness_m"])
        expected = r["conductivity_W_mK"]*(zero**2+(W-zero)**2)/(2*W)
        self.assertAlmostEqual(res["resultant_mean_mesh_W_m2"],expected,places=12)
        self.assertAlmostEqual(res["outward_mean_CAD_W_m2"],r["conductivity_W_mK"]*(W/2-zero),places=12)

    def test_piecewise_flux_and_volume_supply_on_a_nonunit_thickness(self):
        n,e,r = strip(5)
        mesh = load_mesh(n,e,1e-9)
        r["boundaries"][0]["temperature_C"] = None
        r["boundaries"][1]["temperature_C"] = r["initial_C"]
        times, factors = [0.,.013,.036,.1], [0.,.8,-.4,1.]
        flux = 2.7
        source = dict(id="face", element_ids=mesh.element_ids.tolist(), native_node_ids=mesh.ids.tolist(),
                      area_m2=L*W, surface_flux_W_per_m2=flux, time_factors=list(map(list,zip(times,factors))))
        r.update(heat_sources=[source], scheme="crank_nicolson", step_s=.02, steps=5)
        base,_,endpoint = solve(n,e,r)
        r["sample_times_s"] = [.007,.031,.089]
        fine,_,query_endpoint = solve(n,e,r)
        np.testing.assert_array_equal(query_endpoint, endpoint)
        self.assertEqual(fine["interior_source_knots_s"], [.013,.036])
        self.assertEqual(fine["integrated_steps"], 7)
        self.assertEqual([h["time_s"] for h in fine["history"] if h["state"] == "exact_partial_step"], r["sample_times_s"])
        native_times = {row["time_s"]: row for row in base["history"]}
        for row in fine["history"]:
            t = row["time_s"]
            cut = [0., *(v for v in times[1:] if v < t), t]
            integral = sum((b-a)*(np.interp(a,times,factors)+np.interp(b,times,factors))/2 for a,b in zip(cut,cut[1:]))
            self.assertAlmostEqual(row["generated_J"], L*W*flux*integral, places=12)
            self.assertAlmostEqual(row["generated_J"]-row["prescribed_out_J"],row["storage_change_J"],places=12)
            if t in native_times:
                self.assertEqual(row["probe_temperatures_C"],native_times[t]["probe_temperatures_C"])
        self.assertLess(fine["max_adiabatic_free_residual_W"],1e-12)
        source["volumetric_power_W_per_m3"] = source.pop("surface_flux_W_per_m2")/r["thickness_m"]
        vol,_,vol_endpoint = solve(n,e,r)
        np.testing.assert_allclose(vol_endpoint, endpoint, rtol=0,atol=1e-12)
        self.assertAlmostEqual(vol["heat_sources"]["face"]["assembled_power_W"], L*W*flux, places=12)
        self.assertIn("left", vol["history"][-1]["adiabatic_outward_fourier_W"])

    def test_initial_step_and_invalid_source_definition(self):
        n,e,r = strip(3)
        mesh = load_mesh(n,e,1e-9)
        s = dict(id="plate", element_ids=mesh.element_ids.tolist(), volumetric_power_W_per_m3=7.)
        r.update(scheme="crank_nicolson",step_s=.1,steps=1,heat_sources=[s])
        output,_,_ = solve(n,e,r)
        self.assertEqual(output["history"][0]["storage_change_J"],0.)
        self.assertAlmostEqual(output["history"][0]["source_right_limit_W"],7.*L*W*r["thickness_m"])
        self.assertAlmostEqual(output["history"][-1]["generated_J"],.1*7.*L*W*r["thickness_m"])
        for points in (None, [[.01,0],[.1,1]], [[0,0],[.02,1],[.02,0],[.1,0]], [[0,0],[.01,1]]):
            with self.subTest(points=points), self.assertRaises(ValueError):
                solve(n,e,{**r,"heat_sources":[{**s,"time_factors":points}]})
        with self.assertRaisesRegex(ValueError, "one surface flux or volumetric"):
            solve(n,e,{**r,"heat_sources":[{**s,"surface_flux_W_per_m2":7.}]})
        with self.assertRaisesRegex(ValueError, "native face node set"):
            solve(n,e,{**r,"heat_sources":[{**s,"native_node_ids":mesh.ids.tolist()[:-1]}]})
        with self.assertRaisesRegex(ValueError, "outside"):
            solve(n,e,{**r,"sample_times_s":[.11]})

    def test_uniform_adiabatic_shell_stores_integral_of_two_sources(self):
        n,e,r = strip(3)
        mesh = load_mesh(n,e,1e-9)
        ids = mesh.element_ids.tolist()
        r.update(boundaries=[], scheme="crank_nicolson", step_s=.03, steps=4, sample_times_s=[.012,.052],
                 heat_sources=[dict(id="body",element_ids=ids,volumetric_power_W_per_m3=15.),
                               dict(id="face",element_ids=ids,surface_flux_W_per_m2=.7,
                                    time_factors=[[0,0],[.025,1],[.12,1]])])
        result, _, field = solve(n,e,r)
        capacity = r["density_kg_m3"]*r["specific_heat_J_kgK"]*L*W*r["thickness_m"]
        for row in result["history"]:
            t = row["time_s"]
            ramp_integral = t*t/(2*.025) if t <= .025 else t-.025/2
            generated = L*W*(15.*r["thickness_m"]*t + .7*ramp_integral)
            self.assertAlmostEqual(row["storage_change_J"],generated,places=12)
            self.assertEqual(row["prescribed_out_J"],0.)
            self.assertAlmostEqual(row["probe_temperatures_C"]["plane_center"],r["initial_C"]+generated/capacity,places=12)
        np.testing.assert_allclose(field,r["initial_C"]+generated/capacity,rtol=0,atol=1e-12)

    def test_enthalpy_with_time_dependent_boundary_and_face_source(self):
        nodes, elements, request = strip(3)
        mesh = load_mesh(nodes,elements,1e-9)
        del request["specific_heat_J_kgK"]
        request["specific_heat_table_J_kgK"] = {"temperature_unit":"C","points":[[0,4],[20,4],[60,6],[100,8]]}
        for boundary in request["boundaries"]:
            del boundary["temperature_C"]
            boundary["time_temperature_C"] = [[0,18],[.025,30],[.12,32]]
        request.update(step_s=.04,steps=3,
                       heat_sources=[dict(id="face",element_ids=mesh.element_ids.tolist(),
                                          surface_flux_W_per_m2=2.,time_factors=[[0,0],[.015,1],[.12,1]])])
        for scheme in ("backward_euler","sdirk2"):
            with self.subTest(scheme=scheme):
                base, ids, field = solve(nodes,elements,dict(request,scheme=scheme))
                result, _, sampled_field = solve(nodes,elements,dict(request,scheme=scheme,sample_times_s=[.012,.031]))
                np.testing.assert_array_equal(sampled_field,field)
                self.assertEqual(result["integrated_steps"],5)
                partial = [row for row in result["history"] if row["state"]=="exact_partial_step"]
                self.assertEqual([row["time_s"] for row in partial],[.012,.031])
                self.assertAlmostEqual(result["history"][-1]["generated_J"],base["history"][-1]["generated_J"])
                self.assertLess(result["max_cumulative_energy_imbalance_J"],1e-8)
                self.assertLess(result["max_free_residual_W"],1e-7)
                for boundary in request["boundaries"]:
                    np.testing.assert_allclose(field[np.isin(ids,boundary["native_node_ids"])],32,atol=1e-12,rtol=0)


if __name__=="__main__":
    unittest.main()
