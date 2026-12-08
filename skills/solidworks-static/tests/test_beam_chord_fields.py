import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from beam_chord_fields import audit
from ccx_static_evidence import digest


class BeamChordFieldTest(unittest.TestCase):
    def test_rotated_axial_chain_and_tampered_field(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            start = np.array([2., -1., 3.])
            tangent = np.array([1., 2., 2.]) / 3
            transverse = np.array([2., -1., 0.]) / np.sqrt(5)
            stations = np.array([0., .3, .7])
            reference = start + stations[:, None] * tangent
            node_ids = np.array([7, 4, 3])
            guides = (reference[:-1] + reference[1:]) / 2 + transverse
            mesh = root / "nodes.csv"
            np.savetxt(mesh, np.c_[np.r_[node_ids, [1, 8]], np.vstack((reference, guides))], delimiter=",")
            connectivity = root / "elements.csv"
            np.savetxt(connectivity, [[10,3,4,8],[5,4,7,1]], fmt="%d", delimiter=",")
            f = np.array([0., 3., 7.])
            rigidity = 700.
            u = f[:, None, None] * stations[None, :, None] / rigidity * tangent
            q = np.zeros((len(f), len(stations), 4))
            q[..., 0] = 1
            moment = np.zeros_like(u)
            field = root / "fields.npz"
            spec = root / "request.json"

            def evaluate():
                np.savez(field, parameter=f, force_N=f[:, None]*tangent,
                         station_ids=node_ids, reference_position_m=reference,
                         displacement_m=u, relative_quaternion_wxyz=q, section_moment_Nm=moment)
                tolerances = dict(max_reference_position_gap_m=1e-10, max_moment_readback_gap_Nm=1e-10,
                                  max_interval_translation_gap_m=1e-10, max_interval_rotation_gap_rad=1e-10,
                                  stored_root_displacement_m=1e-10, stored_root_rotation_rad=1e-10,
                                  max_quaternion_norm_gap=1e-10, final_work_energy_relative_gap=1e-8)
                request = {
                    "schema_version": 1, "clamped_node": 7, "loaded_node": 3,
                    "section_force_stiffness_N": [100.,150.,rigidity],
                    "section_moment_stiffness_Nm2": [10.,50.,24.], "limits": tolerances,
                }
                for name, path in (("nodes", mesh), ("elements", connectivity), ("fields", field)):
                    request[name] = {"path": path.name, "sha256": digest(path)}
                spec.write_text(json.dumps(request), encoding="utf-8")
                return audit(spec)

            record = evaluate()
            self.assertTrue(record["passed"], record["checks"])
            self.assertEqual(record["sections_checked"], 9)
            self.assertEqual(record["orientation_nodes_excluded_from_fields"], 2)
            last = record["history"][-1]
            self.assertAlmostEqual(last["section_energy_J"], .5 * f[-1]**2 * stations[-1] / rigidity)
            self.assertAlmostEqual(last["section_energy_J"], last["applied_end_force_work_J"])
            u[-1, 1] += .01 * transverse
            self.assertFalse(evaluate()["checks"]["max_interval_translation_gap_m"]["passed"])


if __name__ == "__main__":
    unittest.main()
