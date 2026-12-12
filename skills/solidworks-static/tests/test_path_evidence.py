from pathlib import Path
import sys
import unittest
import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from path_evidence import cyclic_bar, heat_balance, increments, transfer


class StateContinuity(unittest.TestCase):
    def test_material_tangent_work_and_history(self):
        def path(q):
            return cyclic_bar([0,.2,1,3,4],[0,.0001,q,0,-q],200000,300,2000)
        records = path(.003)
        numerical = (path(.003001)[1]["stress_MPa"]-path(.002999)[1]["stress_MPa"])/.000002
        self.assertAlmostEqual(numerical,records[1]["tangent_MPa"],places=6)
        self.assertTrue(np.all(np.diff([r["dissipated_MPa"] for r in records])>=0))
        self.assertLess(records[2]["stress_MPa"],0)
        start = (0,records[0]["prior_sha256"])
        end = (4,records[-1]["state_sha256"])
        for key,val in (("accepted",False),("prior_sha256","0"*64),("from",.1)):
            rows = records.copy()
            rows[1] = dict(rows[1],**{key:val})
            with self.assertRaises(ValueError):
                increments(start,rows,end)

    def test_storage_and_both_sides_of_thermal_contact(self):
        t = [0,1,3]
        heat = [[3,1],[5,3],[9,7]]
        transfers = [(0,1,[-2]*3,[2]*3)]
        heat_balance(t,heat,[[4,0]]*3,transfers,1e-10,1e-10)
        with self.assertRaises(ValueError):
            heat_balance(t,heat,[[4,0]]*3,[(0,1,[-2]*3,[-2]*3)],1e-10,1e-10)
        heat[1] = [7,1]
        with self.assertRaises(ValueError):
            heat_balance(t,heat,[[4,0]]*3,transfers,1e-10,1e-10)

    def test_relative_phase(self):
        t = np.arange(1024)/256
        phases = 16*np.pi*t
        r = transfer(t,np.sin(phases),2*np.cos(phases),[2,20])
        self.assertAlmostEqual(r["amplitude_ratio"],2,places=5)
        self.assertAlmostEqual(r["phase_rad"],np.pi/2,places=5)
        with self.assertRaises(ValueError):
            transfer(t[::-1],np.sin(phases),np.cos(phases),[2,20])
