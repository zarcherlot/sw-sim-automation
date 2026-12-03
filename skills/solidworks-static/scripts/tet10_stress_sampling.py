"""Recover and compare von Mises samples from a quadratic tetrahedral displacement field."""

import argparse
import json
from pathlib import Path

import numpy as np

from solid_buckling import BATCH_SIZE, EDGES, digest, material_matrix, require, shape_gradient


MESHIO_EDGES = ((0, 1), (1, 2), (0, 2), (0, 3), (1, 3), (2, 3))
TO_REFERENCE_ORDER = np.array([0, 1, 2, 3, *(4 + MESHIO_EDGES.index(edge) for edge in EDGES)])
STRESS_COMPONENTS = ("xx", "yy", "zz", "xy", "yz", "xz")
UNIT_BARYCENTRICS = np.eye(4)
SAMPLES = np.vstack((UNIT_BARYCENTRICS, [(UNIT_BARYCENTRICS[i] + UNIT_BARYCENTRICS[j]) / 2 for i, j in EDGES],
                     np.full((1, 4), 0.25)))
SHAPE_GRADIENTS = np.stack([shape_gradient(sample) for sample in SAMPLES])


def von_mises(components):
    normals = components[..., :3]
    dev = normals - normals.mean(axis=-1, keepdims=True)
    return np.sqrt(1.5 * (np.sum(dev**2, axis=-1) + 2 * np.sum(components[..., 3:]**2, axis=-1)))


def recover(points, cells, displacement, young_mpa, poisson):
    """Recover node tensors from the as-meshed geometry and fixed displacement in mm."""
    points = np.asarray(points, dtype=float)
    cells = np.asarray(cells)
    displacement = np.asarray(displacement, dtype=float)
    require(points.ndim == 2 and points.shape[1] == 3 and displacement.shape == points.shape and
            np.isfinite(points).all() and np.isfinite(displacement).all(), "Expected finite N-by-3 points and displacement")
    require(cells.ndim == 2 and cells.shape[1] == 10 and len(cells) > 0 and cells.dtype.kind in "iu" and
            cells.min() >= 0 and cells.max() < len(points), "Expected zero-based integer Tet10 indices")
    require(np.all(np.diff(np.sort(cells, axis=1), axis=1) > 0), "A Tet10 repeats a point")
    counts = np.bincount(cells.ravel().astype(np.intp), minlength=len(points))
    require(np.all(counts > 0), "A point has no incident tetrahedron")

    stiffness = material_matrix(young_mpa, poisson)
    tensor_sum = np.zeros((len(points), 6))
    equivalent_sum = np.zeros(len(points))
    raw_peak = {"value_MPa": -1.0}
    for start in range(0, len(cells), BATCH_SIZE):
        batch = cells[start:start + BATCH_SIZE, TO_REFERENCE_ORDER]
        flattened = batch.ravel()
        coordinates = points[batch] - points[batch[:, :1]]
        element_u = displacement[batch] - displacement[batch[:, :1]]
        jacobian = np.einsum("eai,qar->eqir", coordinates, SHAPE_GRADIENTS, optimize=True)
        corner_det = np.linalg.det(coordinates[:, 1:4])
        sample_det = np.linalg.det(jacobian)
        require(np.isfinite(sample_det).all() and
                np.all(sample_det * np.sign(corner_det)[:, None] > 0),
                "A Tet10 Jacobian is singular or reverses orientation at a checked sample")
        grad_ref = np.einsum("eai,qar->eqir", element_u, SHAPE_GRADIENTS[:10], optimize=True)
        grad_u = np.linalg.solve(jacobian[:, :10].swapaxes(-1, -2), grad_ref.swapaxes(-1, -2)).swapaxes(-1, -2)
        engineering_shear = grad_u[..., [0, 1, 2], [1, 2, 0]] + grad_u[..., [1, 2, 0], [0, 1, 2]]
        strain = np.concatenate((np.diagonal(grad_u, axis1=-2, axis2=-1), engineering_shear), axis=-1)
        stress = strain @ stiffness.T
        local_mises = von_mises(stress)
        require(np.isfinite(local_mises).all(), "Nonfinite sampled von Mises stress")
        np.add.at(tensor_sum, flattened, stress.reshape(-1, 6))
        np.add.at(equivalent_sum, flattened, local_mises.ravel())
        element, local = np.unravel_index(local_mises.argmax(), local_mises.shape)
        if local_mises[element, local] > raw_peak["value_MPa"]:
            node = int(batch[element, local])
            raw_peak = {"value_MPa": float(local_mises[element, local]), "point_index": node,
                        "xyz_mm": points[node].tolist(), "element_index": start + int(element),
                        "local_index": int(TO_REFERENCE_ORDER[local])}

    tensor_mean = tensor_sum / counts[:, None]
    return {"stress": tensor_mean, "incident_elements": counts, "tensor_mean_then_von_mises": von_mises(tensor_mean),
            "von_mises_then_scalar_mean": equivalent_sum / counts, "max_unaveraged_element_node": raw_peak}


def node_peak(points, values, indices=None):
    index = int(values.argmax() if indices is None else indices[values[indices].argmax()])
    return {"value_MPa": float(values[index]), "point_index": index, "xyz_mm": points[index].tolist()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("field", type=Path, help="NPZ with points, cells (meshio Tet10 order), and displacement in mm")
    parser.add_argument("--young-mpa", type=float, required=True)
    parser.add_argument("--poisson", type=float, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with np.load(args.field, allow_pickle=False) as field:
        points, cells = field["points"], field["cells"]
        fields = recover(points, cells, field["displacement"], args.young_mpa, args.poisson)
    tensor_von = fields["tensor_mean_then_von_mises"]
    result = {
        "source": {"path": args.field.resolve().as_posix(), "sha256": digest(args.field)},
        "material": {"young_MPa": args.young_mpa, "poisson": args.poisson},
        "point_index_basis": "zero-based input rows",
        "jacobian_check_samples": "ten reference nodes and the centroid of each Tet10",
        "mesh": {"nodes": len(points), "elements": len(cells)},
        "tensor_mean_then_von_mises": node_peak(points, tensor_von),
        "von_mises_then_scalar_mean": node_peak(points, fields["von_mises_then_scalar_mean"]),
        "max_unaveraged_element_node": fields["max_unaveraged_element_node"],
        "corner_nodes_only_after_tensor_mean": node_peak(points, tensor_von, np.unique(cells[:, :4])),
    }
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
