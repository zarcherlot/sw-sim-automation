"""Elastic buckling on an exported, straight-sided Tet10 static solid mesh."""

import argparse
import hashlib
import json
from itertools import combinations
from pathlib import Path

import numpy as np
import scipy
from scipy import sparse
from scipy.linalg import eigh
from scipy.sparse.linalg import LinearOperator, eigsh, splu


EDGES = tuple(combinations(range(4), 2))
TRIANGLES = np.array(list(combinations(range(4), 3)))
TRIANGLE_MIDS = np.array([[4 + EDGES.index(edge) for edge in combinations(face, 2)] for face in TRIANGLES])
BARYCENTRIC_GRADIENTS = np.array([[-1., -1., -1.], [1., 0., 0.], [0., 1., 0.], [0., 0., 1.]])
# Degree-three rule with weights normalized to the physical volume.
QUADRATURE = [(np.full(4, 0.25), -0.8)] + [(np.full(4, 1/6) + np.eye(4)[i]/3, 0.45) for i in range(4)]
# Integrals of the quadratic shape functions as fractions of tetrahedron volume.
BODY_FORCE_WEIGHTS = np.array([-1/20]*4 + [1/5]*6)
BATCH_SIZE = 2048


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def load_mesh(path, expected):
    require(digest(path) == expected.lower(), 'Mesh record SHA-256 differs')
    manifest = json.loads(path.read_text(encoding='utf-8'))
    require(manifest['schema'] == 'solid-static-tet10/1' and manifest['step'] == 1, 'Expected a static Tet10 export')
    nodes_path = path.with_name('nodes.csv')
    elements_path = path.with_name('tet10.csv')
    for file, field in [(nodes_path, 'nodes_sha256'), (elements_path, 'tet10_sha256')]:
        require(digest(file) == manifest[field], f'{file.name} SHA-256 differs')
    ids, xyz, element_ids, tet, precision = read_tet10_tables(nodes_path, elements_path)
    require(len(ids) == manifest['node_count'] and len(element_ids) == manifest['element_count'],
            'Mesh table counts differ')
    manifest['coordinate_precision_audit'] = precision
    return manifest, ids, xyz, tet


def read_tet10_tables(nodes_path, elements_path):
    """Read native IDs, mm coordinates and straight Tet10 connectivity in canonical edge order."""
    nodes = np.loadtxt(nodes_path, delimiter=',', skiprows=1, ndmin=2)
    raw_elements = np.loadtxt(elements_path, delimiter=',', skiprows=1, ndmin=2)
    require(len(nodes) and len(raw_elements) and nodes.shape[1] == 4 and raw_elements.shape[1] == 11,
            'Expected id,x_mm,y_mm,z_mm and id,n1,...,n10 tables')
    require(np.isfinite(raw_elements).all() and (raw_elements >= 1).all()
            and (raw_elements <= np.iinfo(np.int32).max).all()
            and np.equal(raw_elements, np.trunc(raw_elements)).all(), 'Invalid native connectivity ID')
    elements = raw_elements.astype(np.int32)
    require(np.isfinite(nodes).all(), 'Non-finite mesh coordinate')
    nodes = nodes[np.argsort(nodes[:, 0])]
    raw_ids, xyz = nodes[:, 0], nodes[:, 1:]
    ids = raw_ids.astype(np.int32)
    require(np.array_equal(raw_ids, ids) and ids[0] > 0 and np.all(np.diff(ids) > 0), 'Invalid native node IDs')
    require((elements[:, 0] > 0).all() and np.unique(elements[:, 0]).size == len(elements), 'Invalid native element IDs')
    tet = locate_ids(ids, elements[:, 1:])
    require((np.diff(np.sort(tet, axis=1), axis=1) != 0).all(), 'A tetrahedron repeats a node')
    require(np.unique(tet).size == len(xyz), 'The mesh contains unused nodes')
    return ids, xyz, elements[:, 0], tet, order_straight_tet10(xyz, tet)


def order_straight_tet10(xyz, tet):
    """Order midside nodes in place using the millimetre coordinates and report the check."""
    max_abs_by_axis = np.abs(xyz).max(axis=0)
    coord_tol = max(1e-8, 1e-7 * max_abs_by_axis.max())
    restored = (xyz / 1000).astype(np.float32).astype(np.float64) * 1000
    float32_metres = bool(np.allclose(xyz, restored, rtol=4 * np.finfo(np.float64).eps, atol=0))
    if float32_metres:
        # The averaged endpoint errors and the midside error together can reach
        # one relative single-precision epsilon per axis.
        component_bound = np.finfo(np.float32).eps * max_abs_by_axis
        coord_tol = max(coord_tol, float(np.linalg.norm(component_bound)))
    max_midpoint_deviation = 0.0
    for start in range(0, len(tet), BATCH_SIZE):
        batch = tet[start:start + BATCH_SIZE]
        corners = xyz[batch[:, :4]]
        expected_mid = np.stack([(corners[:, i] + corners[:, j]) / 2 for i, j in EDGES], axis=1)
        native_mid = xyz[batch[:, 4:]]
        delta = np.linalg.norm(expected_mid[:, :, None, :] - native_mid[:, None, :, :], axis=3)
        order = delta.argmin(axis=2)
        max_midpoint_deviation = max(max_midpoint_deviation, float(delta.min(axis=2).max()))
        require((np.diff(np.sort(order, axis=1), axis=1) != 0).all() and max_midpoint_deviation <= coord_tol,
                'This analysis requires straight-sided Tet10 elements')
        batch[:, 4:] = np.take_along_axis(batch[:, 4:], order, axis=1)
    return {'float32_metres_roundtrip': float32_metres,
            'maximum_midpoint_deviation_mm': max_midpoint_deviation, 'limit_mm': float(coord_tol)}


def locate_ids(ids, values):
    result = np.searchsorted(ids, values)
    require(result.size > 0 and result.max() < len(ids) and np.array_equal(ids[result], values),
            'Mesh selection contains an unknown node ID')
    return result.astype(np.int32)


def apply_uniform_body_force(xyz, tet, density_force):
    """Integrate a constant force density over the straight Tet10 mesh."""
    density_force = np.asarray(density_force, dtype=float)
    require(density_force.shape == (3,) and np.isfinite(density_force).all() and np.linalg.norm(density_force) > 0,
            'Invalid constant body-force density')
    nodal = np.zeros_like(xyz)
    volume = 0.0
    for start in range(0, len(tet), BATCH_SIZE):
        batch = tet[start:start + BATCH_SIZE]
        corners = xyz[batch[:, :4]]
        volumes = np.abs(np.linalg.det(corners[:, 1:] - corners[:, :1])) / 6
        require(np.isfinite(volumes).all() and (volumes > 0).all(), 'Degenerate tetrahedron in body-force integration')
        volume += volumes.sum()
        integrals = (volumes[:, None] * BODY_FORCE_WEIGHTS).ravel()
        np.add.at(nodal, batch.ravel(), integrals[:, None] * density_force)
    return nodal, float(volume)


def apply_boundaries(manifest, ids, xyz, tet):
    faces = tet[:, TRIANGLES].reshape(-1, 3)
    _, first, counts = np.unique(np.sort(faces, axis=1), axis=0, return_index=True, return_counts=True)
    require(counts.max() <= 2, 'Mesh contains a nonmanifold tetrahedral face')
    boundary_faces = first[counts == 1]
    vertices = faces[boundary_faces]
    mids = tet[boundary_faces//4][:, 4:]
    mids = np.take_along_axis(mids, TRIANGLE_MIDS[boundary_faces % 4]-4, axis=1)
    constrained = np.zeros((len(ids), 3), dtype=bool)
    fixed = np.zeros(len(ids), dtype=bool)
    forces = np.zeros_like(xyz)
    loads = []
    for boundary in manifest['boundaries']:
        require(boundary.get('state_raw', 0) == 0, 'Cannot integrate a suppressed or unresolved boundary')
        if boundary['kind'] == 'body_force':
            density = boundary['density_kg_m3']
            acceleration = np.asarray(boundary['acceleration_m_s2'], dtype=float)
            density_force = np.asarray(boundary['density_force_N_mm3'], dtype=float)
            require(np.isfinite(density) and density > 0 and acceleration.shape == (3,) and np.isfinite(acceleration).all()
                    and density_force.shape == (3,) and np.allclose(density_force, 1e-9 * density * acceleration, rtol=1e-12, atol=0),
                    'Body-force density differs from the saved density and acceleration')
            nodal, volume = apply_uniform_body_force(xyz, tet, density_force)
            require(np.isclose(volume, manifest['volume_mm3'], rtol=1e-5, atol=0),
                    'Body-force integration does not cover the native CAD volume')
            forces += nodal
            loads.append({'name': boundary['name'], 'mesh_volume_mm3': volume,
                          'body_force_density_N_mm3': density_force.tolist(), 'resultant_global_N': nodal.sum(axis=0).tolist()})
            continue
        selected = locate_ids(ids, np.asarray(boundary['nodes']))
        if boundary['kind'] == 'restraint':
            dofs = boundary['components']
            require(dofs in ([0], [1], [2], [0, 1, 2]), 'Unsupported fixed/roller restraint components')
            constrained[np.ix_(selected, dofs)] = True
            if len(dofs) == 3:
                fixed[selected] = True
        else:
            require(boundary['kind'] == 'pressure', 'Unsupported load type')
            on_face = np.zeros(len(ids), dtype=bool)
            on_face[selected] = True
            on_load = on_face[vertices].all(axis=1)
            loaded_mids = mids[on_load]
            require(on_load.any() and on_face[loaded_mids].all(), 'Pressure selection does not cover Tet10 exterior faces')
            positions = xyz[vertices[on_load]]
            areas = np.linalg.norm(np.cross(positions[:, 1]-positions[:, 0], positions[:, 2]-positions[:, 0]), axis=1)/2
            require((areas > 0).all() and np.isclose(areas.sum(), boundary['area_mm2'], rtol=1e-5, atol=0),
                    'Pressure face CAD and mesh areas differ')
            traction = np.asarray(boundary['traction_MPa'])
            require(traction.shape == (3,) and np.isfinite(traction).all() and np.linalg.norm(traction) > 0, 'Invalid traction')
            # A uniform traction on a six-node triangle integrates to zero at the corners and A/3 at each edge midpoint.
            np.add.at(forces, loaded_mids.ravel(), np.repeat(areas/3, 3)[:, None]*traction)
            loads.append({'name': boundary['name'], 'mesh_area_mm2': float(areas.sum()),
                          'triangles': int(on_load.sum()), 'resultant_global_N': (areas.sum()*traction).tolist()})
    require(fixed.any() and (~constrained).any() and loads, 'Expected a fixed region, free DOFs and loading')
    return constrained, fixed, forces, loads


def material_matrix(young, poisson):
    require(np.isfinite(young) and young > 0 and -1 < poisson < 0.5, 'Invalid linear elastic constants')
    shear = young/(2*(1+poisson))
    lame = young*poisson/((1+poisson)*(1-2*poisson))
    stiffness = np.diag([2*shear]*3 + [shear]*3)
    stiffness[:3, :3] += lame
    return stiffness


def shape_gradient(barycentric):
    corners = (4*barycentric[:, None]-1)*BARYCENTRIC_GRADIENTS
    mids = [4*(barycentric[i]*BARYCENTRIC_GRADIENTS[j] + barycentric[j]*BARYCENTRIC_GRADIENTS[i]) for i, j in EDGES]
    return np.vstack((corners, mids))


REFERENCE_GRADIENTS = [(shape_gradient(barycentric), weight) for barycentric, weight in QUADRATURE]


def strain_matrix(gradient):
    strain = np.zeros((len(gradient), 6, 30))
    for axis in range(3):
        strain[:, axis, axis::3] = gradient[:, :, axis]
    for row, (a, b) in enumerate([(0, 1), (1, 2), (2, 0)], start=3):
        strain[:, row, a::3] = gradient[:, :, b]
        strain[:, row, b::3] = gradient[:, :, a]
    return strain


def stress_tensor(voigt):
    return voigt[:, [[0, 3, 5], [3, 1, 4], [5, 4, 2]]]


def assemble(xyz, tet, stiffness, displacement=None):
    geometric = displacement is not None
    width = 10 if geometric else 30
    dimension = len(xyz) if geometric else 3*len(xyz)
    matrix = sparse.csr_matrix((dimension, dimension))
    volume_sum = 0.0
    for start in range(0, len(tet), BATCH_SIZE):
        batch = tet[start:start+BATCH_SIZE]
        vertices = xyz[batch[:, :4]]
        jacobian = (vertices[:, 1:] - vertices[:, :1]).transpose(0, 2, 1)
        volume = np.abs(np.linalg.det(jacobian))/6
        require((volume > 0).all(), 'Degenerate tetrahedron')
        volume_sum += volume.sum()
        inv_jacobian = np.linalg.inv(jacobian)
        dofs = (3*batch[:, :, None]+np.arange(3, dtype=np.int32)).reshape(-1, 30)
        local = np.zeros((len(batch), width, width))
        for ref_gradient, weight in REFERENCE_GRADIENTS:
            gradient = ref_gradient @ inv_jacobian
            strain = strain_matrix(gradient)
            if geometric:
                strain_u = np.einsum('nai,ni->na', strain, displacement[dofs])
                stress = stress_tensor(strain_u @ stiffness)
                integrand = gradient @ stress @ gradient.transpose(0, 2, 1)
            else:
                integrand = strain.transpose(0, 2, 1) @ stiffness @ strain
            local += (volume*weight)[:, None, None]*integrand
        selection = batch if geometric else dofs
        rows = np.repeat(selection, width, axis=1).ravel()
        cols = np.tile(selection, (1, width)).ravel()
        matrix += sparse.coo_matrix((local.ravel(), (rows, cols)), shape=matrix.shape).tocsr()
    # Symmetrize roundoff before applying the symmetric generalized eigensolver.
    matrix = (matrix+matrix.T)*0.5
    if geometric:
        matrix = sparse.kron(matrix, sparse.eye(3), format='csr')
    return matrix, float(volume_sum)


def buckling_modes(K, compressed, solve_K, mode_count):
    require(0 < mode_count < K.shape[0], 'Mode count must be smaller than the number of free DOFs')
    inverse = LinearOperator(K.shape, matvec=solve_K.solve, dtype=np.float64)
    initial = np.random.default_rng(0).standard_normal(K.shape[0])
    mus, shapes = eigsh(compressed, M=K, Minv=inverse, k=mode_count, which='LA', tol=1e-10, maxiter=300, v0=initial)
    shapes = shapes[:, mus > 0]
    require(shapes.shape[1] > 0, 'No positive elastic buckling load factor was extracted')
    for attempt in range(4):
        Kv = K @ shapes
        Gv = compressed @ shapes
        projected_K = shapes.T @ Kv
        projected_G = shapes.T @ Gv
        mus, rotation = eigh((projected_G+projected_G.T)*0.5, (projected_K+projected_K.T)*0.5)
        require(np.isfinite(mus).all() and (mus > 0).all(), 'The projected buckling factors are invalid')
        order = np.argsort(-mus)
        mus, rotation = mus[order], rotation[:, order]
        shapes = shapes @ rotation
        Gv = compressed @ shapes
        expected = (K @ shapes)*mus
        error = np.linalg.norm(Gv-expected, axis=0)/(np.linalg.norm(Gv, axis=0)+np.linalg.norm(expected, axis=0))
        if np.isfinite(error).all() and (error <= 1e-5).all():
            return [{'load_factor': 1/float(mu), 'relative_eigen_residual': float(residual)}
                    for mu, residual in zip(mus, error)], attempt
        # Recover a better invariant subspace if the generalized Ritz vectors fail the direct residual check.
        if attempt < 3:
            shapes = solve_K.solve(Gv)
    worst = int(error.argmax())
    raise ValueError(f'Buckling mode {worst+1} residual {error[worst]:.6g} exceeds 1e-5')


def moment_balance(xyz_mm, forces, reaction, force_scale, balance_tolerance):
    xyz_m = xyz_mm / 1000
    lower = xyz_m.min(axis=0)
    extent = xyz_m.max(axis=0) - lower
    center = lower + extent / 2
    arms = xyz_m - center
    applied_moment = np.cross(arms, forces).sum(axis=0)
    reaction_moment = np.cross(arms, reaction).sum(axis=0)
    residual = np.linalg.norm(applied_moment + reaction_moment)
    moment_scale = force_scale * np.linalg.norm(extent)
    require(residual <= moment_scale * balance_tolerance, f'Moment balance failed: {residual:.6g} N m')
    return {
        'applied_moment_about_origin_N_m': (applied_moment + np.cross(center, forces.sum(axis=0))).tolist(),
        'total_reaction_moment_about_origin_N_m': (reaction_moment + np.cross(center, reaction.sum(axis=0))).tolist(),
        'moment_balance_center_xyz_m': center.tolist(),
        'moment_balance_scale_N_m': float(moment_scale),
        'moment_residual_about_center_N_m': float(residual),
    }


def compare_native_wrench(manifest, static):
    force_key = 'native_reaction_force_N'
    moment_key = 'native_reaction_moment_about_origin_N_m'
    if force_key not in manifest and moment_key not in manifest:
        return None
    require(force_key in manifest and moment_key in manifest, 'Incomplete native reaction wrench')
    native_force = np.asarray(manifest[force_key], dtype=float)
    native_moment = np.asarray(manifest[moment_key], dtype=float)
    require(all(vector.shape == (3,) and np.isfinite(vector).all() for vector in (native_force, native_moment)),
            'Invalid native reaction wrench')
    return {
        force_key: native_force.tolist(),
        moment_key: native_moment.tolist(),
        'force_closure_norm_N': float(np.linalg.norm(native_force + static['applied_global_N'])),
        'moment_closure_about_origin_norm_N_m': float(np.linalg.norm(native_moment + static['applied_moment_about_origin_N_m'])),
        'force_difference_from_independent_norm_N': float(np.linalg.norm(native_force - static['total_reaction_global_N'])),
        'moment_difference_from_independent_norm_N_m': float(np.linalg.norm(native_moment - static['total_reaction_moment_about_origin_N_m'])),
    }


def solve(manifest, ids, xyz, tet, mode_count, static_tolerance, balance_tolerance):
    constrained, fixed, forces, loads = apply_boundaries(manifest, ids, xyz, tet)
    elastic = material_matrix(manifest['young_MPa'], manifest['poisson'])
    K, volume = assemble(xyz, tet, elastic)
    require(np.isclose(volume, manifest['volume_mm3'], atol=0, rtol=1e-5), 'Mesh volume differs from native CAD')
    free = np.flatnonzero(~constrained.ravel())
    Kff = K[free][:, free].tocsc()
    solve_K = splu(Kff)
    displacement = np.zeros(3*len(xyz))
    displacement[free] = solve_K.solve(forces.ravel()[free])
    nodal_ures = np.linalg.norm(displacement.reshape(-1, 3), axis=1)
    peak = int(nodal_ures.argmax())
    native = manifest['native_ures_max_mm']
    require(np.isfinite(native) and native > 0, 'Expected a finite positive native static reading')
    ures_error = abs(nodal_ures[peak]-native)/native
    require(ures_error <= static_tolerance, f'Same-mesh static displacement disagrees with SOLIDWORKS: {ures_error:.6g}')
    residual = (K @ displacement).reshape(-1, 3)-forces
    reaction = np.where(constrained, residual, 0)
    total_force = forces.sum(axis=0)
    total_reaction = reaction.sum(axis=0)
    force_residual = np.linalg.norm(total_force+total_reaction)
    force_scale = sum(np.linalg.norm(load['resultant_global_N']) for load in loads)
    require(force_residual <= force_scale*balance_tolerance, f'Force balance failed: {force_residual:.6g} N')
    free_dof_residual = np.linalg.norm(residual.ravel()[free])
    require(free_dof_residual <= force_scale*balance_tolerance, 'Free DOFs violate equilibrium')
    static = {
        'ures_max_mm': float(nodal_ures[peak]), 'peak_node': int(ids[peak]), 'peak_xyz_mm': xyz[peak].tolist(),
        'native_ures_max_mm': native, 'ures_relative_difference': float(ures_error),
        'applied_global_N': total_force.tolist(), 'total_reaction_global_N': total_reaction.tolist(),
        'fixed_face_nodes_reaction_global_N': reaction[fixed].sum(axis=0).tolist(),
        'remaining_reaction_global_N': reaction[~fixed].sum(axis=0).tolist(), 'force_residual_N': float(force_residual),
        'free_dof_residual_norm_N': float(free_dof_residual),
        **moment_balance(xyz, forces, reaction, force_scale, balance_tolerance),
    }
    native_wrench = compare_native_wrench(manifest, static)
    if native_wrench is not None:
        static['native_wrench_comparison'] = native_wrench
    del K

    KG, _ = assemble(xyz, tet, elastic, displacement)
    compressed = -KG[free][:, free].tocsr()
    del KG
    modes, iterations = buckling_modes(Kff, compressed, solve_K, mode_count)
    return {'static': static, 'lambda1': modes[0]['load_factor'], 'positive_modes': modes,
            'requested_modes': mode_count, 'subspace_refinements': iterations,
            'free_dofs': int(len(free)), 'volume_mm3': volume, 'loads': loads}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mesh', type=Path, help='mesh.json from export-solid-mesh')
    parser.add_argument('output', type=Path, help='new result JSON file')
    parser.add_argument('--mesh-sha256', required=True, help='export receipt digest')
    parser.add_argument('--modes', type=int, default=6)
    parser.add_argument('--static-rel-tol', type=float, default=0.002)
    parser.add_argument('--balance-rel-tol', type=float, default=1e-6)
    args = parser.parse_args()
    require(all(np.isfinite(tol) and tol > 0 for tol in (args.static_rel_tol, args.balance_rel_tol)), 'Invalid numerical tolerance')
    require(not args.output.exists(), 'Choose a new result filename')
    manifest, ids, xyz, tet = load_mesh(args.mesh, args.mesh_sha256)
    result = solve(manifest, ids, xyz, tet, args.modes, args.static_rel_tol, args.balance_rel_tol)
    result.update(schema='solid-mesh-elastic-buckling/1', mesh=str(args.mesh.resolve()), mesh_sha256=args.mesh_sha256.lower(),
                  node_count=len(ids), element_count=len(tet), reference_load_factor=1,
                  static_rel_tol=args.static_rel_tol, balance_rel_tol=args.balance_rel_tol,
                  coordinate_precision_audit=manifest['coordinate_precision_audit'],
                  solver='SciPy SuperLU and ARPACK symmetric generalized eigenproblem',
                  program_sha256=digest(Path(__file__)), numpy_version=np.__version__, scipy_version=scipy.__version__)
    with args.output.open('x', encoding='utf-8') as file:
        json.dump(result, file, indent=2, allow_nan=False)
        file.write('\n')
    print(json.dumps({'result': str(args.output.resolve()), 'sha256': digest(args.output), 'lambda1': result['lambda1']}, allow_nan=False))


if __name__ == '__main__':
    main()
