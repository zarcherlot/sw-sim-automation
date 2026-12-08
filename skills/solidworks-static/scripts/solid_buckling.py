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


def read_native_nodal_field(path, expected, header, ids):
    require(digest(path) == expected, f'{path.name} SHA-256 differs')
    columns = header.count(',') + 1
    with path.open(encoding='utf-8') as stream:
        require(stream.readline().rstrip('\r\n') == header, f'{path.name} columns or units differ')
        table = np.loadtxt(stream, delimiter=',', ndmin=2)
    require(table.shape == (len(ids), columns) and np.isfinite(table).all(),
            f'{path.name} is incomplete or nonfinite')
    table = table[np.argsort(table[:, 0])]
    require(np.array_equal(table[:, 0], ids), f'{path.name} node IDs differ from the mesh')
    return table[:, 1:]


def load_native_nodal_fields(mesh_path, manifest, ids):
    fields = manifest.get('native_nodal_fields')
    if fields is None:
        return None
    require(isinstance(fields, dict) and all(key in fields for key in ('displacements_sha256', 'reactions_sha256')),
            'Incomplete native nodal field fingerprints')
    displacements = read_native_nodal_field(mesh_path.with_name('native-displacements.csv'),
                                            fields['displacements_sha256'], 'id,ux_mm,uy_mm,uz_mm', ids)
    reactions = read_native_nodal_field(mesh_path.with_name('native-reactions.csv'),
                                       fields['reactions_sha256'], 'id,fx_N,fy_N,fz_N,mx_N_m,my_N_m,mz_N_m', ids)
    return displacements, reactions


def read_tet10_tables(nodes_path, elements_path):
    """Read native IDs, mm coordinates and straight Tet10 connectivity in canonical edge order."""
    nodes = np.loadtxt(nodes_path, delimiter=',', skiprows=1, ndmin=2)
    raw_elements = np.loadtxt(elements_path, delimiter=',', skiprows=1, ndmin=2)
    return index_tet10_tables(nodes, raw_elements)


def index_tet10_tables(nodes, raw_elements):
    """Validate and index native IDs with mm coordinates and ten connectivity columns."""
    ids, xyz, element_ids, tet = index_tet10_connectivity(nodes, raw_elements)
    return ids, xyz, element_ids, tet, order_straight_tet10(xyz, tet)


def index_tet10_connectivity(nodes, raw_elements):
    """Index the native connectivity without assuming straight or curved edges."""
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
    return ids, xyz, elements[:, 0], tet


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


def apply_affine_face_force(xyz, vertices, mids, areas, boundary):
    """Integrate a planar total force with a nonnegative affine relative weight."""
    frame = boundary['weight']
    origin = np.asarray(frame['origin_global_mm'], dtype=float)
    axes = np.asarray([frame['x_axis_global'], frame['y_axis_global']], dtype=float)
    coefficients = np.asarray(frame['coefficients_constant_x_y'], dtype=float)
    mm_per_unit = frame['millimetres_per_coordinate_unit']
    force = np.asarray(boundary['applied_force_N'], dtype=float)
    require(origin.shape == (3,) and axes.shape == (2, 3) and coefficients.shape == (3,) and
            all(np.isfinite(data).all() for data in (origin, axes, coefficients)) and
            np.allclose(axes @ axes.T, np.eye(2), atol=1e-8, rtol=0) and
            np.isfinite(mm_per_unit) and mm_per_unit > 0 and
            force.shape == (3,) and np.isfinite(force).all() and np.linalg.norm(force) > 0,
            'Invalid affine weight coordinates or resultant')
    points = xyz[vertices]
    gradient = (coefficients[1:] @ axes) / mm_per_unit
    weights = coefficients[0] + (points-origin) @ gradient
    require(np.isfinite(weights).all(), 'Nonfinite affine face weight')
    # The CAD frame is double precision but the native mesh can round coordinates to float32 metres.
    coord_scale = max(np.abs(points).max(), np.abs(origin).max())
    weight_roundoff = 2*np.finfo(np.float32).eps*coord_scale*np.abs(gradient).sum()
    require(weights.min() >= -weight_roundoff, 'Affine face-force weight reverses sign on its selection')
    weights = np.maximum(weights, 0)
    maximum = weights.max()
    require(maximum > 0, 'Affine face-force weight vanishes on its selection')
    weights /= maximum
    weight_sum = weights.sum(axis=1)
    weight_integral = areas @ weight_sum / 3
    require(np.isfinite(weight_integral*maximum) and weight_integral > 0, 'Invalid affine weight integral')
    # With linear vertex weights q_i, the integrals of N_i*q and N_ij*q per unit area are
    # (3*q_i - sum(q))/60 and (q_i + q_j + sum(q))/15 for the Tet10 trace.
    corner = (3*weights-weight_sum[:, None])/60
    edge = (weight_sum[:, None]+weights[:, [0, 0, 1]]+weights[:, [1, 2, 2]])/15
    local = areas[:, None]*np.column_stack((corner, edge))/weight_integral
    facets = np.column_stack((vertices, mids))
    share = np.zeros(len(xyz))
    np.add.at(share, facets.ravel(), local.ravel())
    nodal = share[:, None]*force
    require(np.allclose(nodal.sum(axis=0), force, atol=0, rtol=1e-12), 'Affine total-force integration failed')
    return nodal, {
        'relative_weight_integral_mm2': float(weight_integral*maximum),
        'load_weighted_centroid_global_mm': (share @ xyz).tolist(),
        'moment_about_global_origin_N_m': np.cross(xyz/1000, nodal).sum(axis=0).tolist(),
    }


def apply_boundaries(manifest, ids, xyz, tet, load_vectors=None):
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
            if load_vectors is not None:
                load_vectors.append(nodal)
            continue
        selected = locate_ids(ids, np.asarray(boundary['nodes']))
        if boundary['kind'] == 'restraint':
            dofs = boundary['components']
            require(dofs in ([0], [1], [2], [0, 1, 2]), 'Unsupported fixed/roller restraint components')
            constrained[np.ix_(selected, dofs)] = True
            if len(dofs) == 3:
                fixed[selected] = True
        else:
            require(boundary['kind'] in ('pressure', 'nonuniform_face_force'), 'Unsupported load type')
            on_face = np.zeros(len(ids), dtype=bool)
            on_face[selected] = True
            on_load = on_face[vertices].all(axis=1)
            loaded_mids = mids[on_load]
            require(on_load.any() and on_face[loaded_mids].all(), 'Face load selection does not cover Tet10 exterior faces')
            positions = xyz[vertices[on_load]]
            areas = np.linalg.norm(np.cross(positions[:, 1]-positions[:, 0], positions[:, 2]-positions[:, 0]), axis=1)/2
            require((areas > 0).all() and np.isclose(areas.sum(), boundary['area_mm2'], rtol=1e-5, atol=0),
                    'Loaded face CAD and mesh areas differ')
            details = {}
            if boundary['kind'] == 'nonuniform_face_force':
                covered = np.unique(np.column_stack((vertices[on_load], loaded_mids)))
                require(np.array_equal(covered, np.flatnonzero(on_face)), 'Affine loaded-face node coverage differs')
                nodal, details = apply_affine_face_force(xyz, vertices[on_load], loaded_mids, areas, boundary)
            else:
                traction = np.asarray(boundary['traction_MPa'])
                require(traction.shape == (3,) and np.isfinite(traction).all() and np.linalg.norm(traction) > 0, 'Invalid traction')
                if 'applied_force_N' in boundary:
                    total = np.asarray(boundary['applied_force_N'], dtype=float)
                    require(total.shape == (3,) and np.allclose(total, traction*boundary['area_mm2'], rtol=1e-10, atol=0),
                            'Uniform force resultant does not match the exported CAD-based traction')
                    traction = total/areas.sum()
                # The integrals of the quadratic corner functions vanish for a uniform traction.
                nodal = np.zeros_like(xyz)
                np.add.at(nodal, loaded_mids.ravel(), np.repeat(areas/3, 3)[:, None]*traction)
            forces += nodal
            loads.append({'name': boundary['name'], 'mesh_area_mm2': float(areas.sum()), 'triangles': int(on_load.sum()),
                          'resultant_global_N': nodal.sum(axis=0).tolist(), **details})
            if load_vectors is not None:
                load_vectors.append(nodal)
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


def compare_native_nodal_fields(ids, constrained, displacement, reaction, native_fields,
                                native_peak, force_scale, static_tolerance):
    native_displacement, native_reaction = native_fields
    observed_peak = np.linalg.norm(native_displacement, axis=1).max()
    require(np.isclose(observed_peak, native_peak, rtol=2e-6, atol=0),
            'Native nodal vectors do not reproduce the recorded URES peak')
    displacement_difference = displacement - native_displacement
    vector_difference = np.linalg.norm(displacement_difference, axis=1)
    node_at_peak_difference = int(vector_difference.argmax())
    vector_relative = float(vector_difference[node_at_peak_difference] / native_peak)
    l2_relative = float(np.linalg.norm(displacement_difference) / np.linalg.norm(native_displacement))
    require(max(vector_relative, l2_relative) <= static_tolerance,
            f'Same-mesh nodal displacement disagrees with SOLIDWORKS: max vector {vector_relative:.6g}, L2 {l2_relative:.6g}')
    reaction_difference = reaction - native_reaction[:, :3]
    max_reaction_error = float(np.abs(reaction_difference).max())
    return {
        'node_count': len(ids),
        'displacement_dofs_compared': int(displacement.size),
        'reaction_dofs_compared': int(reaction.size),
        'constrained_dofs': int(constrained.sum()),
        'native_displacement_peak_from_xyz_mm': float(observed_peak),
        'maximum_nodal_displacement_vector_error_mm': float(vector_difference[node_at_peak_difference]),
        'node_at_maximum_displacement_error': int(ids[node_at_peak_difference]),
        'maximum_nodal_displacement_vector_error_relative_to_native_peak': vector_relative,
        'displacement_relative_l2_error': l2_relative,
        'displacement_maximum_component_error_mm_by_axis': np.abs(displacement_difference).max(axis=0).tolist(),
        'maximum_reaction_component_error_N': max_reaction_error,
        'maximum_reaction_component_error_relative_to_force_scale': max_reaction_error / force_scale,
        'maximum_constrained_reaction_component_error_N': float(np.abs(reaction_difference[constrained]).max()),
        'maximum_native_free_reaction_component_N': float(np.abs(native_reaction[:, :3][~constrained]).max()),
        'maximum_native_nodal_reaction_moment_component_N_m': float(np.abs(native_reaction[:, 3:]).max()),
    }


def load_case_coefficients(specifications, names):
    require(isinstance(specifications, list) and specifications, 'Expected a nonempty load case list')
    cases = {}
    for case in specifications:
        require(isinstance(case, dict) and set(case) in ({'name', 'proportional'}, {'name', 'fixed', 'proportional'}),
                'Each buckling load case specifies a name, proportional loads, and optional fixed loads')
        name = case['name']
        require(isinstance(name, str) and name.strip() and name not in cases, 'Missing or duplicate buckling load case name')
        fixed, proportional = case.get('fixed', {}), case['proportional']
        for pattern in (fixed, proportional):
            require(isinstance(pattern, dict) and set(pattern) <= names and
                    all(type(value) in (int, float) and np.isfinite(value) and value != 0 for value in pattern.values()),
                    'Buckling load coefficients require distinct saved feature names and finite nonzero factors')
        require(proportional, 'Buckling requires at least one proportional load')
        cases[name] = (fixed, proportional)
    return cases


def separate_geometric_loads(xyz, tet, elastic, K, constrained, free, solve_K, nodal_loads, balance_tolerance):
    geometric = {}
    checks = {}
    for name, nodal in nodal_loads.items():
        displacement = np.zeros(3*len(xyz))
        displacement[free] = solve_K.solve(nodal.ravel()[free])
        residual = (K @ displacement).reshape(-1, 3) - nodal
        reaction = np.where(constrained, residual, 0)
        applied = nodal.sum(axis=0)
        force_scale = np.linalg.norm(nodal, axis=1).sum()
        free_error = np.linalg.norm(residual.ravel()[free])
        force_error = np.linalg.norm(applied+reaction.sum(axis=0))
        require(force_scale > 0 and max(free_error, force_error) <= force_scale*balance_tolerance,
                'Separated static preload fails force equilibrium for ' + name)
        checks[name] = {
            'applied_global_N': applied.tolist(),
            'total_reaction_global_N': reaction.sum(axis=0).tolist(),
            'free_dof_residual_norm_N': float(free_error),
            **moment_balance(xyz, nodal, reaction, force_scale, balance_tolerance),
        }
        matrix, _ = assemble(xyz, tet, elastic, displacement)
        geometric[name] = matrix[free][:, free].tocsr()
    return geometric, checks


def solve_load_cases(K, solve_K, geometric, cases, mode_count):
    inverse = LinearOperator(K.shape, matvec=solve_K.solve, dtype=np.float64)
    initial = np.random.default_rng(0).standard_normal(K.shape[0])
    results = {}
    for name, (fixed, proportional) in cases.items():
        fixed_kg = sum((geometric[key]*value for key, value in fixed.items()), sparse.csr_matrix(K.shape))
        variable_kg = sum((geometric[key]*value for key, value in proportional.items()), sparse.csr_matrix(K.shape))
        tangent = K
        solve_tangent = solve_K
        largest_mu = 0.
        if fixed_kg.nnz:
            largest_mu = float(eigsh(-fixed_kg, M=K, Minv=inverse, k=1, which='LA', tol=1e-10,
                                     v0=initial, return_eigenvectors=False)[0])
            require(np.isfinite(largest_mu) and largest_mu < 1-1e-8,
                    'Fixed preload tangent has reached buckling for ' + name)
            tangent = (K+fixed_kg).tocsc()
            solve_tangent = splu(tangent, permc_spec='MMD_AT_PLUS_A', options={'SymmetricMode': True})
        modes, iterations = buckling_modes(tangent, -variable_kg, solve_tangent, mode_count)
        for mode in modes:
            factor = mode['load_factor']
            mode['critical_load_multipliers'] = {
                key: fixed.get(key, 0) + factor*proportional.get(key, 0)
                for key in dict.fromkeys((*fixed, *proportional))
            }
        results[name] = {
            'fixed': fixed, 'proportional': proportional,
            'fixed_preload_maximum_inverse_buckling_factor': largest_mu,
            'lambda1': modes[0]['load_factor'], 'positive_modes': modes,
            'subspace_refinements': iterations,
        }
    return results


def solve(manifest, ids, xyz, tet, mode_count, static_tolerance, balance_tolerance, native_fields=None, load_cases=None):
    load_vectors = [] if load_cases is not None else None
    constrained, fixed, forces, loads = apply_boundaries(manifest, ids, xyz, tet, load_vectors)
    cases = None
    if load_cases is not None:
        cases = load_case_coefficients(load_cases, {item['name'] for item in loads})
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
        if any(boundary['kind'] == 'nonuniform_face_force' for boundary in manifest['boundaries']):
            combined_force = total_force + np.asarray(native_wrench['native_reaction_force_N'])
            combination_moment = np.asarray(static['applied_moment_about_origin_N_m']) + np.asarray(
                native_wrench['native_reaction_moment_about_origin_N_m'])
            center = static['moment_balance_center_xyz_m']
            centered_error = np.linalg.norm(combination_moment - np.cross(center, combined_force))
            force_error = np.linalg.norm(combined_force)/force_scale
            moment_error = centered_error/static['moment_balance_scale_N_m']
            require(max(force_error, moment_error) <= static_tolerance,
                    'Native static wrench disagrees with the normalized force and moment')
            native_wrench.update(force_closure_relative=float(force_error),
                                 moment_closure_about_center_relative=float(moment_error))
    if native_fields is not None:
        static['native_nodal_comparison'] = compare_native_nodal_fields(
            ids, constrained, displacement.reshape(-1, 3), reaction, native_fields, native, force_scale, static_tolerance)
    case_results = {}
    if cases is not None:
        requested = {name for patterns in cases.values() for pattern in patterns for name in pattern}
        named_vectors = {name: np.zeros_like(forces) for name in requested}
        for load, vector in zip(loads, load_vectors):
            if load['name'] in requested:
                named_vectors[load['name']] += vector
        geometric, checks = separate_geometric_loads(xyz, tet, elastic, K, constrained, free, solve_K,
                                                     named_vectors, balance_tolerance)
        case_results = {'load_cases': solve_load_cases(Kff, solve_K, geometric, cases, mode_count),
                        'separated_preloads': checks}
    del K

    KG, _ = assemble(xyz, tet, elastic, displacement)
    compressed = -KG[free][:, free].tocsr()
    del KG
    modes, iterations = buckling_modes(Kff, compressed, solve_K, mode_count)
    return {'static': static, 'lambda1': modes[0]['load_factor'], 'positive_modes': modes,
            'requested_modes': mode_count, 'subspace_refinements': iterations,
            'free_dofs': int(len(free)), 'volume_mm3': volume, 'loads': loads, **case_results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mesh', type=Path, help='mesh.json from export-solid-mesh')
    parser.add_argument('output', type=Path, help='new result JSON file')
    parser.add_argument('--mesh-sha256', required=True, help='export receipt digest')
    parser.add_argument('--modes', type=int, default=6)
    parser.add_argument('--static-rel-tol', type=float, default=0.002)
    parser.add_argument('--balance-rel-tol', type=float, default=1e-6)
    parser.add_argument('--load-cases', type=Path, help='optional JSON with fixed and proportional saved load names')
    args = parser.parse_args()
    require(all(np.isfinite(tol) and tol > 0 for tol in (args.static_rel_tol, args.balance_rel_tol)), 'Invalid numerical tolerance')
    require(not args.output.exists(), 'Choose a new result filename')
    manifest, ids, xyz, tet = load_mesh(args.mesh, args.mesh_sha256)
    native_fields = load_native_nodal_fields(args.mesh, manifest, ids)
    cases = None
    case_provenance = {}
    if args.load_cases is not None:
        content = args.load_cases.read_bytes()
        specification = json.loads(content.decode('utf-8-sig'))
        require(isinstance(specification, dict) and set(specification) == {'cases'}, 'Load case file must contain cases')
        cases = specification['cases']
        require(isinstance(cases, list) and cases, 'Expected a nonempty load case list')
        case_provenance = {'load_cases_file': str(args.load_cases.resolve()),
                           'load_cases_sha256': hashlib.sha256(content).hexdigest()}
    result = solve(manifest, ids, xyz, tet, args.modes, args.static_rel_tol, args.balance_rel_tol, native_fields, cases)
    result.update(schema='solid-mesh-elastic-buckling/1', mesh=str(args.mesh.resolve()), mesh_sha256=args.mesh_sha256.lower(),
                  node_count=len(ids), element_count=len(tet), reference_load_factor=1,
                  static_rel_tol=args.static_rel_tol, balance_rel_tol=args.balance_rel_tol,
                  coordinate_precision_audit=manifest['coordinate_precision_audit'],
                  solver='SciPy SuperLU and ARPACK symmetric generalized eigenproblem',
                  program_sha256=digest(Path(__file__)), numpy_version=np.__version__, scipy_version=scipy.__version__,
                  **case_provenance)
    with args.output.open('x', encoding='utf-8') as file:
        json.dump(result, file, indent=2, allow_nan=False)
        file.write('\n')
    print(json.dumps({'result': str(args.output.resolve()), 'sha256': digest(args.output), 'lambda1': result['lambda1']}, allow_nan=False))


if __name__ == '__main__':
    main()
