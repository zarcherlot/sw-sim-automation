"""Unit controls for SI gravity, N-mm statics, measured histories and ground response."""
from pathlib import Path
import sys
import unittest

import numpy as np
from numpy.testing import assert_allclose
from skfem import MeshTet
from scipy.spatial.transform import Rotation

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import ground_response
import machine_loads as loads
import plate_opening
import response_checks as checks
import solid_wrench
from footing import footing


R = Rotation.from_rotvec([.23,-.45,.7]).as_matrix()
shift = np.array([42.,-37.,72.])


def ring(n=32):
    a = np.arange(n)*2*np.pi/n
    xy = 2*np.array([np.cos(a),np.sin(a)]).T
    points = np.vstack([np.column_stack((xy,np.full(n,z))) for z in (0.,3.)])
    i = np.arange(n)
    j = (i+1)%n
    faces = np.vstack([np.column_stack((i,j,i+n)),np.column_stack((j,j+n,i+n))])
    return points,faces


class LoadChecks(unittest.TestCase):
    def test_bore_relabel_rotate_and_reject_open_sector(self):
        points,faces = ring()
        order = np.random.default_rng(4).permutation(len(points))
        points = (points@R.T+shift)[order]
        # ring() winds like a shaft. This isolated material boundary encloses a bore.
        faces = np.argsort(order)[faces[::-1, ::-1]]
        def select(rows,axis=R[:,2],radius=2.):
            return loads.bore_facets(points,rows,shift,axis,radius,[(0.,3.)],1e-6,.01)
        self.assertEqual(len(select(faces)),len(faces))
        mixed = faces.copy()
        mixed[3] = mixed[3, ::-1]
        for patch in (faces[1:], np.vstack([faces,faces[:1,::-1]]), faces[:0], faces[:, ::-1], mixed):
            with self.assertRaises(ValueError):
                select(patch)
        with self.assertRaises(ValueError):
            select(faces,R[:,0])
        with self.assertRaises(ValueError):
            select(faces,radius=2.1)

    def test_owner_and_imported_patch_orientation(self):
        points, shaft = ring()
        radial = points[shaft].mean(axis=1)
        radial[:, 2] = 0
        radial /= np.linalg.norm(radial, axis=1)[:, None]
        inward = loads.orient_exterior_patch(points, shaft, -radial)
        self.assertTrue(np.array_equal(inward, shaft[:, ::-1]))
        np.testing.assert_array_equal(loads.orient_exterior_patch(points, inward, -radial), inward)
        with self.assertRaises(ValueError):
            loads.orient_exterior_patch(points, shaft, np.vstack([radial[:1], -radial[1:]]))

        def select(rows, tags, owner="lug-1"):
            return loads.bore_facets(points, rows, [0, 0, 3], [0, 0, -1], 2., [(0., 3.)], 1e-6, .01,
                                     facet_owners=tags, owner=owner)
        tags = ["lug-1"]*len(shaft)
        self.assertEqual(len(select(inward, tags)), len(shaft))
        with self.assertRaises(ValueError):
            select(loads.orient_exterior_patch(points, shaft, radial), tags)
        for bad in (tags[:-1], ["lug-2"]*len(tags), ["lug-2"]+tags[1:], None):
            with self.assertRaises(ValueError):
                select(inward, bad)

    def test_eccentric_load_and_torsion(self):
        x,_ = ring()
        w = np.arange(1,len(x)+1)
        c = np.array([1.,2.,3.])
        for f in (np.array([1.,3.,4.]),np.zeros(3)):
            m = np.array([12.,0.,-22.])
            p = loads.distribute(x,w,c,f,m)
            assert_allclose(p.sum(0),f,atol=1e-12)
            assert_allclose(np.cross(x-c,p).sum(0),m,atol=1e-12)
            q = loads.distribute(x@R.T+shift,w,R@c+shift,R@f,R@m)
            assert_allclose(q,p@R.T,atol=1e-12)
        with self.assertRaises(ValueError):
            loads.distribute([[0,1,0],[0,2,0],[0,3,0]],[1]*3,c,f,m)

    def test_gravity_remains_world_fixed(self):
        def pose(mat):
            return loads.pose_wrench(dict(rotation=mat,translation_mm=shift),
                [dict(point_mm=[2,0,0],local_moment_Nmm=[0,4,0],force_N=[0,3,0])],
                [dict(center_mm=[1,0,0],kg=2.)],[0,0,-10],shift)
        f,m = pose(R)
        assert_allclose(f,[0,3,-20])
        assert_allclose(m,np.cross(R[:,0],[0,6,-20])+4*R[:,1])
        with self.assertRaises(ValueError):
            pose(-R)

    def test_thrust_and_euler_scaling(self):
        def hydraulic(p,q,L):
            return loads.cylinder(shift,shift+R[:,1],50,20,p,q,L,1,200000.)
        a,b = hydraulic(12,3,500),hydraulic(12,3,1000)
        assert_allclose(a["force_at_eye_N"],R[:,1]*np.pi/4*(12*2500-3*2100))
        assert_allclose(a["force_at_eye_N"],-a["force_at_base_N"])
        self.assertAlmostEqual(b["compression_to_euler"],4*a["compression_to_euler"])
        self.assertEqual(hydraulic(0,4,500)["compression_to_euler"],0)

    def test_gap_and_zero_clearance(self):
        def patch(gap):
            return loads.bearing_springs(np.arange(720)*np.pi/360,8.,20.,gap,500.,1500.)
        a,b = patch(0),patch(.1)
        self.assertAlmostEqual(a["pressure_MPa"].max(),3000/(np.pi*8*20))
        self.assertLess(b["active"].sum(),a["active"].sum())
        self.assertGreater(b["pressure_MPa"].max(),a["pressure_MPa"].max())
        assert_allclose(b["reaction_N"],[1500,0],atol=1e-10)
        with self.assertRaises(ValueError):
            patch(-.01)

    def test_axial_cube_and_body_force(self):
        m = MeshTet.init_tensor(*([np.array([0.,.5,1.])]*3))
        x,c = m.p.T,m.t.T
        patches = [m.facets[:,m.facets_satisfying(lambda x:x[0]==side)].T for side in (0,1)]
        cases = [dict(name="pull",point_mm=[1,.5,.5],force_N=[f,0,0],moment_Nmm=[0,0,0],
                      coupling="area",gravity_m_s2=g) for f,g in [(10,[0,0,0]),(20,[0,0,0]),(10,[0,0,-10])]]
        for order in (1,2):
            a,b,g = solid_wrench.solve(x,c,*patches,cases,1000.,0.,.2,order)
            self.assertAlmostEqual(a["peak_mm"],.01)
            self.assertAlmostEqual(b["energy_Nmm"],4*a["energy_Nmm"])
            assert_allclose(g["support_force_N"],[-10,0,2],atol=1e-9)
            assert_allclose(g["support_moment_Nmm"],[0,1,0],atol=1e-9)
        with self.assertRaises(ValueError):
            solid_wrench.solve(x,c,patches[0],patches[0],cases,1000.,0.,.2,1)

    def test_skew_plate_and_wrong_hole(self):
        a = np.arange(8)*np.pi/4
        unit = np.array([np.cos(a),np.sin(a)]).T
        square = unit/np.abs(unit).max(axis=1)[:,None]
        points = np.column_stack([np.vstack([unit,square*[3.,5.]]),np.zeros(16)])
        faces = ring(8)[1]
        def solve(mat,diameter=2,center=(0,0)):
            return plate_opening.solve(points@mat.T+shift,faces,origin_mm=shift,
                width_axis=mat[:,0],load_axis=mat[:,1],width=6,length=10,thickness=.5,center=center,
                diameter=diameter,force=100,young=200000.,nu=.3,tolerance_mm=1e-6,recovery="area")
        p,q = solve(np.eye(3)),solve(R)
        assert_allclose(p.s1_mpa,q.s1_mpa,atol=1e-8)
        self.assertAlmostEqual(q.reactions_n[q.lower,1].sum(),-100)
        for d,c in ((1.9,(0,0)),(2,(.1,0))):
            with self.assertRaises(ValueError):
                solve(R,d,c)


class Histories(unittest.TestCase):
    def test_work_and_impulse(self):
        p = checks.curve_features([0,.25,.5,1],[0,5,10,20])
        assert_allclose((p["work"],p["secant"]),(10.,20.))
        t,v,f,g = [0,.5,1],[-1,0,1],[6]*3,[-2]*3
        self.assertEqual(checks.impact(t,v,f,g,2,1e-8)["impulse_Ns"],4.)
        for clock,velocity in (([0,1,1],v),(t,[-1,.5,1])):
            with self.assertRaises(ValueError):
                checks.impact(clock,velocity,f,g,2,1e-8)

    def test_spectral_control(self):
        h = np.zeros((9,2,2),complex)
        h[2,0,0],h[6,1,1] = 2,3
        for arr in (h,1j*h[:,::-1]):
            assert_allclose(checks.spectral_peaks(np.arange(9),arr,[1,7],2,2),[2,6])
        with self.assertRaises(ValueError):
            checks.spectral_peaks(np.arange(9),h,[1,5],2,2)

    def test_fatigue_and_discretization(self):
        self.assertAlmostEqual(checks.block_life([100,200],[1,1],100,900.,3),200.)
        with self.assertRaises(ValueError):
            checks.block_life([-1,200],[1,1],100,900.,3)
        self.assertFalse(checks.mesh_change([3,2,1],[.1,1,1],.01,.02)["stable"])
        self.assertTrue(checks.mesh_change([3,2,1],[.99,1,1],.01,.02)["stable"])


class SoilChecks(unittest.TestCase):
    def test_empty_drain(self):
        with self.assertRaisesRegex(ValueError,"empty boundary"):
            ground_response.drainage(np.array([[0.,1.,0.],[0.,0.,1.]]),np.array([[0],[1],[2]]),
                                     [0.,0.],2.,[0.,0.],[0.,1.],.01,1.)

    def test_periodic_slope_equilibrium_and_dilation_limit(self):
        for water in (0,7.):
            result = ground_response.slope(3,20,20,water,10,32,20000,.3,12,.05)
            a,p = np.deg2rad([20,32])
            n,q = (20-water)*3*np.cos(a)**2,60*np.sin(a)*np.cos(a)
            self.assertAlmostEqual(result["effective_normal_kPa"][-1],n)
            self.assertAlmostEqual(result["shear_kPa"][-1],q)
            independent = np.sqrt(((10+n*np.tan(p))/q)**2-np.tan(p)**2)
            self.assertAlmostEqual(result["stable"],independent,places=7)
            self.assertGreater(result["unstable"],result["stable"])
            self.assertTrue(any(i["plastic_nodes"] for i in result["history"]))

    def test_strip_scaling_and_monotonic_state(self):
        a = footing(2.,50,0,0,False,False,4,8)
        b = footing(3.,25,0,0,False,False,4,8)
        self.assertAlmostEqual(a["pressure_kPa"]/b["pressure_kPa"],2.,places=4)
        curve = footing(2.,40,0,0,True,True,4,8,history=(10000,.49,1,[.002,.01,.05,.2]))
        self.assertTrue(np.all(np.diff([r["pressure_kPa"] for r in curve["history"]])>0))
        with self.assertRaises(ValueError):
            footing(2.,40,0,0,True,True,4,8,history=(10000,.49,1,[.01,.01]))
