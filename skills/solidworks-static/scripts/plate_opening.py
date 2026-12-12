"""Geometry and stress recovery for a rectangular membrane with one circular opening."""
from dataclasses import dataclass

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import spsolve


def check_opening(xy, triangles, width, length, diameter, center, tolerance):
    """Check the declared local frame before forming a section or solving the mesh."""
    xy = np.asarray(xy, float)
    tri = np.asarray(triangles)
    params = np.asarray([width, length, diameter, *center, tolerance], float)
    if (params.shape != (6,) or not np.isfinite(params).all() or min(width, length, diameter, tolerance) <= 0
            or np.any(2*np.abs(center)+diameter >= np.array([width, length]))
            or xy.ndim != 2 or xy.shape[1] != 2 or not np.isfinite(xy).all() or tri.ndim != 2
            or tri.shape[1] != 3 or not np.issubdtype(tri.dtype, np.integer) or not len(tri)
            or not np.array_equal(np.unique(tri), np.arange(len(xy)))):
        raise ValueError("Invalid plate dimensions or disconnected nodes")
    edges = np.sort(np.concatenate([tri[:, [0,1]], tri[:, [1,2]], tri[:, [2,0]]]), axis=1)
    edges, counts = np.unique(edges, axis=0, return_counts=True)
    if counts.max() > 2 or np.any(edges[:, 0] == edges[:, 1]) or len(xy)-len(edges)+len(tri) != 0:
        raise ValueError("Expected manifold annular topology")
    boundary = edges[counts == 1]
    degree = np.bincount(boundary.ravel())
    if not np.all(degree[degree > 0] == 2):
        raise ValueError("Broken or branching boundary")
    limits = np.array([width, length])/2
    if np.any(np.abs(xy) > limits + tolerance):
        raise ValueError("Nodes outside the approved plate")
    outer = np.zeros(len(boundary), bool)
    for dim in (0,1):
        for sign in (-1,1):
            side = (np.abs(xy[boundary,dim] - sign*limits[dim]) <= tolerance).all(axis=1)
            spans = np.sort(xy[boundary[side],1-dim], axis=1)
            spans = spans[np.argsort(spans[:,0])]
            if (not len(spans) or abs(spans[0,0]+limits[1-dim]) > tolerance
                    or abs(spans[-1,1]-limits[1-dim]) > tolerance
                    or np.any(np.abs(spans[1:,0]-spans[:-1,1]) > tolerance)):
                raise ValueError("Incomplete plate side")
            outer |= side
    inside = boundary[~outer]
    ids = np.unique(inside)
    if len(ids) < 6 or len(ids) != len(inside):
        raise ValueError("No complete inner ring")
    x, y = (xy[ids]-center).T
    order = ids[np.argsort(np.arctan2(y,x))]
    expected = np.sort(np.column_stack((order,np.roll(order,-1))),axis=1)
    if set(map(tuple,expected)) != set(map(tuple,inside)):
        raise ValueError("Non-cyclic or multiple apertures")
    fitted, _, rank, _ = np.linalg.lstsq(np.column_stack((2*x,2*y,np.ones(len(x)))), x*x+y*y, rcond=None)
    radius = np.hypot(x-fitted[0], y-fitted[1])
    if (rank != 3 or np.linalg.norm(fitted[:2]) > tolerance or
            np.max(np.abs(2*radius-diameter)) > tolerance or
            np.min(np.linalg.norm(xy-center,axis=1)) < diameter/2-tolerance):
        raise ValueError("Opening diameter, center or circularity differs from the approved input")
    return dict(center_mm=(np.asarray(center)+fitted[:2]).tolist(), diameter_mm=2*radius.mean(), nodes=len(ids))


def area_weighted_tensor(triangles, areas, tensors, count):
    """Project element-constant stresses, within one homogeneous continuous region."""
    areas, tensors = np.asarray(areas), np.asarray(tensors)
    triangles = np.asarray(triangles)
    if (tensors.ndim != 2 or areas.shape != (len(tensors),) or triangles.shape != (len(areas),3)
            or not np.isfinite(tensors).all() or not np.isfinite(areas).all() or np.any(areas <= 0)
            or not np.array_equal(np.unique(triangles),np.arange(count))):
        raise ValueError("Incomplete field or invalid area")
    nodes = triangles.ravel()
    weights = np.repeat(areas,3)
    mass = np.bincount(nodes, weights)
    return np.column_stack([np.bincount(nodes, weights*np.repeat(s,3))/mass for s in tensors.T])


@dataclass
class Solution:
    s1_mpa: np.ndarray
    xy_mm: np.ndarray
    triangles: np.ndarray
    u_mm: np.ndarray
    stresses_at_centroids_mpa: np.ndarray
    nodal_stress_components_mpa: np.ndarray
    reactions_n: np.ndarray
    upper: np.ndarray
    lower: np.ndarray
    nominal_net_mpa: float
    nominal_gross_mpa: float


def _stiffness(xy, triangles, thickness, young, nu):
    x, y = xy[triangles].transpose(2, 0, 1)
    twice_area = (x[:, 1] - x[:, 0]) * (y[:, 2] - y[:, 0]) - (x[:, 2] - x[:, 0]) * (y[:, 1] - y[:, 0])
    if np.any(twice_area == 0):
        raise ValueError("mesh has zero-area triangles")
    area = 0.5 * np.abs(twice_area)
    first, second = [1, 2, 0], [2, 0, 1]
    dx = (y[:, first] - y[:, second]) / twice_area[:, None]
    dy = (x[:, second] - x[:, first]) / twice_area[:, None]
    strain = np.zeros((len(triangles), 3, 6))
    strain[:, 0, 0::2] = strain[:, 2, 1::2] = dx
    strain[:, 1, 1::2] = strain[:, 2, 0::2] = dy
    material = young / (1 - nu * nu) * np.array([[1, nu, 0], [nu, 1, 0], [0, 0, (1 - nu) / 2]])
    stress = material @ strain
    local = (strain.transpose(0, 2, 1) @ stress) * (thickness * area)[:, None, None]
    dofs = (2 * triangles[..., None] + np.arange(2)).reshape(-1, 6)
    rows, cols = np.broadcast_arrays(dofs[..., None], dofs[:, None, :])
    n = 2 * len(xy)
    matrix = coo_matrix((local.ravel(), (rows.ravel(), cols.ravel())), shape=(n, n)).tocsr()
    return matrix, dofs, stress, area


def _axial_load(matrix, xy, force, width, length):
    tolerance = 2e-6 * max(width, length)
    upper = np.flatnonzero(np.abs(xy[:, 1] - length / 2) <= tolerance)
    lower = np.flatnonzero(np.abs(xy[:, 1] + length / 2) <= tolerance)
    corner = lower[np.abs(xy[lower, 0] + width / 2) <= tolerance]
    if len(upper) < 2 or len(lower) < 2 or len(corner) != 1:
        raise ValueError("Cannot bind the end edges and lower-left corner")

    n = matrix.shape[0]
    upper_axial = 2 * upper + 1
    fixed = np.r_[2 * lower + 1, 2 * corner]
    independent = np.ones(n, dtype=bool)
    independent[np.r_[fixed, upper_axial[1:]]] = False
    columns = np.full(n, -1)
    columns[independent] = np.arange(np.count_nonzero(independent))
    columns[upper_axial[1:]] = columns[upper_axial[0]]
    free = np.flatnonzero(columns >= 0)
    # The upper axial DOFs share one column. Its applied force is the full F_N.
    transform = coo_matrix(
        (np.ones(len(free)), (free, columns[free])),
        shape=(n, np.count_nonzero(independent)),
    ).tocsr()
    reduced = (transform.T @ matrix @ transform).tocsc()
    rhs = np.zeros(reduced.shape[0])
    rhs[columns[upper_axial[0]]] = force
    displacement = transform @ spsolve(reduced, rhs, permc_spec="MMD_AT_PLUS_A", use_umfpack=False)
    if not np.isfinite(displacement).all():
        raise ValueError("membrane system did not produce finite displacements")
    return displacement, (matrix @ displacement).reshape(-1, 2), upper, lower


def _recover_nodal_stress(triangles, area, centroid_stress, n):
    # Consistent L2 projection of the element-constant tensor onto nodal P1.
    rows, cols = np.broadcast_arrays(triangles[..., None], triangles[:, None, :])
    local = (area / 12)[:, None, None] * (np.ones((3, 3)) + np.eye(3))
    mass = coo_matrix((local.ravel(), (rows.ravel(), cols.ravel())), shape=(n, n)).tocsc()
    rhs = np.zeros((n, 3))
    values = (area / 3)[:, None] * centroid_stress
    for indices in triangles.T:
        np.add.at(rhs, indices, values)
    return spsolve(mass, rhs, permc_spec="MMD_AT_PLUS_A", use_umfpack=False)


def solve(points, triangles, *, origin_mm, width_axis, load_axis, width, length, thickness, center,
          diameter, force, young, nu, tolerance_mm, recovery):
    """Plane stress, equal axial displacement at loaded end, free lateral contraction."""
    basis = np.asarray([width_axis, load_axis], float)
    if (basis.shape != (2,3) or not np.allclose(basis @ basis.T, np.eye(2), atol=1e-10, rtol=0)
            or not np.isfinite([young, nu, force, thickness]).all() or min(young, force, thickness) <= 0
            or not -1 < nu < .5 or recovery not in ("area", "consistent")):
        raise ValueError("Unsupported plate frame, material, loading or stress recovery")
    local = np.asarray(points, float)-origin_mm
    if not np.all(np.abs(local @ np.cross(*basis)) <= tolerance_mm):
        raise ValueError("Non-planar membrane mesh")
    xy = local @ basis.T
    triangles = np.asarray(triangles)
    check_opening(xy, triangles, width, length, diameter, center, tolerance_mm)
    matrix, dofs, stress, area = _stiffness(xy, triangles, thickness, young, nu)
    u, reaction, upper, lower = _axial_load(matrix, xy, force, width, length)
    loads = reaction[[*upper,*lower]]
    if (not np.isfinite(loads).all() or
            max(abs(reaction[upper,1].sum()-force), abs(reaction[lower,1].sum()+force),
                np.linalg.norm(loads.sum(axis=0))) > force*1e-6):
        raise ValueError("Unbalanced membrane reactions")
    centroid_stress = (stress @ u[dofs, None])[:, :, 0]
    project = area_weighted_tensor if recovery == "area" else _recover_nodal_stress
    nodal = project(triangles, area, centroid_stress, len(xy))
    sx, sy, shear = nodal.T
    s1 = 0.5 * (sx + sy) + np.hypot(0.5 * (sx - sy), shear)
    return Solution(
        s1, xy, triangles, u.reshape(-1, 2), centroid_stress, nodal, reaction, upper, lower,
        force / ((width - diameter) * thickness), force / (width * thickness),
    )
