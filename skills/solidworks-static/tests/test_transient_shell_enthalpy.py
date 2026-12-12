"""Controls for tabulated heat capacity, nonlinear storage and time integration."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from rotated_shell_fixture import csv_data, strip
from steady_shell_thermal import load_mesh, select_boundary, stiffness
from thermal_conductivity import IntegratedThermalProperty
from transient_shell_dirichlet import shell_capacity, solve
from transient_shell_enthalpy import storage_quadrature


class ApparentHeatCapacityTests(unittest.TestCase):
    def test_a_step_crossing_the_entire_phase_interval_releases_integrated_enthalpy(self):
        xyz = [[0.,0.,0.],[2.,0.,0.],[0.,1.,0.],[1.,0.,0.],[1.,.5,0.],[0.,.5,0.]]
        n = csv_data("id,x_m,y_m,z_m", [[i+1,*p] for i,p in enumerate(xyz)])
        e = csv_data("id,n1,n2,n3,n4,n5,n6", [[1,1,2,3,4,5,6]])
        boundaries=[dict(id=str(i),ends_m=[xyz[i],xyz[(i+1)%3]],temperature_C=-4.) for i in range(3)]
        points=[[-10.,1.],[0.,1.],[.25,9.],[1.75,9.],[2.,1.],[10.,1.]]
        expected=(8.+8.*1.75)*.13*17.   # sensible drop plus the trapezoidal excess, times mass
        for unit,scale,shift in (("C",1.,0.),("F",1.8,32.),("K",1.,273.15)):
            request=dict(thickness_m=.13,conductivity_W_mK=2.,density_kg_m3=17.,initial_C=4.,
                         specific_heat_table_J_kgK={"temperature_unit":unit,"points":[[scale*t+shift,c] for t,c in points]},
                         boundaries=boundaries,scheme="sdirk2",step_s=.2,steps=2)
            result,_,field=solve(n,e,request)
            for row in result["history"][1:]:
                self.assertAlmostEqual(row["storage_change_J"],-expected,places=10)
                self.assertAlmostEqual(row["prescribed_out_J"],expected,places=10)
                self.assertAlmostEqual(row["integrated_outward_gradient_J"],0.,places=10)
            np.testing.assert_allclose(field,-4.)
            self.assertAlmostEqual(result["history"][1]["prescribed_reaction_into_W"],-expected/.2)
            self.assertAlmostEqual(result["history"][2]["prescribed_reaction_into_W"],0.)

    def test_constant_property_limit_against_scalar_and_independent_dense_stages(self):
        n,e,req=strip(3)
        req.update(step_s=.013,steps=5,scheme="backward_euler")
        req["boundaries"][0]["temperature_C"]=-9.
        scalar,_,exact_be=solve(n,e,req)
        cp=req.pop("specific_heat_J_kgK")
        req["specific_heat_table_J_kgK"]={"temperature_unit":"C","points":[[-100.,cp],[40.,cp],[150.,cp]]}
        tab,_,field=solve(n,e,req)
        np.testing.assert_allclose(field,exact_be,rtol=2e-11,atol=2e-11)
        for x,y in zip(scalar["history"],tab["history"]):
            self.assertAlmostEqual(x["storage_change_J"],y["storage_change_J"],places=10)
        req["scheme"]="sdirk2"
        result,_,field=solve(n,e,req)
        mesh=load_mesh(n,e,1e-9)
        M=shell_capacity(mesh,req["density_kg_m3"]*cp,req["thickness_m"]).toarray()
        K=stiffness(mesh,req["conductivity_W_mK"]*req["thickness_m"]).toarray()
        _,_,assigned,_=select_boundary(mesh,req,1e-9)
        fixed=np.array(sorted(assigned))
        free=np.setdiff1d(np.arange(len(mesh.ids)),fixed)
        initial=req["initial_C"]
        wall=np.array([next(iter(assigned[i].values()))-initial for i in fixed])
        def advance(old,h,prior):
            A=M+h*K
            x=np.zeros(len(old))
            x[fixed]=wall
            rhs=(M@old-prior)[free]-A[np.ix_(free,fixed)]@wall
            x[free]=np.linalg.solve(A[np.ix_(free,free)],rhs)
            return x
        dt=req["step_s"]
        g=1.-1/np.sqrt(2.)
        u=np.zeros(len(mesh.ids))
        for i,row in enumerate(result["history"][1:]):
            if i==0:
                u=advance(u,dt,0.)
            else:
                z=advance(u,g*dt,0.)
                u=advance(u,g*dt,(1-g)*dt*(K@z))
            self.assertAlmostEqual(row["storage_change_J"],np.sum(M@u),places=10)
        np.testing.assert_allclose(field,initial+u,atol=2e-10,rtol=0.)
        self.assertLess(result["max_cumulative_energy_imbalance_J"],1e-10)

    def test_heating_and_cooling_table_increment_and_positive_quadrature(self):
        law=IntegratedThermalProperty({"temperature_unit":"C","points":[[0,2],[2,4],[5,4],[6,1]]},"C","specific heat")
        np.testing.assert_allclose(law.integral([0,1,2,5,6]),[0,2.5,6,18,20.5])
        self.assertAlmostEqual(law.integral(1)-law.integral(6),-18.)
        for depth in (0,1,2):
            N,w=storage_quadrature(depth)
            self.assertEqual(len(w),7*4**depth)
            self.assertGreater(w.min(),0)
            np.testing.assert_allclose(N.sum(axis=1),1.)
            np.testing.assert_allclose(w@N,[0,0,0,1/3,1/3,1/3],atol=1e-13)

    def test_ambiguous_table_invalid_units_and_unimplemented_laws_are_rejected(self):
        n,e,r=strip(2)
        r["scheme"]="backward_euler"
        table={"temperature_unit":"C","points":[[-100,4],[150,4]]}
        with self.assertRaises(ValueError):
            solve(n,e,{**r,"specific_heat_table_J_kgK":table})
        r.pop("specific_heat_J_kgK")
        for bad in ({"temperature_unit":"unknown","points":[[0,1],[1,2]]},
                    {"temperature_unit":"C","points":[[0,1],[0,2]]},
                    {"temperature_unit":"C","points":[[0,1],[1,-2]]},
                    {"temperature_unit":"C","points":[[0,1],[1,2]]}):
            with self.subTest(table=bad),self.assertRaises(ValueError):
                solve(n,e,{**r,"specific_heat_table_J_kgK":bad})
        r["specific_heat_table_J_kgK"]=table
        for setting in ({"scheme":"bdf2"},{"heat_sources":[]},{"enthalpy_quadrature_refinement":-1}):
            with self.subTest(setting=setting),self.assertRaises(ValueError):
                solve(n,e,{**r,**setting})


if __name__=="__main__":
    unittest.main()
