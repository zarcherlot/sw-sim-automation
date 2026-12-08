"""Free solid-circular-section ring modes on reopened beam rows or a uniform polygon."""

import argparse
from collections import defaultdict
from dataclasses import dataclass
from math import fsum, pi, sqrt
from pathlib import Path

import numpy as np
from numpy.polynomial.legendre import leggauss
from scipy import linalg, sparse
from scipy.sparse.linalg import eigsh
from scipy.spatial import cKDTree

from modal_beam import assemble, matrix_inf_norm
from modal_ccx import digest, load_mesh, read, require, write


QUADRATURE = tuple(zip(*leggauss(4)))
IN_PLANE = np.array([0, 1, 5])
OUT_OF_PLANE = np.array([2, 3, 4])


@dataclass(frozen=True)
class Circle:
    center: np.ndarray
    frame: np.ndarray
    radius: float
    diameter: float
    tolerance: float

    @classmethod
    def from_card(cls, card):
        center = np.asarray(card["center_m"], dtype=float)
        normal = np.asarray(card["ring_normal"], dtype=float)
        radius = float(card["centerline_radius_m"])
        diameter = float(card["section_diameter_m"])
        tolerance = float(card.get("geometry_tolerance_m", 2e-6*radius))
        require(center.shape == normal.shape == (3,) and np.isfinite([center, normal]).all() and
                np.isfinite([radius, diameter, tolerance]).all() and
                0 < np.linalg.norm(normal) < np.inf and 0 < diameter < 2*radius and
                0 < tolerance < min(radius, diameter)/100, "Invalid circular ring geometry.")
        normal /= np.linalg.norm(normal)
        x = np.eye(3)[np.argmin(abs(normal))]
        x = x - (x @ normal)*normal
        x /= np.linalg.norm(x)
        return cls(center, np.array([x, np.cross(normal, x), normal]), radius, diameter, tolerance)

    @property
    def area(self):
        return pi*self.diameter**2/4

    @property
    def inertia(self):
        return pi*self.diameter**4/64

    @property
    def weights(self):
        return np.sqrt([1, 1, 1, self.inertia/self.area, 2*self.inertia/self.area, self.inertia/self.area])

    def report(self):
        return dict(center_m=self.center.tolist(), polar_frame=self.frame.tolist(), radius_m=self.radius,
                    section_diameter_m=self.diameter, area_m2=self.area, I_m4=self.inertia, J_m4=2*self.inertia)


@dataclass(frozen=True)
class RingMesh:
    points: dict
    elements: list
    angle: np.ndarray
    topology: dict


def collapse_endpoints(xyz, end_ids, tolerance):
    stations = np.array([xyz[n] for n in end_ids])
    parents = list(range(len(end_ids)))

    def root(i):
        while parents[i] != i:
            i = parents[i]
        return i

    for i, j in sorted(cKDTree(stations).query_pairs(tolerance)):
        a, b = sorted((root(i), root(j)))
        parents[b] = a
    representatives = [root(i) for i in range(len(stations))]
    require(max(np.linalg.norm(stations-stations[representatives], axis=1)) <= tolerance,
            "Endpoint coincidences cannot be assigned to a single station within tolerance.")
    return {node: end_ids[i] for node, i in zip(end_ids, representatives)}


def cycle_from_rows(xyz, rows, circle, merge_repeated_segments=False):
    """Interpret the first two beam columns as endpoints and the third as orientation."""
    rows = np.asarray(rows)
    require(rows.ndim == 2 and rows.shape[1] == 4 and len(rows) >= 12 and np.isfinite(rows).all(),
            "Expected element IDs and three node IDs per beam row.")
    ids = rows.astype(int)
    require(np.array_equal(ids, rows) and ids.min() > 0 and len(set(ids[:, 0])) == len(rows),
            "Beam table contains invalid IDs.")
    endpoints = set(map(int, ids[:, 1:3].ravel()))
    orientations = set(map(int, ids[:, 3]))
    require(not endpoints & orientations and orientations | endpoints == set(xyz) and
            all(np.shape(p) == (3,) and np.isfinite(p).all() for p in xyz.values()),
            "Beam endpoints and orientation nodes do not partition the saved positions.")
    aliases = collapse_endpoints(xyz, sorted(endpoints), circle.tolerance)
    physical = sorted(set(aliases.values()))
    local = (np.array([xyz[n] for n in physical]) - circle.center) @ circle.frame.T
    offset = max(abs(local[:, 2]))
    radial_error = max(abs(np.linalg.norm(local[:, :2], axis=1)-circle.radius))
    require(offset <= circle.tolerance and radial_error <= circle.tolerance,
            "Physical end nodes differ from the confirmed CAD circle.")
    angles = np.mod(np.arctan2(local[:, 1], local[:, 0]), 2*pi)
    order = np.argsort(angles)
    angles = angles[order]
    physical = [physical[i] for i in order]
    steps = np.diff(np.r_[angles, angles[0]+2*pi])
    require(len(physical) >= 12 and steps.min() > 0 and steps.max() <= pi/6+1e-10,
            "Angular coverage is too sparse or contains indistinguishable stations.")
    by_segment = defaultdict(list)
    for element, a, b, orientation in ids:
        first, second = xyz[a], xyz[b]
        chord = second-first
        offset_vector = xyz[orientation]-(first+second)/2
        require(aliases[a] != aliases[b] and np.linalg.norm(chord) > circle.tolerance and
                np.linalg.norm(np.cross(chord, offset_vector)) > circle.tolerance*np.linalg.norm(chord),
                "Beam row has coincident ends or an invalid orientation point.")
        by_segment[tuple(sorted((aliases[a], aliases[b])))].append((int(element), int(orientation)))
    adjacent = list(zip(physical, physical[1:]+physical[:1]))
    require(set(by_segment) == {tuple(sorted(pair)) for pair in adjacent},
            "Physical endpoints and connections do not form a single closed circular line.")
    retained, repeats = [], []
    for a, b in adjacent:
        group = by_segment[tuple(sorted((a, b)))]
        element, orientation = min(group)
        if len(group) > 1:
            require(merge_repeated_segments, "Repeated beam endpoints require a confirmed single physical member.")
            require(all(np.linalg.norm(xyz[c]-xyz[orientation]) <= circle.tolerance for _, c in group),
                    "Repeated endpoint rows have different orientation points.")
            repeats.append(dict(endpoints=[a, b], raw_element_ids=[i for i, _ in group],
                                raw_orientation_ids=[c for _, c in group], retained_element_id=element))
        retained.append((element, a, b))
    return RingMesh({n: xyz[n] for n in physical}, retained, angles, dict(
        raw_nodes=len(xyz), raw_rows=len(rows), orientation_nodes=sorted(map(int, orientations)),
        physical_nodes=len(physical), physical_segments=len(retained), components=1, vertex_degree=2,
        coincident_endpoints={str(a): b for a, b in aliases.items() if a != b}, repeated_segments=repeats,
        closing_element_id=retained[-1][0], maximum_plane_offset_m=float(offset),
        maximum_radius_residual_m=float(radial_error), largest_gap_rad=float(steps.max())))


def read_native(native, circle, merge):
    """Use the existing mesh fingerprint checks and verify the complete beam rows."""
    xyz, receipt_rows = load_mesh(native)
    record = read(native/"modal-run.json")
    definition = read(native/"definition.json")
    require(record["analysis_type"] == definition["analysis_type"] == 1 and definition["mesh_type"] == 4 and
            record["study"] == definition["study"] and record["configuration"] == definition["configuration"] and
            record["native_solver_invoked"] is False, "Expected a bound native beam frequency mesh-only archive.")
    opts = definition["options"]
    require(definition["boundaries"] == [] and opts["UseSoftSpring2"] is False and opts["ThermalResults"] == 0,
            "The archived ring has boundaries, soft springs or thermal prestress.")
    raw_files = [native/k/"elements-native.csv" for k in ("mesh-live", "mesh-reopened")]
    before, after = (np.loadtxt(p, delimiter=",", skiprows=1, ndmin=2) for p in raw_files)
    require(after.shape == (len(receipt_rows), 16) and np.array_equal(before, after) and
            np.array_equal(after[:, :11], np.asarray(receipt_rows)) and np.all(after[:, 4:11] == -1) and
            np.all(after[:, 14:] == -1), "Unexpected raw beam row layout or reopen mismatch.")
    ring = cycle_from_rows(xyz, after[:, :4], circle, merge)
    midpoints = np.array([(xyz[int(a)]+xyz[int(b)])/2 for a, b in after[:, 1:3]])
    require(max(np.linalg.norm(after[:, 11:14]-midpoints, axis=1)) <= circle.tolerance,
            "The numerical row center does not match the midpoint between the two endpoints.")
    active = definition["materials"]
    require(active and all(b["kind"] == "beam" and b["BeamType"] == b["BeamEnd1ConnectionType"] ==
                b["BeamEnd2ConnectionType"] == b["material"]["model_type"] == 0 for b in active),
            "The ring contains a non-beam member, end release or non-isotropic material model.")
    props = [b["material"]["properties_SI"] for b in active]
    keys = ("EX", "GXY", "DENS", "NUXY", "PRXY")
    require(all(p[k] == props[0][k] and not p[k]["temperature_curve"] for p in props for k in keys),
            "The ring needs a homogeneous constant beam material.")
    s = {key: props[0][key]["value"] for key in keys}
    cad_volume = fsum(b["volume_m3"] for b in definition["solid_geometry"])
    expected_volume = 2*pi*circle.radius*circle.area
    volume_tolerance = 2*circle.tolerance/circle.radius+4*circle.tolerance/circle.diameter
    require(abs(cad_volume/expected_volume-1) <= volume_tolerance, "Circular section and CAD volume differ.")
    return ring, (s["EX"], s["GXY"], s["DENS"]), dict(
        source="reopened_native_beam_mesh", study=record["study"], configuration=record["configuration"],
        model_sha256=record["model_sha256"], cwr_sha256=record["cwr_sha256"], mesh_scale=record["mesh_scale"],
        full_elements_sha256=digest(raw_files[1]), saved_material_SI=s, cad_volume_m3=cad_volume)


def uniform_ring(circle, segments):
    require(type(segments) is int and segments >= 12, "Use at least twelve uniform segments.")
    angles = np.arange(segments)*2*pi/segments
    local = circle.radius*np.column_stack((np.cos(angles), np.sin(angles), np.zeros(segments)))
    points = dict(enumerate(local @ circle.frame + circle.center, start=1))
    rows = [(i, i, i % segments+1) for i in points]
    return RingMesh(points, rows, angles, dict(physical_nodes=segments, physical_segments=segments,
                    components=1, vertex_degree=2, repeated_segments=[], largest_gap_rad=2*pi/segments))


def timoshenko(length, young, shear, density, area, inertia, kappa):
    """Static-exact shear-flexible two-node interpolation with consistent rotary mass."""
    stiffness = np.zeros((12, 12))
    mass = np.zeros_like(stiffness)
    ei = young*inertia
    ks = kappa*shear*area
    force = np.array([-1, -length/2, 1, -length/2])/(length**3/(12*ei)+length/ks)
    derivative = np.array([-1, 1])/length
    for station, weight in QUADRATURE:
        x = (station+1)/2
        dx = weight*length/2
        linear = np.array([1-x, x])
        rotation = np.array([0, 1-x, 0, x])+force*length**2/(2*ei)*x*(1-x)
        curvature = np.array([0, -1, 0, 1])/length+force*length/(2*ei)*(1-2*x)
        displacement = (np.array([1, length*(x-x*x/2), 0, length*x*x/2]) +
                        force*(length**3/(2*ei)*(x*x/2-x**3/3)+length*x/ks))
        for dofs, modulus, line_mass in (([0, 6], young*area, density*area), ([3, 9], 2*shear*inertia, 2*density*inertia)):
            block = np.ix_(dofs, dofs)
            stiffness[block] += dx*modulus*np.outer(derivative, derivative)
            mass[block] += dx*line_mass*np.outer(linear, linear)
        for dofs, sign in (([1, 5, 7, 11], 1), ([2, 4, 8, 10], -1)):
            block = np.ix_(dofs, dofs)
            direction = np.array([1, sign, 1, sign])
            stiff = ei*np.outer(curvature, curvature)+np.outer(force, force)/ks
            inertia_mass = density*(area*np.outer(displacement, displacement)+inertia*np.outer(rotation, rotation))
            sign_map = np.outer(direction, direction)
            stiffness[block] += dx*stiff*sign_map
            mass[block] += dx*inertia_mass*sign_map
    return stiffness, mass


def rigid_shapes(positions, center, units, stiffness, mass, total_mass, eigen_scale):
    basis = np.zeros((len(positions), 6, 6))
    basis[:, :3, :3] = basis[:, 3:, 3:] = np.eye(3)
    for axis, direction in enumerate(np.eye(3)):
        basis[:, :3, axis+3] = np.cross(direction, positions-center)
    basis = basis.reshape(-1, 6)/units[:, None]
    gram = basis.T @ (mass @ basis)
    forces = stiffness @ basis
    residuals = np.max(abs(forces), axis=0)/(matrix_inf_norm(stiffness)*np.max(abs(basis), axis=0))
    rayleigh = np.diag(basis.T @ forces)/np.diag(gram)
    require(np.allclose(gram[:3, :3], np.eye(3)*total_mass, rtol=1e-11, atol=1e-12) and
            max(residuals) < 1e-11 and max(abs(rayleigh)) < 1e-4*eigen_scale, "Rigid motion carries stiffness or wrong mass.")
    return basis @ linalg.inv(linalg.cholesky(gram)), dict(
        basis=["Tx", "Ty", "Tz", "Rx", "Ry", "Rz"], mass_gram=gram.tolist(),
        normalized_force_residual=residuals.tolist(), rayleigh_rad2_s2=rayleigh.tolist())


def curved_modes(circle, young, shear, density, kappa, harmonics, cutoff):
    """Use exact angular derivatives in a curved beam to identify radial/tangential mode families."""
    area, inertia = circle.area, circle.inertia
    weights = np.array([young*area, kappa*shear*area, kappa*shear*area, young*inertia,
                        2*shear*inertia, young*inertia])
    mass = np.diag(density*area*circle.weights**2)
    radius = circle.radius
    spectrum = {}
    rigid_count = 0
    for n in range(harmonics+1):
        derivative = 1j*n
        strain = np.array([[1, derivative, 0, 0, 0, 0], [derivative, -1, 0, 0, 0, radius],
                           [0, 0, derivative, -radius, 0, 0], [0, 0, 0, derivative, -1, 0],
                           [0, 0, 0, 1, derivative, 0], [0, 0, 0, 0, 0, derivative]])/radius
        stiffness = strain.conj().T @ (weights[:, None]*strain)
        for family, inds in (("in-plane", IN_PLANE), ("out-of-plane", OUT_OF_PLANE)):
            block = np.ix_(inds, inds)
            eigenvalues, vectors = linalg.eigh(stiffness[block], mass[block])
            multiplicity = 1 if n == 0 else 2
            branch = 0
            for i, value in enumerate(eigenvalues):
                require(value >= -cutoff, "Curved ring has a negative elastic mode.")
                if abs(value) <= cutoff:
                    rigid_count += multiplicity
                    continue
                branch += 1
                polar = np.zeros(6, dtype=complex)
                polar[inds] = vectors[:, i]*circle.weights[inds]
                coefficients = np.zeros((1+2*harmonics, 6, multiplicity))
                if n == 0:
                    coefficients[0, :, 0] = polar.real
                else:
                    coefficients[2*n-1] = np.column_stack((polar.real, polar.imag))
                    coefficients[2*n] = np.column_stack((-polar.imag, polar.real))
                spectrum[family, n, branch] = (sqrt(value)/(2*pi), coefficients.reshape(-1, multiplicity))
    require(rigid_count == 6, "Curved ring does not have six rigid directions.")
    return spectrum


def polar_features(ring, circle, modes, harmonics):
    theta = ring.angle
    c, s = np.cos(theta)[:, None], np.sin(theta)[:, None]
    u, v, n = circle.frame
    basis = np.stack((c*u+s*v, -s*u+c*v, np.broadcast_to(n, (len(theta), 3))), axis=1)
    polar = np.concatenate([np.einsum("nij,njk->nik", basis, modes[:, i:i+3]) for i in (0, 3)], axis=1)
    polar *= circle.weights[None, :, None]
    steps = np.diff(np.r_[theta, theta[0]+2*pi])
    weight = np.sqrt((steps+np.roll(steps, 1))/(4*pi))
    terms = [np.ones(len(theta))]
    for n in range(1, harmonics+1):
        terms.extend([sqrt(2)*np.cos(n*theta), sqrt(2)*np.sin(n*theta)])
    design = np.array(terms).T*weight[:, None]
    data = (polar*weight[:, None, None]).reshape(len(theta), -1)
    coefficient = linalg.lstsq(design, data)[0]
    errors = np.linalg.norm((design @ coefficient-data).reshape(polar.shape), axis=(0, 1))
    errors /= np.linalg.norm(data.reshape(polar.shape), axis=(0, 1))
    return coefficient.reshape(-1, 6, modes.shape[-1]), errors


def subspace_cosines_squared(first, second):
    a, b = (linalg.orth(p) for p in (first, second))
    require(first.shape == second.shape and a.shape == b.shape == first.shape, "Unequal or rank-deficient eigenspaces.")
    return np.clip(linalg.svdvals(a.T @ b)**2, 0, 1).tolist()


def measure_groups(groups, modes, coefficients, errors, theory):
    available = defaultdict(list)
    vectors = coefficients.reshape(-1, coefficients.shape[-1])
    for i, (mode, coefficient) in enumerate(zip(modes[6:], np.moveaxis(coefficients[:, :, 6:], -1, 0)), 7):
        norm = np.sum(coefficient**2)
        interior = float(np.sum(coefficient[:, IN_PLANE]**2)/norm)
        weights = np.r_[np.sum(coefficient[0]**2),
                        np.sum(coefficient[1:].reshape(-1, 2, 6)**2, axis=(1, 2))]/norm
        family = "in-plane" if interior > .5 else "out-of-plane"
        n = int(np.argmax(weights))
        matching = [k for k in theory if k[:2] == (family, n)]
        key = min(matching, key=lambda k: abs(np.log(theory[k][0]/mode["hz"])))
        mode.update(plane=family, wave_number=n, branch=key[2], plane_fraction=max(interior, 1-interior),
                    harmonic_fraction=float(weights[n]), polar_fit_residual=float(errors[i-1]))
        available[key].append(i)
    report = []
    for group in groups:
        mode = modes[group[0]-1]
        key = (mode["plane"], mode["wave_number"], mode["branch"])
        indices = available[key]
        comparison, curved_basis = theory[key]
        require(set(group) <= set(indices) and len(indices) == curved_basis.shape[1] and
                all(modes[i-1]["plane_fraction"] > .99 and modes[i-1]["harmonic_fraction"] > .9 for i in indices),
                f"Requested ranks {group} do not resolve one complete physical mode group.")
        cosines = subspace_cosines_squared(vectors[:, np.asarray(indices)-1], curved_basis)
        require(min(cosines) > .97, f"Requested ranks {group} do not match the curved-ring subspace.")
        values = [modes[i-1]["hz"] for i in group]
        report.append(dict(requested_indices=group, physical_indices=indices, plane=key[0], wave_number=key[1], branch=key[2],
                           individual_hz=values, hz=fsum(values)/len(values), physical_group_hz=[modes[i-1]["hz"] for i in indices],
                           curved_hz=comparison, curved_subspace_cosines_squared=cosines))
    return report


def solve(ring, circle, material, groups, mode_count):
    young, shear, density = material
    require(np.isfinite(material).all() and min(material) > 0, "Invalid Young's modulus, shear modulus or density.")
    shear_poisson = young/(2*shear)-1
    require(-1 < shear_poisson < .5, "Explicit E and G imply a nonphysical isotropic shear correction.")
    kappa = 6*(1+shear_poisson)/(7+6*shear_poisson)
    require(type(mode_count) is int and 7 <= mode_count <= 6*len(ring.points)-2 and groups and
            all(isinstance(g, list) and g and all(type(i) is int and 7 <= i <= mode_count for i in g) and
                len(g) == len(set(g)) for g in groups),
            "Request valid elastic mode indices and a sufficient full-spectrum count.")
    positions = np.array(list(ring.points.values()))
    chord_length = fsum(np.linalg.norm(ring.points[a]-ring.points[b]) for _, a, b in ring.elements)
    stiffness, mass = assemble(ring.points, ring.elements, (young, shear, density, circle.area, circle.inertia, kappa),
                               element_matrices=timoshenko)
    units = np.tile([1, 1, 1, 1/circle.radius, 1/circle.radius, 1/circle.radius], len(positions))
    unit_map = sparse.diags(units)
    stiffness = (unit_map @ stiffness @ unit_map).tocsc()
    mass = (unit_map @ mass @ unit_map).tocsc()
    scale = young*circle.inertia/(density*circle.area*circle.radius**4)
    null_limit = 1e-4*scale
    total_mass = density*circle.area*chord_length
    basis, rigid = rigid_shapes(positions, circle.center, units, stiffness, mass, total_mass, scale)
    actual_count = min(mode_count+8, len(units)-2)
    values, vectors = eigsh(stiffness, k=actual_count, M=mass, sigma=-.05*scale, which="LM", tol=5e-11,
                            v0=np.random.default_rng(2026).standard_normal(len(units)))
    order = np.argsort(values)
    values, vectors = values[order], vectors[:, order]
    require(np.sum(abs(values) <= null_limit) == 6 and min(values) >= -null_limit,
            "The free beam ring did not yield six rigid modes and positive elastic modes.")
    mv, kv = mass @ vectors, stiffness @ vectors
    overlaps = basis.T@mv
    cosines = np.clip(linalg.svdvals(overlaps[:, :6])**2, 0, 1)
    rigid.update(count=6, eigenvalues_rad2_s2=values[:6].tolist(), null_limit_rad2_s2=null_limit,
                 cosines_squared=cosines.tolist(), maximum_elastic_mass_projection=float(
                     np.max(np.linalg.norm(overlaps[:, 6:], axis=0))))
    require(min(cosines) > .999999 and rigid["maximum_elastic_mass_projection"] < 1e-6 and
            np.allclose(vectors.T@mv, np.eye(len(values)), atol=1e-8), "Computed rigid space or mass orthogonality differs.")
    scale_residual = matrix_inf_norm(stiffness)+abs(values)*matrix_inf_norm(mass)
    residuals = np.max(abs(kv-mv*values), axis=0)/(np.max(abs(vectors), axis=0)*scale_residual)
    require(max(residuals) < 1e-8, "The modal eigensolver residual is too large.")
    fields = (units[:, None]*vectors).reshape(len(positions), 6, -1)
    harmonics = min(12, (len(positions)-1)//2)
    coefficients, errors = polar_features(ring, circle, fields, harmonics)
    theory = curved_modes(circle, young, shear, density, kappa, harmonics, null_limit)
    modes = [dict(index=int(i), hz=sqrt(value)/(2*pi) if i > 6 else 0,
                  eigenvalue_rad2_s2=float(value), eigen_backward_error=float(residual))
             for i, (value, residual) in enumerate(zip(values, residuals), 1)]
    measured = measure_groups(groups, modes, coefficients, errors, theory)
    report = dict(circle=circle.report(), topology=ring.topology, rigid=rigid, modes=modes, groups=measured,
                  fourier_harmonics=harmonics, physical_degrees=len(units), restrained_degrees=0,
                  chord_length_m=chord_length, assembled_mass_kg=total_mass,
                  section=dict(young_Pa=young, shear_Pa=shear, density_kg_m3=density, shear_correction_nu=shear_poisson,
                               shear_factor=kappa))
    return report, dict(node_ids=np.array(list(ring.points)), positions_m=positions, modes=fields,
                        eigenvalues_rad2_s2=values, polar_fourier=coefficients.reshape(-1, len(values)))


def compare_levels(coarse, before, fine, after):
    """Between-discretization comparison with a common polar frame and physical groups."""
    require(all(coarse[k] == fine[k] for k in ("circle", "section", "fourier_harmonics")),
            "Mesh comparison requires the same geometry, material and polar basis.")
    older = {(g["plane"], g["wave_number"], g["branch"]): g for g in coarse["groups"]}
    comparison = []
    for g in fine["groups"]:
        key = (g["plane"], g["wave_number"], g["branch"])
        require(key in older, f"No corresponding coarse-grid mode group: {key}")
        other = older[key]
        index, new_index = (np.asarray(x["physical_indices"])-1 for x in (other, g))
        cosines = subspace_cosines_squared(before[:, index], after[:, new_index])
        a, b = np.asarray(other["physical_group_hz"]), np.asarray(g["physical_group_hz"])
        comparison.append(dict(plane=key[0], wave_number=key[1], branch=key[2], coarse_indices=other["physical_indices"],
                               fine_indices=g["physical_indices"], subspace_cosines_squared=cosines,
                               maximum_relative_sorted_frequency_change=float(max(abs(a-b)/b))))
    return comparison


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("card", type=Path)
    parser.add_argument("output", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--native", type=Path)
    source.add_argument("--segments", type=int)
    parser.add_argument("--compare-to", type=Path)
    args = parser.parse_args()
    require(not args.output.exists(), "Choose a new output directory.")
    card = read(args.card)
    circle = Circle.from_card(card)
    if args.native:
        ring, material, source = read_native(args.native, circle, card.get("merge_repeated_segments") is True)
    else:
        ring = uniform_ring(circle, args.segments)
        m = card["material"]
        young = float(m["young_Pa"])
        shear = float(m["shear_Pa"]) if "shear_Pa" in m else young/(2*(1+float(m["poisson"])))
        require(not ("shear_Pa" in m and "poisson" in m), "Supply G or Poisson's ratio as the shear input.")
        material = (young, shear, float(m["density_kg_m3"]))
        source = dict(source="independent_uniform_polygon")
    report, fields = solve(ring, circle, material, card["mode_groups"], card["mode_count"])
    report["source"] = source
    report["card_sha256"] = digest(args.card)
    if args.compare_to:
        before = read(args.compare_to/"spectrum.json")
        with np.load(args.compare_to/"modes.npz", allow_pickle=False) as before_fields:
            report["mesh_comparison"] = compare_levels(before, before_fields["polar_fourier"], report, fields["polar_fourier"])
    args.output.mkdir(parents=True, exist_ok=False)
    write(args.output/"spectrum.json", report)
    np.savez_compressed(args.output/"modes.npz", **fields)


if __name__ == "__main__":
    main()
