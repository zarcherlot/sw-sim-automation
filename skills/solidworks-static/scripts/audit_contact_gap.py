"""Sample the signed gap between two deformed Tet10 exterior faces.

The measurement direction is the target's reference outward normal. The faces
are initially planar and are supplied as two distinct CAD node selections.
"""

import argparse
import json
from pathlib import Path

import numpy as np

from planar_displacement import QUADRATURE, digest, read_vectors, require
from steady_solid_thermal import exterior_topology, read_tables, select_exterior, surface_rule
from triangle_shape import EDGES, shape


VERTICES = np.eye(3)
EDGE_MIDS = (VERTICES[EDGES[:, 0]] + VERTICES[EDGES[:, 1]]) / 2
BARY_TOL = 2e-8


def projection_frame(normal):
    normal = np.asarray(normal, dtype=float)
    require(normal.shape == (3,) and np.isfinite(normal).all()
            and np.isclose(np.linalg.norm(normal), 1., atol=1e-8, rtol=0.),
            "Supply the target's unit outward normal in global coordinates.")
    normal /= np.linalg.norm(normal)
    tangent = np.cross(np.eye(3)[np.argmin(np.abs(normal))], normal)
    tangent /= np.linalg.norm(tangent)
    return np.column_stack((tangent, np.cross(normal, tangent), normal))


def coefficients(samples):
    """Convert quadratic nodal samples to their Bernstein coefficients."""
    return np.concatenate((samples[..., :3], 2*samples[..., 3:] -
                           .5*(samples[..., EDGES[:, 0]] + samples[..., EDGES[:, 1]])), axis=-1)


class ProjectedTarget:
    def __init__(self, points, faces, tolerance):
        self.points = points[faces]
        self.faces = faces
        self.tol = tolerance
        self.xy = self.points[:, :, :2]
        self.xy_local = self.xy - self.xy[:, :1]
        edges = self.xy_local[:, 1:3].transpose(0, 2, 1)
        orientation = np.sign(np.linalg.det(edges))
        # The projected Jacobian determinant is quadratic. Its Bernstein
        # coefficients bound it over the complete reference triangle.
        deriv = np.stack([shape(bary, 6)[1] for bary in np.vstack((VERTICES, EDGE_MIDS))])
        determinants = np.linalg.det(self.xy_local[:, None].transpose(0, 1, 3, 2) @ deriv)
        require(np.all(coefficients(determinants) * orientation[:, None] > 0),
                "Target contains a folded or uncertifiably one-to-one projected triangle.")
        self.inverse = np.linalg.inv(edges)
        # A curved XY edge may extend beyond the convex hull of the six nodes.
        hull = coefficients(self.xy.transpose(0, 2, 1))
        self.lower = hull.min(axis=2) - tolerance
        self.upper = hull.max(axis=2) + tolerance

    def locate(self, xy):
        candidates = np.flatnonzero(np.all((self.lower <= xy) & (xy <= self.upper), axis=1))
        matches = []
        for index in candidates:
            relative = xy - self.xy[index, 0]
            q = self.inverse[index] @ relative
            face_xy = self.xy_local[index]
            residual_tolerance = min(self.tol * .005, 1e-11 * np.max(np.linalg.norm(face_xy, axis=1)))
            for _ in range(14):
                bary = np.r_[1-q.sum(), q]
                weights, gradient = shape(bary, 6)
                residual = weights @ face_xy - relative
                if np.linalg.norm(residual) <= residual_tolerance:
                    if np.min(bary) >= -BARY_TOL:
                        target = weights @ self.points[index]
                        matches.append((index, bary, target))
                    break
                jac = face_xy.T @ gradient
                if np.linalg.norm(q) > 10:
                    break
                try:
                    q -= np.linalg.solve(jac, residual)
                except np.linalg.LinAlgError:
                    break
        if not matches:
            return None
        index, bary, target = matches[0]
        for other, other_bary, other_target in matches[1:]:
            common = np.intersect1d(self.faces[index, :3], self.faces[other, :3])
            first_touch = self.faces[index, :3][bary > BARY_TOL]
            second_touch = self.faces[other, :3][other_bary > BARY_TOL]
            require(np.isin(first_touch, common).all() and np.isin(second_touch, common).all()
                    and np.linalg.norm(target-other_target) <= self.tol,
                    "Multiple physical target points along the same projection line.")
        return index, bary, target


def refined_rule(divisions):
    """Tile the reference triangle and apply the existing six-point rule."""
    rule = []
    for i in range(divisions):
        for j in range(divisions-i):
            for r, s, weight in QUADRATURE:
                rule.append(((i+r)/divisions, (j+s)/divisions, weight/divisions**2))
                if i+j+1 < divisions:
                    rule.append(((i+1-r)/divisions, (j+1-s)/divisions, weight/divisions**2))
    return rule


def witness(source, target, xyz, ids, left, bary, gap, right, target_bary, frame, origin):
    reference_source = xyz[left[0]] if bary is None else shape(bary, 6)[0] @ xyz[left]
    return {"signed_gap_mm":float(gap), "global_source_point_mm":(source @ frame.T + origin).tolist(),
            "global_target_point_mm":(target @ frame.T + origin).tolist(),
            "projection_residual_mm":float(np.linalg.norm((source-target)[:2])),
            "source_node_ids":ids[left].tolist(), "source_barycentric":bary.tolist() if bary is not None else None,
            "target_tri6_node_ids":ids[right].tolist(), "target_barycentric":target_bary.tolist(),
            "source_reference_point_mm":reference_source.tolist()}


def sample_gap(left_queries, target, xyz, ids, frame, origin, band):
    smallest = largest = None
    counts = dict(negative_beyond_band=0, within_band=0, positive_beyond_band=0, unprojected=0)
    area = {name:0. for name in counts}
    for source, left, bary, weight in left_queries:
        match = target.locate(source[:2])
        if match is None:
            outcome = "unprojected"
        else:
            right, target_bary, point = match
            gap = source[2]-point[2]
            outcome = "within_band"
            if gap < -band:
                outcome = "negative_beyond_band"
            elif gap > band:
                outcome = "positive_beyond_band"
            if smallest is None or gap < smallest["signed_gap_mm"]:
                smallest = witness(source, point, xyz, ids, left, bary, gap, target.faces[right],
                                   target_bary, frame, origin)
            if largest is None or gap > largest["signed_gap_mm"]:
                largest = witness(source, point, xyz, ids, left, bary, gap, target.faces[right],
                                  target_bary, frame, origin)
        counts[outcome] += 1
        if weight is not None:
            area[outcome] += weight
    require(smallest is not None, "The source and target have no sampled overlap along the given normal.")
    return {"counts":counts, "min":smallest, "max":largest}, area


def positive(request, key):
    value = request[key]
    require(type(value) in (float,int) and np.isfinite(value) and value > 0, f"{key} must be positive.")
    return value


def audit(nodes, tet10, displacement, request):
    require(request["schema_version"] == 1 and isinstance(request.get("state"), dict) and request["state"],
            "Supply the schema version and the accepted field state.")
    tol = positive(request,"projection_tolerance_mm")
    band = positive(request,"gap_band_mm")
    plane_tol = positive(request,"reference_plane_tolerance_mm")
    area_tol = positive(request,"relative_area_tolerance")
    subdivisions = request.get("subdivisions", 2)
    require(type(subdivisions) is int and 1 <= subdivisions <= 8, "Choose 1 to 8 subintervals per edge.")
    frame = projection_frame(request["target_outward_normal"])
    ids, xyz_m, tet, _ = read_tables(nodes.read_bytes(), tet10.read_bytes(), curved_native=True)
    xyz = xyz_m*1000
    u = read_vectors(displacement,["id","ux_mm","uy_mm","uz_mm"])
    require(set(u).issubset(set(ids)), "Field contains a node outside the mesh.")
    triangles, owners, _, components = exterior_topology(tet)
    groups = {}
    origin = xyz[0]
    reference = (xyz-origin) @ frame
    current = reference.copy()
    body_components = []
    for role, owner_on_positive_side in (("source",True),("target",False)):
        spec = request[role]
        face_nodes, take = select_exterior(ids, triangles, spec)
        require(set(ids[face_nodes]).issubset(u), f"Field does not cover every node on {role}.")
        faces = triangles[take]
        heights = reference[face_nodes, 2]
        require(np.ptp(heights) <= plane_tol, f"{role} is not initially planar along the declared normal.")
        owner_heights = reference[tet[owners[take], :4], 2].mean(axis=1)
        face_heights = reference[faces[:, :3], 2].mean(axis=1)
        difference = owner_heights - face_heights
        require(np.all(difference > 0) if owner_on_positive_side else np.all(difference < 0),
                "Declared target normal or face ordering places owners on the wrong side.")
        component = np.unique(components[owners[take]])
        require(len(component)==1, f"{role} belongs to multiple solids.")
        body_components.append(component[0])
        area_ref = sum(w*np.linalg.norm(cross,axis=1).sum()
                       for _,_,cross,w in surface_rule(reference[faces],QUADRATURE))
        area_cad = positive(spec,"cad_area_mm2")
        require(abs(area_ref-area_cad) <= area_tol*area_cad, f"{role} mesh area differs from its CAD area.")
        current[face_nodes] += np.asarray([u[node] for node in ids[face_nodes]]) @ frame
        groups[role] = {"faces":faces, "nodes":face_nodes, "id":spec["id"],
                        "reference_plane_coordinate_from_origin_mm":float(heights.mean()),
                        "reference_plane_height_range_mm":[float(heights.min()),float(heights.max())],
                        "reference_area_mm2":float(area_ref),"cad_area_mm2":area_cad}
    left,right = groups["source"],groups["target"]
    require(body_components[0] != body_components[1] and not np.intersect1d(left["nodes"],right["nodes"]).size,
            "The two contact traces must have different solid owners and disjoint node IDs.")
    require(left["id"] != right["id"], "Use different CAD selection IDs for source and target.")
    initial = left["reference_plane_coordinate_from_origin_mm"]-right["reference_plane_coordinate_from_origin_mm"]
    target = ProjectedTarget(current,right["faces"],tol)
    rule = refined_rule(subdivisions)
    nodes_as_samples = ((current[node],np.array([node]),None,None) for node in left["nodes"])
    nodal,_ = sample_gap(nodes_as_samples,target,xyz,ids,frame,origin,band)
    faces = left["faces"]
    points = current[faces]
    internal_samples = (
        (source, face, bary, area)
        for bary, n, cross, w in surface_rule(points,rule)
        for face, source, area in zip(faces, n @ points, w*np.linalg.norm(cross,axis=1),strict=True)
    )
    interior,area = sample_gap(internal_samples,target,xyz,ids,frame,origin,band)
    interior.update(area_mm2_by_gap_band=area, integrated_deformed_source_area_mm2=sum(area.values()))
    return {"schema_version":1,"state":request["state"],"method":"deformed Tri6 to deformed Tri6 along fixed reference target normal",
            "initial_plane_gap_mm":initial,"normal_xyz":frame[:,2].tolist(),"projection_origin_global_mm":origin.tolist(),
            "gap_band_mm":band,"projection_tolerance_mm":tol,"source_subdivisions_per_edge":subdivisions,
            "selection":{role:{key:value for key,value in group.items() if key not in {"nodes","faces"}}
                         | {"face_count":len(group["faces"]), "node_count":len(group["nodes"])}
                         for role, group in groups.items()},
            "source_nodes":nodal,"source_surface_quadrature":interior}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for arg in ("nodes","tet10","displacements","request","output"):
        cli.add_argument(f"--{arg}",type=Path,required=True)
    args = cli.parse_args()
    try:
        inputs = {name:getattr(args,name) for name in ("nodes","tet10","displacements","request")}
        hashes = {name:digest(path) for name,path in inputs.items()}
        request = json.loads(args.request.read_text(encoding="utf-8"))
        result = audit(args.nodes,args.tet10,args.displacements,request)
        require(all(digest(path)==hashes[name] for name,path in inputs.items()), "An audit input changed during readback.")
        result["input_sha256"] = hashes
        with args.output.open("x",encoding="utf-8") as stream:
            json.dump(result,stream,indent=2,allow_nan=False)
            stream.write("\n")
    except (OSError,ValueError,TypeError,KeyError,np.linalg.LinAlgError) as error:
        cli.exit(2,f"{error}\n")
    print(f"Sampled direct face gap {result['source_surface_quadrature']['min']['signed_gap_mm']:.9g} mm.")
    return 0


if __name__=="__main__":
    raise SystemExit(main())
