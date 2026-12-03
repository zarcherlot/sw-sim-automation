import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills"/"solidworks-static"/"scripts"))
from axisymmetric_thermal_j import domain_densities, measure


def meridian(height=2.):
    r, z = np.meshgrid(np.linspace(0, 4, 17), np.linspace(0, height, 9), indexing="ij")
    ids = (np.arange(r.size).reshape(r.shape) + 1) * 3
    corners = ((0,0),(2,0),(2,2),(0,2),(1,0),(2,1),(1,2),(0,1),(1,1))
    cells = [[ids[i+di,j+dj] for di,dj in corners] for i in range(0,16,2) for j in range(0,8,2)]
    rr, zz = r.ravel(), z.ravel()
    field = dict(node_ids=ids.ravel(), quad9_node_ids=np.asarray(cells),
                 coordinates_mm=np.column_stack((rr, np.zeros_like(rr), zz)),
                 displacement_rz_mm=1e-4*np.column_stack((rr,zz)),
                 temperature_C=np.full(len(rr),35.),
                 displacement_fixed_mask=np.column_stack((rr==0,(zz==0)&(rr>=2))))
    req = dict(front_radius_mm=2.,plane_z_mm=0.,young_MPa=210e3,poisson=.28,alpha_per_K=1e-5,
               stress_free_temperature_C=25.,crowns_mm=[[.15,.75],[.3,1.3]])
    return field,req


class AxisymmetricThermalJTests(unittest.TestCase):
    def test_domain_is_fixed_spatial_temperature_shape_derivative(self):
        rng=np.random.default_rng(57)
        n=9
        r=np.linspace(1.,3.,n)
        grad_u=rng.normal(size=(n,3,3))*.004
        grad_u[:,:2,2]=0
        grad_u[:,2,:2]=0
        temp=rng.uniform(-10.,6.,n)
        tr=rng.normal(size=n)*2
        q,qr,qz=rng.normal(size=(3,n,1))
        volume=rng.uniform(.5,2.,n)
        young,nu,alpha=1500.,.29,4e-4
        density=domain_densities(grad_u,temp,tr,r,q,qr,qz,young,nu,alpha)
        signed=np.array([float(volume@d[:,0]) for d in density])
        theta_grad=np.zeros_like(grad_u)
        theta_grad[:,0,0]=qr[:,0]
        theta_grad[:,0,1]=qz[:,0]
        theta_grad[:,2,2]=q[:,0]/r
        def energy(step):
            change=np.eye(3)+step*theta_grad
            new_grad=grad_u@np.linalg.inv(change)
            spatial_temp=temp+step*q[:,0]*tr
            elastic=(new_grad+new_grad.swapaxes(1,2))*.5-alpha*spatial_temp[:,None,None]*np.eye(3)
            mu=young/(2*(1+nu))
            lam=young*nu/((1+nu)*(1-2*nu))
            w=mu*np.sum(elastic**2,axis=(1,2))+.5*lam*elastic.trace(axis1=1,axis2=2)**2
            return volume@(np.linalg.det(change)*w)
        h=1e-5
        fd=-(energy(h)-energy(-h))/(2*h)
        np.testing.assert_allclose(signed.sum(),fd,rtol=2e-8,atol=1e-10)
        self.assertGreater(abs(signed[3]),1e-4)
        self.assertGreater(abs(signed[4]),1e-4)

    def test_free_thermal_expansion_has_zero_G(self):
        field,req=meridian()
        report=measure(field,req)
        self.assertEqual(report["reflection_factor"],2)
        self.assertEqual(report["projected_area_rate_mm"],4*np.pi)
        for row in report["crowns"]:
            self.assertLess(abs(row["G_N_per_mm"]),1e-15)

    def test_offset_and_permuted_node_ids(self):
        field,req=meridian()
        field["temperature_C"]+=2*field["coordinates_mm"][:,0]
        ref=measure(field,req)
        self.assertGreater(abs(ref["signed_mean_G_N_per_mm"]),1e-7)
        order=np.random.default_rng(31).permutation(len(field["node_ids"]))
        permuted={k:(v if k=="quad9_node_ids" else v[order]) for k,v in field.items()}
        permuted["temperature_C"]+=30.
        actual=measure(permuted,dict(req,stress_free_temperature_C=55.))
        for x,y in zip(ref["crowns"],actual["crowns"]):
            np.testing.assert_allclose(list(x["signed_terms_N_per_mm"].values()),list(y["signed_terms_N_per_mm"].values()),
                                       rtol=1e-11,atol=1e-16)

    def test_rejects_support_at_outer_boundary_and_orphan_node(self):
        field,req=meridian(height=1.)
        with self.assertRaisesRegex(ValueError,"exterior boundary"):
            measure(field,req)
        field,req=meridian()
        field["quad9_node_ids"][0,4]=90000
        with self.assertRaisesRegex(ValueError,"Unknown Quad9"):
            measure(field,req)

    def test_lip_cannot_be_normal_fixed(self):
        field,req=meridian()
        xy=field["coordinates_mm"]
        field["displacement_fixed_mask"][(xy[:,0]==1.75)&(xy[:,2]==0),1]=True
        with self.assertRaisesRegex(ValueError,"ligament constraints"):
            measure(field,req)


if __name__=="__main__":
    unittest.main()
