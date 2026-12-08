"""Black, mutually visible Tri6 surfaces with independent planar and reversal controls."""
import copy
import itertools
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from steady_solid_thermal import postprocess_black_pair


def paired_cubes(gap=1.2):
    # Every cube has six conforming Tet10s; alternating vertex orientations exercise owner normals.
    xyz, cells, body_nodes = [], [], []
    for z0 in (-1., gap):
        index = {}
        def vertex(point):
            key = tuple(point)
            if key not in index:
                xyz.append(key)
                index[key] = len(xyz)
            return index[key]
        for perm in itertools.permutations(np.eye(3)):
            corner = np.array([0, 0, z0]) + np.vstack([np.zeros(3), np.cumsum(perm, axis=0)])
            edges = ((0, 1), (1, 2), (0, 2), (0, 3), (1, 3), (2, 3))
            cells.append([vertex(p) for p in corner] +
                         [vertex((corner[a]+corner[b])/2) for a,b in edges])
        body_nodes.append(index)
    ids = np.arange(1, len(xyz)+1)
    nodes = "id,x_m,y_m,z_m\n" + "".join(f"{i},{x:.17g},{y:.17g},{z:.17g}\n" for i,(x,y,z) in zip(ids,xyz))
    elements = "id,"+",".join(f"n{i}" for i in range(1,11))+"\n" + "".join(
        ",".join(map(str,(i,*c)))+"\n" for i,c in enumerate(cells,1))
    def face(i, z):
        return sorted(n for p,n in body_nodes[i].items() if abs(p[2]-z)<1e-12)
    req = dict(visibility="unoccluded_convex_exteriors",points_per_face=6,sigma_W_m2_K4=5.670374419e-8,
               surfaces=[dict(id="lower",native_node_ids=face(0,0),cad_area_m2=1),
                         dict(id="upper",native_node_ids=face(1,gap),cad_area_m2=1)])
    def field(t0,t1):
        # IDs are deliberately reversed relative to the node table.
        return ("id,T_K\n"+"".join(f"{i},{t0 if xyz[i-1][2]<gap else t1}\n" for i in ids[::-1])).encode()
    return nodes.encode(),elements.encode(),req,field,face(1,gap+1)


class BlackPairTests(unittest.TestCase):
    def setUp(self):
        self.nodes,self.elements,self.req,self.field,self.back = paired_cubes()

    def evaluate(self, request, t0=800, t1=300):
        return postprocess_black_pair(self.nodes,self.elements,self.field(t0,t1),request)

    def test_parallel_square_integral_and_refinement(self):
        # Independent convolution of the two square indicators over separation in x,y.
        x,w=np.polynomial.legendre.leggauss(32)
        x=(x+1)/2;w=w/2;gap=1.2
        exact=4*gap**2/np.pi*np.sum((w*(1-x))[:,None]*(w*(1-x))[None,:]/
                                     (gap**2+x[:,None]**2+x[None,:]**2)**2)
        errors=[]
        for n in (1,3,6):
            result=self.evaluate(dict(self.req,points_per_face=n))
            a,b=result["surfaces"].values()
            self.assertEqual(a["triangles"],2)
            self.assertAlmostEqual(a["quadrature_area_m2"],1.,places=12)
            self.assertAlmostEqual(a["view_factor"],b["view_factor"],places=12)
            self.assertAlmostEqual(a["net_out_W"],-b["net_out_W"],places=10)
            self.assertAlmostEqual(a["emitted_to_other_W"]-a["received_from_other_W"],a["net_out_W"],places=9)
            self.assertAlmostEqual(a["net_out_W"],self.req["sigma_W_m2_K4"]*result["exchange_area_m2"]*(800**4-300**4),places=8)
            errors.append(abs(result["exchange_area_m2"]/exact-1))
        self.assertGreater(errors[0], errors[1])
        self.assertGreater(errors[1], errors[2])
        self.assertLess(errors[2],0.003)

    def test_equal_temperatures_reversal_and_back_face(self):
        equal=self.evaluate(self.req,500,500)["surfaces"]["lower"]
        self.assertGreater(equal["emitted_to_other_W"],0)
        self.assertAlmostEqual(equal["net_out_W"],0,places=10)
        direct=self.evaluate(self.req)["surfaces"]["lower"]["net_out_W"]
        cold=self.evaluate(self.req,300,800)["surfaces"]["lower"]["net_out_W"]
        self.assertAlmostEqual(direct,-cold,places=9)
        swapped=self.evaluate(dict(self.req,surfaces=self.req["surfaces"][::-1]))
        self.assertAlmostEqual(swapped["surfaces"]["lower"]["net_out_W"],direct,places=9)
        req=copy.deepcopy(self.req);req["surfaces"][1]["native_node_ids"]=self.back
        back=self.evaluate(req)
        self.assertEqual(back["exchange_area_m2"],0.)
        self.assertEqual(back["surfaces"]["upper"]["net_out_W"],0.)

    def test_wrong_identifiers_unsupported_visibility_and_ambiguous_sides(self):
        with self.assertRaises(ValueError):
            self.evaluate(dict(self.req,visibility="unknown"))
        with self.assertRaises(ValueError):
            self.evaluate(dict(self.req,points_per_face=2))
        with self.assertRaises(ValueError):
            self.evaluate(dict(self.req,temperature_sha256="0"*64))
        req=copy.deepcopy(self.req)
        req["surfaces"][1]["native_node_ids"]=req["surfaces"][0]["native_node_ids"]
        with self.assertRaises(ValueError):
            self.evaluate(req)
        invalid=self.field(800,300).replace(b"1,800\n",b"0,800\n")
        with self.assertRaises(ValueError):
            postprocess_black_pair(self.nodes,self.elements,invalid,self.req)
        with self.assertRaises(ValueError):
            self.evaluate(self.req,-1,300)

    def test_shared_corner_is_not_a_separated_pair(self):
        nodes, elements, request, field, _ = paired_cubes(gap=0)
        header, *rows = nodes.decode().splitlines()
        origin_ids = [row.split(",")[0] for row in rows if row.split(",")[1:] == ["0", "0", "0"]]
        first, second = origin_ids
        reduced = [header, *(row for row in rows if row.split(",")[0] != second)]
        header, *rows = elements.decode().splitlines()
        joined = [header]
        for row in rows:
            elem, *ids = row.split(",")
            joined.append(",".join([elem, *(first if n == second else n for n in ids)]))
        with self.assertRaisesRegex(ValueError, "share mesh nodes"):
            postprocess_black_pair("\n".join(reduced).encode(), "\n".join(joined).encode(),
                                   field(500, 500), request)


if __name__=="__main__":
    unittest.main()
