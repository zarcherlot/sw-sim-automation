"""Check gap sign, nonmatching quadratic geometry, and projection coverage."""

import itertools
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from audit_contact_gap import ProjectedTarget, audit


TET_EDGES = ((0,1),(1,2),(0,2),(0,3),(1,3),(2,3))


def fixture(directory, displacement, divisions=(1,1), offset=(.2,.2), state=None):
    nodes, elements, field, faces = [], [], [], {}
    for body, lower, lengths, div in (
        ("target",(0.,0.,-1.),(1.4,1.4,1.),divisions[0]),
        ("source",(*offset,.1),(1.,1.,1.),divisions[1]),
    ):
        mapped = {}
        delta = np.asarray(lengths)/div
        lower = np.asarray(lower)
        def node(xyz):
            key = tuple(xyz.round(12))
            if key not in mapped:
                ident = len(nodes)+1
                mapped[key] = ident
                nodes.append((ident,*key))
                field.append((ident,*displacement(body,np.asarray(key))))
            return mapped[key]
        for cell in itertools.product(range(div),repeat=3):
            origin = lower + delta*cell
            for perm in itertools.permutations(np.eye(3)):
                corners = origin + delta*np.vstack([np.zeros(3),np.cumsum(perm,axis=0)])
                slots = [*corners,*[(corners[i]+corners[j])/2 for i,j in TET_EDGES]]
                elements.append((len(elements)+1,*[node(xyz) for xyz in slots]))
        z = 0. if body=="target" else .1
        faces[body] = dict(id=body, native_node_ids=[i for xyz,i in mapped.items() if xyz[2]==z],
                           cad_area_mm2=lengths[0]*lengths[1])
    tables=[]
    for name, data, columns in (
        ("nodes",nodes,"id,x_mm,y_mm,z_mm"),
        ("elements",elements,"id,"+",".join(f"n{i}" for i in range(1,11))),
        ("displacements",field[::-1],"id,ux_mm,uy_mm,uz_mm"),
    ):
        path=directory / (name+".csv")
        path.write_text(columns+"\n"+"\n".join(",".join(map(str,row)) for row in data)+"\n",encoding="utf-8")
        tables.append(path)
    request=dict(schema_version=1, state=state or {"step":7,"actual_time_s":1.},
                 target_outward_normal=[0.,0.,1.], projection_tolerance_mm=1e-8,
                 reference_plane_tolerance_mm=1e-8,gap_band_mm=1e-3,
                 relative_area_tolerance=1e-8,subdivisions=4,**faces)
    return tables, request


class ContactGapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory=Path(tmp.name)

    def test_offset_nonmatching_pair_recovers_positive_initial_and_negative_current_gap(self):
        def motion(body, _):
            return (0.,0.,-.125) if body=="source" else (0.,0.,0.)
        files,req=fixture(self.directory,motion,divisions=(1,2))
        out=audit(*files,req)
        self.assertEqual(out["state"]["actual_time_s"],1.)
        self.assertAlmostEqual(out["initial_plane_gap_mm"],.1,places=12)
        self.assertEqual(out["selection"]["source"]["face_count"],8)
        self.assertEqual(out["selection"]["target"]["face_count"],2)
        self.assertAlmostEqual(out["source_nodes"]["max"]["signed_gap_mm"],-.025,places=12)
        s=out["source_surface_quadrature"]
        self.assertAlmostEqual(s["min"]["signed_gap_mm"],-.025,places=12)
        self.assertAlmostEqual(s["area_mm2_by_gap_band"]["negative_beyond_band"],1.,places=12)
        self.assertEqual(s["counts"]["unprojected"],0)

    def test_projecting_moving_tri6_finds_interior_penetration_missed_at_source_nodes(self):
        def motion(body, xyz):
            x,y,_=xyz
            return (.10*y*y,0.,0.102-(x-.81)**2-(y-.68)**2 if body=="target" else 0.)
        files,req=fixture(self.directory,motion)
        out=audit(*files,req)
        self.assertGreater(out["source_nodes"]["min"]["signed_gap_mm"],0.)
        hit=out["source_surface_quadrature"]["min"]
        self.assertLess(hit["signed_gap_mm"],-.001)
        x,y,_=hit["global_source_point_mm"]
        height=.102-(x-.10*y*y-.81)**2-(y-.68)**2
        self.assertAlmostEqual(hit["signed_gap_mm"],.1-height,places=10)
        self.assertLess(hit["projection_residual_mm"],1e-8)

    def test_partial_footprint_is_reported_separately(self):
        files,req=fixture(self.directory,lambda body,_:(.65,0.,-.1) if body=="source" else (0.,0.,0.))
        area=audit(*files,req)["source_surface_quadrature"]["area_mm2_by_gap_band"]
        self.assertGreater(area["unprojected"],.3)
        self.assertGreater(area["within_band"],.4)
        self.assertAlmostEqual(sum(area.values()),1.,places=12)

    def test_wrong_target_orientation_and_missing_field_node_are_rejected(self):
        files,req=fixture(self.directory,lambda *_:np.zeros(3))
        with self.assertRaisesRegex(ValueError,"wrong side"):
            audit(*files,dict(req,target_outward_normal=[0.,0.,-1.]))
        missing=req["source"]["native_node_ids"][-1]
        rows=files[-1].read_text(encoding="utf-8").splitlines()
        files[-1].write_text("\n".join(row for row in rows if row.split(",")[0]!=str(missing))+"\n",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"does not cover every node on source"):
            audit(*files,req)

    def test_rejects_overlapping_nonadjacent_target_triangles(self):
        tri=np.array([[0.,0.,0.],[1.,0.,0.],[0.,1.,0.],[.5,0.,0.],[.5,.5,0.],[0.,.5,0.]])
        target=ProjectedTarget(np.vstack((tri,tri+[0.,0.,.1])),np.arange(12).reshape(2,6),1e-8)
        with self.assertRaisesRegex(ValueError,"Multiple physical target points"):
            target.locate(np.array([.25,.25]))


if __name__ == "__main__":
    unittest.main()
