from pathlib import Path
import sys
import unittest

import numpy as np
from numpy.testing import assert_allclose
from scipy.spatial.transform import Rotation

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from machine_loads import cylindrical_faces
from machine_case import evaluate
from member_response import column, plate


class SectionChecks(unittest.TestCase):
    def test_opposed_halves_exclude_duplicate_and_external_radius(self):
        parts = [dict(type="Cylinder",axis=[0,0,s],normal=[0,-s,0],point=[0,2*s,0],
                      radius=2.,bounds=[[0,0],[np.pi,5]],area=10*np.pi,id=s) for s in (-1,1)]
        def choose(parts,count=1):
            return cylindrical_faces(parts,[0]*3,[0,0,1],2,5,.0001,solid_count=count)
        self.assertEqual(set(choose(parts[::-1])), {-1,1})
        for bad in (parts[:1],parts+[parts[0]], [dict(p,area=1) for p in parts],
                    [dict(p,normal=-np.asarray(p["normal"])) for p in parts]):
            with self.assertRaises(ValueError):
                choose(bad)
        with self.assertRaises(ValueError):
            choose(parts,0)

    def test_weak_axis_and_double_compression(self):
        def solve(force):
            return column(np.linspace(0,2,17),.001*np.ones(16),1e-7*np.tile([3,1],(16,1)),2e11,force,"free")
        a,b = solve(1000.),solve(2000.)
        reference = 2e11*1e-7*np.pi**2/(16*1000.)
        assert_allclose([a["factor"],b["factor"]*2],reference,rtol=1e-6)
        assert_allclose(a["axes"][0]["first"]/a["axes"][1]["first"],3,rtol=1e-7)
        with self.assertRaises(ValueError):
            solve(-1000.)

    def test_plate_similarity_scaling(self):
        def solve(t):
            return plate(.3,.1,t,2e11,.3,1e6,16)["factor"]
        assert_allclose(solve(.004),4*solve(.002),rtol=1e-7)
        with self.assertRaises(ValueError):
            solve(.02)

    def test_closed_box_rotated_gravity_and_torque(self):
        def pose(angle):
            return dict(name="main",rotation=Rotation.from_euler("y",angle,degrees=True).as_matrix(),
                        translation_mm=[25,25,25],forces=[dict(point_mm=[1000,50,0],
                        force_N=[0,0,-200],local_moment_Nmm=[0,0,0])])
        case = dict(schema="box-cantilever-v1",section=dict(length_mm=1000,width_mm=100,height_mm=100,
                    wall_mm=5,young_MPa=200000,poisson=.3,density_kg_m3=8000),gravity_m_s2=[0,0,-10])
        a = evaluate(dict(case,poses=[pose(0)]))["poses"]["main"]
        b = evaluate(dict(case,poses=[pose(-90)]))["poses"]["main"]
        assert_allclose(a["local"]["support_moment_Nm"],[10,-276,0],atol=1e-8)
        self.assertAlmostEqual(a["local"]["torsional_shear_Pa"],-10/(2*.095**2*.005))
        self.assertAlmostEqual(b["local"]["twist_rad"],0)
        self.assertAlmostEqual(b["residual_Nm"],0)
        with self.assertRaises(ValueError):
            evaluate(dict(case,poses=[pose(0),pose(0)]))
