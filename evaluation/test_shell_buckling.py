import tempfile
from pathlib import Path
import sys
import unittest

import numpy as np


SCRIPTS = Path(__file__).resolve().parents[1]/"skills/solidworks-static/scripts"
sys.path.insert(0,str(SCRIPTS))
from shell_buckling import TriangleMesh, boundary_conditions, digest, stiffness


class SavedShellBucklingTest(unittest.TestCase):
    def mesh(self, directory, xy, connections):
        nodes = np.column_stack((np.arange(1,len(xy)+1),xy,np.zeros(len(xy))))
        node_path,element_path = (directory/name for name in ("nodes.csv","elements.csv"))
        np.savetxt(node_path,nodes,delimiter=",",header="id,x_m,y_m,z_m",comments="")
        np.savetxt(element_path,connections,fmt="%d",delimiter=",",
                   header="id,"+",".join(f"n{i}" for i in range(1,len(connections[0]))),comments="")
        return TriangleMesh(directory,{"nodes":len(xy),"elements":len(connections),
                            "element_slots":len(connections[0])-1,
                            "nodes_sha256":digest(node_path),"elements_sha256":digest(element_path)})

    def test_affine_compression_and_interpolation_in_both_orders(self):
        corners = np.array([[0.,0.],[1.,0.],[0.,1.]])
        midsides_in_native_order = [[0,.5],[.5,0],[.5,.5]]
        for slots in (3,6):
            with self.subTest(slots=slots), tempfile.TemporaryDirectory() as directory:
                xy = corners if slots == 3 else np.vstack((corners,midsides_in_native_order))
                mesh = self.mesh(Path(directory),xy,[[1,*range(1,slots+1)]])
                u = np.column_stack((np.zeros(len(xy)),-.1*xy[:,1])).ravel()
                d = np.diag([100,100,50])
                kg = stiffness(mesh,d,.2,u)
                across = np.column_stack((xy[:,0],np.zeros(len(xy)))).ravel()
                along = np.column_stack((xy[:,1],np.zeros(len(xy)))).ravel()
                self.assertAlmostEqual(across @ (kg @ across),0.,places=12)
                self.assertAlmostEqual(along @ (kg @ along),-1.,places=12)
                np.testing.assert_allclose(stiffness(mesh,d,.2,2*u).toarray(),2*kg.toarray(),atol=1e-12)
                query = np.array([[.2,.3],[.4,.15]])
                np.testing.assert_allclose(mesh.sample(query,xy),query,atol=1e-12)

    def test_curved_midside_is_rejected(self):
        xy = [[0,0],[1,0],[0,1],[.5,.02],[.5,.5],[0,.5]]
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError,"Quadratic shell edges must be straight"):
                self.mesh(Path(directory),xy,[[1,1,2,3,4,5,6]])

    def test_symmetry_requires_the_saved_rotation_and_exact_cut_nodes(self):
        xy = [[0,0],[1,0],[0,1],[1,1]]
        face = {"kind":"face","box_m":[0,0,0,1,1,0]}
        reference = {"feature_type":"RefPlane","plane_transform":np.eye(3).ravel().tolist()}

        def boundary(name,type_code,geometry,ids,params):
            return {"Name":name,"Type":type_code,"State":0,"detail_error":None,"reference":reference,
                    "parameters":params,"selected":[{"geometry":geometry,"nodes":ids,"node_error":None}]}

        def restraint(axis,kind):
            return {"coordinate_type":1,"translation":[0,0,0],"rotation":[0,0,0],
                    "translation_enabled":[dim == axis for dim in range(3)],
                    "rotation_enabled":[dim != axis for dim in range(3)],"restraint_type":kind}

        edge = "swsRestraintTypeReferenceGeometry"
        force = {"components":[0,-100,0],"components_enabled":[False,True,False],
                 "force_type":"swsForceTypeForceOrMoment","unit":"swsForceUnitlbOrlbin",
                 "moments_enabled":[False]*3,"nonuniform":False}
        definition = {
            "boundaries":[
                boundary("xy",2,face,[1,2,3,4],restraint(2,"swsRestraintTypeFlatFace")),
                boundary("y",2,{"kind":"edge","circle":None,"ends_m":[[0,0,0],[1,0,0]]},[1,2],restraint(1,edge)),
                boundary("x",2,{"kind":"edge","circle":None,"ends_m":[[1,0,0],[1,1,0]]},[2,4],restraint(0,edge)),
                boundary("load",3,{"kind":"vertex","xyz_m":[0,1,0]},[3],force)
            ],
            "force_coordinate_systems":[{"Name":"load","custom_coordinate_system":False}]
        }
        with tempfile.TemporaryDirectory() as directory:
            mesh = self.mesh(Path(directory),xy,[[1,1,2,3],[2,2,4,3]])
            mapping = boundary_conditions(definition,face,mesh)
            self.assertEqual(set(mapping.fixed),{1,2,3,6})
            self.assertAlmostEqual(mapping.force[1],-444.82216152605)
            cut = definition["boundaries"][1]
            cut["parameters"]["rotation_enabled"] = [True,False,False]
            with self.assertRaisesRegex(ValueError,"matching rotation components"):
                boundary_conditions(definition,face,mesh)
            cut["parameters"]["rotation_enabled"] = [True,False,True]
            cut["selected"][0]["nodes"] = [1,3]
            with self.assertRaisesRegex(ValueError,"external cut"):
                boundary_conditions(definition,face,mesh)


if __name__ == "__main__":
    unittest.main()
