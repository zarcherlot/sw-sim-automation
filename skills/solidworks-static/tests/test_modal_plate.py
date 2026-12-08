import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
from scipy.linalg import eigh
from scipy.sparse.linalg import eigsh, spsolve

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from modal_plate import native_layers, navier_fundamental_check, plate_operators, probe_operator, restraint_sets
from steady_shell_thermal import load_mesh


def rectangle():
    nx,ny = 8,4
    coords = {}
    cells = []
    for j in range(ny):
        for i in range(nx):
            x,y = 2*i,2*j
            ll,lr,ur,ul = (x,y),(x+2,y),(x+2,y+2),(x,y+2)
            for corners in ((ll,lr,ur),(ul,ur,ll)):
                mids = [tuple((np.array(p)+q)//2) for p,q in zip(corners,corners[1:]+corners[:1])]
                # IDs are noncontiguous. Midsides are scrambled to exercise native reordering.
                row = [coords.setdefault(p,13001-3*len(coords)) for p in (*corners,mids[1],mids[2],mids[0])]
                cells.append(row)
    node_csv = ["id,x_m,y_m,z_m"]
    for (x,y),idx in reversed(coords.items()):
        node_csv.append(f"{idx},{2.5+x/(2*nx)*4},{-7+y/(2*ny)*2},0.7")
    elem_csv = ["id,n1,n2,n3,n4,n5,n6"]
    elem_csv.extend(",".join(map(str,[i+1,*row])) for i,row in enumerate(cells))
    mesh = load_mesh("\n".join(node_csv).encode(), "\n".join(elem_csv).encode(), 1e-8)
    x,y = mesh.xyz[:,:2].T
    x_edge = (x == 2.5) | (x == 6.5)
    y_edge = (y == -7) | (y == -5)
    masks = {"rx_on_x_edges":x_edge,"ry_on_y_edges":y_edge,"uz_perimeter":x_edge|y_edge,
             "ux_uy_rz_full":np.ones(len(x),bool),"pressure_full":np.ones(len(x),bool)}
    dofs = {"rx_on_x_edges":[False,False,False,True,False,False],
            "ry_on_y_edges":[False,False,False,False,True,False],
            "uz_perimeter":[False,False,True,False,False,False],
            "ux_uy_rz_full":[True,True,False,False,False,True]}
    selections = []
    for role, mask in masks.items():
        selected = {"ids":mesh.ids[mask].tolist()}
        if role == "pressure_full":
            selected["geometry"] = {"normal":[0,0,1]}
            parameters = dict(kind="pressure",pressure_type="swsPressureTypeNormal",unit_code=0,
                              nonuniform=False,reverse_direction=False,value=3100.0)
        else:
            parameters = dict(kind="restraint",restraint_type="swsRestraintTypeReferenceGeometry",
                              coordinate_type=1,translation_enabled=dofs[role][:3],
                              rotation_enabled=dofs[role][3:],translation=[0,0,0],rotation=[0,0,0])
        selections.append({"Name":role,"Type":1 if role=="pressure_full" else 2,"State":0,
                           "sel":[selected],"parameters":parameters})
    return mesh,selections,{k:k for k in masks},coords[(nx,ny)]


class ThickPlateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mesh,cls.selections,cls.names,cls.probe = rectangle()
        cls.plate = {"young_Pa":70e9,"poisson":.22,"density_kg_m3":2700.,"thickness_m":.5,
                     "shear_factor":.8,"pressure_global_z_Pa":-3100.}
        cls.k,cls.mass,cls.f,cls.area,dofs,elastic = plate_operators(cls.mesh,cls.plate)
        cls.free,_ = restraint_sets(cls.mesh,json.dumps(cls.selections),cls.names,1e-8,-3100.0)
        cls.op,_,_ = probe_operator(cls.mesh,cls.probe,dofs,cls.area,elastic,.5)

    def test_rectangular_first_navier_frequency_and_force_balance(self):
        # The first sinusoidal bending wave couples w to a single rotation parallel to its wavevector.
        k2 = (np.pi/4)**2 + (np.pi/2)**2
        p=self.plate
        h,nu,young,rho = (p[k] for k in ("thickness_m","poisson","young_Pa","density_kg_m3"))
        s = p["shear_factor"]*young*h/(2*(1+nu))
        d = young*h**3/(12*(1-nu**2))
        expected=eigh([[s*k2,s*np.sqrt(k2)],[s*np.sqrt(k2),s+d*k2]],np.diag([rho*h,rho*h**3/12]),eigvals_only=True)[0]
        kf=self.k[self.free][:,self.free]
        mf=self.mass[self.free][:,self.free]
        values,vectors=eigsh(kf,k=1,M=mf,sigma=0,which="LM")
        first=values[0]
        control = navier_fundamental_check(self.mesh,p,self.free,self.mass,np.sqrt(first),vectors[:,0])
        np.testing.assert_allclose(control["spans_xy_m"], [4., 2.])
        self.assertAlmostEqual(control["frequency_Hz"], np.sqrt(expected)/(2*np.pi), places=9)
        self.assertAlmostEqual(control["first_FE_relative_frequency_difference"], np.sqrt(first/expected)-1, places=12)
        self.assertGreater(control["transverse_mass_MAC"], .99)
        self.assertLess(abs(np.sqrt(first/expected)-1),0.004)
        np.testing.assert_allclose(self.mass[::3,::3].sum(),8*rho*h)
        np.testing.assert_allclose(self.mass[1::3,1::3].sum(),8*rho*h**3/12)
        state=np.zeros(len(self.f))
        state[self.free]=spsolve(kf,self.f[self.free])
        self.assertLess((self.op@state)[0],0)
        reaction=self.k@state-self.f
        self.assertAlmostEqual(self.f.sum(),8*p["pressure_global_z_Pa"],places=5)
        self.assertAlmostEqual(reaction[::3].sum(),-self.f.sum(),places=5)

    def test_navier_thin_limit_and_absent_transverse_shape(self):
        plate = dict(self.plate, thickness_m=1e-7)
        h, nu = plate["thickness_m"], plate["poisson"]
        bend = plate["young_Pa"]*h**3/(12*(1-nu**2))
        k2 = (np.pi/4)**2 + (np.pi/2)**2
        thin_omega = k2*np.sqrt(bend/(plate["density_kg_m3"]*h))
        control = navier_fundamental_check(self.mesh,plate,self.free,self.mass,thin_omega,np.zeros(self.free.sum()))
        self.assertLess(abs(control["first_FE_relative_frequency_difference"]),1e-12)
        self.assertIsNone(control["transverse_mass_MAC"])

    def test_missing_selected_edge_node_fails(self):
        data=json.loads(json.dumps(self.selections))
        data[0]["sel"][0]["ids"].pop()
        with self.assertRaisesRegex(ValueError,"rx_on_x_edges"):
            restraint_sets(self.mesh,json.dumps(data),self.names,1e-8,-3100.0)

    def test_saved_boundary_records_select_the_same_dofs(self):
        rows = []
        for entry in self.selections:
            row = {key:value for key,value in entry.items() if key!="sel"}
            picked = entry["sel"][0]
            row["selected"] = [dict(picked, nodes=picked["ids"])]
            row["selected"][0].pop("ids")
            rows.append(row)
        rows.append({"Name":"suppressed feature","State":1,"selected":[]})
        free,area = restraint_sets(self.mesh,json.dumps({"boundaries":rows}),self.names,1e-8,-3100.0)
        np.testing.assert_array_equal(free,self.free)
        self.assertEqual(area,8)

    def test_names_and_nodes_cannot_replace_dofs_or_pressure(self):
        for index, change, message in (
            (0, {"rotation_enabled":[False,False,False]}, "active degrees"),
            (-1, {"reverse_direction":True}, "signed Z pressure"),
            (-1, {"kind":"force"}, "signed Z pressure"),
        ):
            with self.subTest(change=change):
                data=json.loads(json.dumps(self.selections))
                data[index]["parameters"].update(change)
                with self.assertRaisesRegex(ValueError,message):
                    restraint_sets(self.mesh,json.dumps(data),self.names,1e-8,-3100.0)

    def test_signed_fibers_radians_degrees_and_ambiguous_mapping(self):
        x,y=self.mesh.xyz[:,:2].T
        # Linear section rotation has a known, constant center curvature.
        rx,ry=.002*(y+6),.003*(x-4.5)
        p=self.plate
        plus=p["young_Pa"]*p["thickness_m"]/(2e6*(1-p["poisson"]**2))*np.array([.003-.002*p["poisson"],.003*p["poisson"]-.002])
        with tempfile.TemporaryDirectory() as directory:
            directory=Path(directory)
            def pinned(name,data):
                path=directory/(name+".csv")
                header = "id,rx_rad,ry_rad,rz_rad" if name == "rot" else "id,stress_MPa"
                np.savetxt(path,data,delimiter=",",header=header,comments="")
                return {"path":path.name,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()}
            for unit,scale,selector in (("rad",1.,"Top"),("deg",180/np.pi,"Bottom"),("rad",0.,None)):
                fields={"rotation_unit":unit,"match_rtol":1e-9,"match_atol_MPa":1e-9}
                fields["rotations"]=pinned("rot",np.column_stack((self.mesh.ids,rx*scale,ry*scale,x*0))[::-1])
                for side in ("top","bottom"):
                    sign=0 if selector is None else (1 if side==selector.lower() else -1)
                    for i,comp in enumerate(("sx","sy")):
                        fields[side+"_"+comp]=pinned(side+comp,[[self.probe,4+sign*plus[i]]])
                result=native_layers(directory,fields,self.mesh,self.op,self.probe)
                self.assertEqual(result["native_selector_for_positive_z"],selector)
                np.testing.assert_allclose(result["recovered_zplus_bending_SX_SY_MPa"],0 if selector is None else plus,atol=1e-9)
                np.testing.assert_allclose(result["membrane_half_sum_MPa"],[4,4],atol=1e-9)
                if selector is None:
                    self.assertEqual(result["matching_selectors"],["Top","Bottom"])
                if unit == "deg":
                    wrong = native_layers(directory,dict(fields,rotation_unit="rad"),self.mesh,self.op,self.probe)
                    self.assertEqual(wrong["matching_selectors"],[])


if __name__=="__main__":
    unittest.main()
