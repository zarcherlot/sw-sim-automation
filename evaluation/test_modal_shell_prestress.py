from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

try:
    import numpy as np
    import scipy
except ImportError:
    raise unittest.SkipTest("Shell modal regressions require NumPy and SciPy.")

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"skills/solidworks-static/scripts"))

from modal_benchmark import shapes
from modal_ccx import digest, read, read_ascii_frd_fields, write
from modal_shell_prestress import deck, transfer


PLANE = {"feature_type":"RefPlane","plane_transform":[1,0,0,0,1,0,0,0,1,0,0,0,1]}
COORDS = {11:(0,0,0),12:(1,0,0),13:(1,1,0),14:(0,1,0),15:(.5,0,0),16:(1,.5,0),
          17:(.5,.5,0),18:(.5,1,0),19:(0,.5,0)}


def selected(labels):
    i,j,k=labels
    return {"geometry":{"kind":"edge","ends_m":[COORDS[i],COORDS[j]],"length_m":1.},"nodes":[i,j,k]}


def restraint(name,kind,choices):
    return {"Name":name,"Type":2,"State":0,"selected":[selected(i) for i in choices],"reference":PLANE,
            "parameters":{"kind":"restraint","restraint_type":kind,"coordinate_type":1,
                          "translation_enabled":[False,False,True],"translation":[0,0,0],
                          "rotation_enabled":[False,False,False],"rotation":[0,0,0]}}


def pressure(name,labels,value):
    return {"Name":name,"Type":1,"State":0,"selected":[selected(labels)],"reference":PLANE,
            "parameters":{"kind":"pressure","pressure_type":"swsPressureTypeUseReferenceGeometry","direction_type":1,
                          "unit":"swsStrengthUnitPascal","value":value,"nonuniform":False,"reverse_direction":False}}


def archive(root):
    root.mkdir()
    live,closed = (root/f"mesh-{stage}" for stage in ("live","reopened"))
    for mesh in (live,closed):
        mesh.mkdir()
        (mesh/"nodes.csv").write_text("id,x_m,y_m,z_m\n" + "\n".join(
            ",".join(map(str,(i,*pt))) for i,pt in COORDS.items())+"\n",encoding="ascii")
        # The first triangle deliberately uses the opposite signed corner winding.
        elements = "id,c1,c2,c3,c4,c5,c6\n1,11,13,12,17,16,15\n2,11,13,14,17,18,19\n"
        for name in ("elements.csv","elements-native.csv"):
            (mesh/name).write_text(elements,encoding="ascii")
    (root/"source.sldprt").write_bytes(b"fixture CAD")
    (root/"mesh.cwr").write_bytes(b"fixture CWR")
    props = {k:{"value":v,"temperature_curve":False} for k,v in (("EX",2e8),("NUXY",.3),("DENS",1000.))}
    left,right = (11,14,19),(12,13,16)
    study = {"study":"frequencies","configuration":"Default","analysis_type":1,"mesh_type":2,"mesh_quality":1}
    definition = study | {
        "materials":[{"State":0,"Name":"thin shell","Formulation":0,"ShellOffsetOption":0,"ShellThickness":.025,
                      "ShellUnit":2,"entities":[{"kind":"face","surface":"plane","normal":[0,0,1],
                                                 "box_m":[0,0,0,1,1,0],"area_m2":1.}],
                      "material":{"model_type":0,"properties_SI":props}}],
        "options":{"UseSoftSpring2":False,"ThermalResults":0},
        "boundaries":[restraint("XZ slide","swsRestraintTypeReferenceGeometry",[left,right]),
                      restraint("grips","swsRestraintTypeImmovable",[(11,12,15),(14,13,18)]),
                      pressure("left",left,20000.),pressure("right",right,-20000.)],
    }
    config = {"solver":"swsSolverTypeAutomatic","soft_spring":False,"CheckFlowPressure2":False,
              "shells":[{"Name":"thin shell","sides":[{"cad_normal":[0,0,1],"side":"swsMeshShellNormalTopFace"}]}]}
    for name in ("definition.json","definition-reopened-shell.json"):
        write(root/name,definition)
    for name in ("shell-options.json","shell-options-reopened.json"):
        write(root/name,config)
    write(root/"modal-run.json",study|{
        "mesh_scale":1,"model":"source.sldprt","model_sha256":digest(root/"source.sldprt"),
        "cwr":"mesh.cwr","cwr_sha256":digest(root/"mesh.cwr"),
        "reopened":{"nodes":len(COORDS),"elements":2,"nodes_sha256":digest(closed/"nodes.csv"),
                    "elements_sha256":digest(closed/"elements.csv")},
        "shell_prestress":{"live_definition_sha256":digest(root/"definition.json"),
                           "reopened_definition_sha256":digest(root/"definition-reopened-shell.json"),
                           "native_results_present":False,
                           "full_live_elements_sha256":digest(live/"elements-native.csv"),
                           "full_reopened_elements_sha256":digest(closed/"elements-native.csv")},
        "shell_options":{"live_sha256":digest(root/"shell-options.json"),
                         "reopened_sha256":digest(root/"shell-options-reopened.json")},
    })
    return {"signed_directions":{"left":[1,0,0],"right":[-1,0,0]},"provenance":"Fixture axes and signed pressures."}


class ShellPrestressTests(unittest.TestCase):
    def test_signed_edge_integration_and_tangent_control(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)/"native"
            card=archive(root)
            model=transfer(root,digest(root/"modal-run.json"),card)
            self.assertAlmostEqual(model.proof["mass_kg"],25.)
            self.assertEqual(model.proof["rigid_restraint_rank"],6)
            self.assertEqual(model.proof["geometry"]["native_triangle_winding_negative_Z_count"],1)
            self.assertEqual(model.fixed[model.ids.index(19)],{3})
            self.assertEqual(model.fixed[model.ids.index(15)],{1,2,3})
            for i,expected in ((11,500/6),(14,500/6),(19,500*2/3),(16,-500*2/3)):
                self.assertAlmostEqual(model.load[model.ids.index(i),0],expected)
            np.testing.assert_allclose(model.load.sum(axis=0),0.,atol=1e-10)
            np.testing.assert_allclose(model.proof["applied_moment_about_node_centroid_N_m"],0.,atol=1e-10)
            self.assertIn("*STEP,PERTURBATION\n*FREQUENCY",deck(model,8,True))
            self.assertIn("*STEP,NLGEOM\n*STATIC",deck(model,8,False))
            self.assertNotIn("PERTURBATION",deck(model,8,False))

    def test_rejects_conflicting_signed_direction_and_missing_edge_node(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)/"native"
            card=archive(root)
            card["signed_directions"]["right"]=[1,0,0]
            with self.assertRaisesRegex(ValueError,"signed Direction 1"):
                transfer(root,digest(root/"modal-run.json"),card)
            card["signed_directions"]["right"]=[-1,0,0]
            payload=read(root/"modal-run.json")
            definition=read(root/"definition.json")
            definition["boundaries"][-1]["selected"][0]["nodes"].pop()
            for stage,name in (("live","definition.json"),("reopened","definition-reopened-shell.json")):
                write(root/name,definition)
                payload["shell_prestress"][f"{stage}_definition_sha256"]=digest(root/name)
            write(root/"modal-run.json",payload)
            with self.assertRaisesRegex(ValueError,"geometric edge node sets differ"):
                transfer(root,digest(root/"modal-run.json"),card)

    def test_mixed_frd_components_and_preload_phase(self):
        with TemporaryDirectory() as directory:
            frd=Path(directory)/"mixed.frd"
            def field(name,values,labels):
                declared=len(labels)
                return (f" -4  {name}  {declared}  1\n"+
                        "".join(f" -5  {label}\n" for label in labels)+
                        f" -1{41:10d}"+"".join(f"{n:12.5E}" for n in values)+"\n -3\n")
            frd.write_text(
                "  100CL  101 1.0 1 0 1 1\n"+field("DISP",[.01,0,0],["D1","D2","D3","ALL"])+
                field("ERROR",[7.2],["STR(%)"])+
                "    1PMODE 1\n  100CL 100 4.2 1 2 1MODAL 1\n"+
                field("DISP",[0,0,.4],["D1","D2","D3","ALL"])+
                field("STRESS",list(range(1,7)),["SXX","SYY","SZZ","SXY","SYZ","SZX"]),encoding="ascii")
            result={(mode,name):values[41] for mode,name,values in read_ascii_frd_fields(
                frd,{"ERROR":1,"DISP":3,"STRESS":6})}
            self.assertEqual(result[None,"DISP"],[.01,0,0])
            self.assertEqual(result[None,"ERROR"],[7.2])
            self.assertEqual(result[1,"STRESS"],list(range(1,7)))
            self.assertEqual(shapes(frd),{1:{41:[0,0,.4]}})


if __name__=="__main__":
    unittest.main()
