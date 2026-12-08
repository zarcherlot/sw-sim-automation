import copy
import math
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"skills/solidworks-static/scripts"))

from cylindrical_shell_buckling import (checked_load_and_supports, classify_mode, consistent_radial_force,
                                        cylinder_geometry, outward_triangles)


def translated_sector():
    center = np.array([0.53,-0.14])
    radius,width,lower = 0.22,0.046,0.7

    def point(theta,z):
        return [*(center + radius*np.array([math.sin(theta),-math.cos(theta)])),lower+z]

    def rim(z):
        return {"kind":"edge","ends_m":[point(0,z),point(math.pi/2,z)],"length_m":math.pi*radius/2,
                "circle":{"center_m":[*center,lower+z],"axis":[0,0,1],"normal":[0,0,1],"radius_m":radius}}

    generators = [{"kind":"edge","ends_m":[point(theta,0),point(theta,width)],"length_m":width,
                   "persist_ref":[i+1],"circle":None} for i,theta in enumerate([0,math.pi/2])]
    face = {"kind":"face","surface":"cylinder","area_m2":width*math.pi*radius/2,"persist_ref":[3]}
    data = {"cylindrical_midsurface":{"axis_point_m":[*center,0],"axis":[0,0,1],"radius_m":radius,
                                    "edges":[rim(width),*generators,rim(0)]},"contact_sets":0}
    definition = {**data,"force_coordinate_systems":[{"Name":"radial","custom_coordinate_system":False}]}
    reference={"feature_type":"RefPlane","plane_transform":np.eye(3).ravel().tolist()}

    def fixture(name,geom,axis,rotations):
        return {"Name":name,"Type":2,"State":0,"selected":[{"geometry":geom}],"reference":reference,
                "detail_error":None,"parameters":{"kind":"restraint","restraint_type":"swsRestraintTypeReferenceGeometry",
                    "coordinate_type":1,"translation_enabled":[i==axis for i in range(3)],
                    "translation":[0,0,0],"rotation_enabled":rotations,"rotation":[0,0,0]}}

    definition["boundaries"] = [
        fixture("start",generators[0],0,[False,True,True]),
        fixture("end",generators[1],1,[True,False,True]),
        fixture("axial",{"kind":"vertex","xyz_m":point(0,width)},2,[False,False,False]),
        {"Name":"radial","Type":3,"State":0,"selected":[{"geometry":face}],"detail_error":None,
         "parameters":{"force_type":"swsForceTypeNormal","unit":"swsForceUnitNOrNm","nonuniform":False,
                       "components_enabled":[0,0,0],"moments_enabled":[0,0,0],"normal_force_or_torque":31.}}
    ]
    return definition,face,point,width


def mesh(point,width,slots):
    knots = [(i*math.pi/24,j*width/2) for i in range(13) for j in range(3)]
    items = []
    midsides = {}

    def midpoint(i,j):
        key = tuple(sorted((i,j)))
        if key not in midsides:
            midsides[key] = len(knots)
            knots.append(tuple((a+b)/2 for a,b in zip(knots[i],knots[j])))
        return midsides[key]

    for i in range(12):
        for j in range(2):
            a=3*i+j
            for corners in [(a,a+1,a+3),(a+3,a+1,a+4)]:
                a0,b,c = corners
                mids = [midpoint(a0,b),midpoint(b,c),midpoint(c,a0)] if slots==6 else []
                items.append((len(items)+1,[k+1 for k in (*corners,*mids)]))
    xyz = np.array([point(theta,z) for theta,z in knots])
    return np.arange(1,len(knots)+1),xyz,items


class CylindricalShellBucklingTest(unittest.TestCase):
    def test_both_interpolations_integrate_translated_quarter_sector(self):
        definition,face,point,width = translated_sector()
        band,straight = cylinder_geometry(definition,face)
        for slots in (3,6):
            with self.subTest(nodes_per_element=slots):
                ids,xyz,elements = mesh(point,width,slots)
                chart,oriented,indices,_ = outward_triangles(band,ids,xyz,elements,slots)
                f,fix,coverage = checked_load_and_supports(definition,face,band,straight,dict(zip(ids,xyz)),oriented)
                nodal,area = consistent_radial_force(band,chart,indices,f)
                expected = np.array([-1.,1.,0.])*31/(math.pi/2)
                np.testing.assert_allclose(nodal.sum(axis=0),expected,atol=1e-10,rtol=0)
                np.testing.assert_allclose(np.cross(xyz,nodal).sum(axis=0),np.cross(band.mid_axis,expected),atol=1e-9,rtol=0)
                self.assertAlmostEqual(area,band.area,places=12)
                self.assertEqual(sum(3 in dofs for dofs in fix.values()),1)
                cut_nodes = 3 if slots==3 else 5
                self.assertEqual([row["geometry_nodes"] for row in coverage],[cut_nodes,cut_nodes])
                np.testing.assert_allclose(2*nodal,consistent_radial_force(band,chart,indices,2*f)[0])

    def test_wrong_cut_rotation_or_load_binding_rejected(self):
        definition,face,point,width = translated_sector()
        band,straight = cylinder_geometry(definition,face)
        ids,xyz,elements = mesh(point,width,6)
        _,oriented,_,_ = outward_triangles(band,ids,xyz,elements,6)
        invalid = copy.deepcopy(definition)
        invalid["boundaries"][1]["parameters"]["rotation_enabled"]=[True,True,False]
        with self.assertRaisesRegex(ValueError,"mirror requires"):
            checked_load_and_supports(invalid,face,band,straight,dict(zip(ids,xyz)),oriented)
        invalid = copy.deepcopy(definition)
        invalid["boundaries"][-1]["selected"][0]["geometry"]["persist_ref"]=[100]
        with self.assertRaisesRegex(ValueError,"entire saved shell face"):
            checked_load_and_supports(invalid,face,band,straight,dict(zip(ids,xyz)),oriented)

    def test_radial_harmonic_and_width_parity(self):
        definition,face,point,width = translated_sector()
        band,_ = cylinder_geometry(definition,face)
        _,xyz,_ = mesh(point,width,6)
        theta = band.angle(xyz)
        even = np.c_[band.radial(theta)*np.cos(2*theta)[:,None],np.zeros_like(theta)]
        self.assertEqual(classify_mode(band,xyz,even)["radial_order"],2)
        self.assertEqual(classify_mode(band,xyz,even)["radial_width_family"],"width-symmetric")
        odd = np.c_[band.radial(theta)*(np.cos(4*theta)*(xyz[:,2]-band.mid_axis[2]))[:,None],np.cos(4*theta)]
        self.assertEqual(classify_mode(band,xyz,odd)["radial_order"],4)
        self.assertEqual(classify_mode(band,xyz,odd)["radial_width_family"],"width-antisymmetric")


if __name__=="__main__":
    unittest.main()
