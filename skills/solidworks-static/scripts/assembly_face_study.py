"""Compare full planar Tet10 face fields without mixing contact sides or relaxing peak checks."""
import argparse
from itertools import combinations
import json
from pathlib import Path
import subprocess

import numpy as np
from scipy.spatial import cKDTree

import assembly_convergence as peaks
from machine_loads import require


# SolidWorks native node order: four corners followed by the six edge nodes.
_EDGE = {key: j+4 for j, key in enumerate(((0, 1), (1, 2), (0, 2), (0, 3), (1, 3), (2, 3)))}
_SPLIT = np.array([[0, 3, 5], [3, 1, 4], [5, 4, 2], [3, 4, 5]])
_QUAD = (np.ones((3, 3))+3*np.eye(3))/6


def _triangles(tet, ids, xyz):
    """Recover the exterior Tri6 faces. Require all six nodes, including the midside nodes."""
    selected = np.isin(tet, ids)
    parts = []
    for a, b, c in combinations(range(4), 3):
        cols = [a, b, c, _EDGE[a, b], _EDGE[b, c], _EDGE[a, c]]
        mask = selected[:, [a, b, c]].all(axis=1)
        require(selected[mask][:, cols].all(), "Incomplete or incorrectly ordered Tet10 face")
        patch = tet[mask][:, cols]
        # Establish the material side from the opposite corner, not a requested radial direction.
        opposite = xyz[tet[mask, 6-a-b-c]]
        p, q, r = xyz[patch[:, :3]].transpose(1, 0, 2)
        side = np.sum(np.cross(q-p, r-p)*(opposite-p), axis=1)
        require((side != 0).all(), "Degenerate tetrahedron at selected face")
        patch[side > 0] = patch[side > 0][:, [0, 2, 1, 5, 4, 3]]
        parts.append(patch)
    faces = np.vstack(parts)
    require(len(faces) and np.array_equal(np.unique(faces), np.sort(ids)), "Face group not fully reconstructed")
    require(len(np.unique(np.sort(faces[:, :3], axis=1), axis=0)) == len(faces),
            "Internal or duplicate face")
    mids = {}
    for i, j, k, ij, jk, ik in faces:
        for u, v, middle in ((i, j, ij), (j, k, jk), (i, k, ik)):
            key = (min(u, v), max(u, v))
            require(mids.setdefault(key, middle) == middle, "Inconsistent shared edge node")
    require(len(set(mids.values())) == len(mids)
            and not set(faces[:, :3].ravel()).intersection(mids.values()), "Inconsistent Tet10 node roles")
    tri = faces[:, _SPLIT].reshape(-1, 3)
    a, b, c = xyz[tri].transpose(1, 0, 2)
    normals = np.cross(b-a, c-a)
    area = .5*np.linalg.norm(normals, axis=1)
    require(np.all(area > 0), "Degenerate face subdivision")
    direction = normals[::4].repeat(4, axis=0)
    require((np.sum(normals*direction, axis=1) > 0).all(), "Folded or misordered midside nodes")
    edges, counts = np.unique(np.sort(tri[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2), axis=1),
                              axis=0, return_counts=True)
    rim = edges[counts == 1]
    require(len(rim) and counts.max() <= 2 and (np.unique(rim, return_counts=True)[1] == 2).all(),
            "Nonmanifold surface or open face rim")
    return tri, area, rim


def _rim_distance(points, edges):
    a, b = edges.transpose(1, 0, 2)
    along = b-a
    dist = []
    for p in points:
        t = np.clip(np.sum((p-a)*along, axis=1)/np.sum(along**2, axis=1), 0., 1.)
        dist.append(np.linalg.norm(p-a-along*t[:, None], axis=1).min())
    return dict(min_mm=min(dist), max_mm=max(dist))


def _surface(read, face, raw):
    """Join by native node ID. Coincident nodes on other components are never merged."""
    ids, xyz = peaks._table(read("reopened/nodes.csv"), "id,x_mm,y_mm,z_mm")
    du, u = peaks._table(read("reopened/displacements.csv"), "id,ux_mm,uy_mm,uz_mm")
    sv, stress = peaks._table(read("reopened/equivalent-stress.csv"), "id,von_MPa")
    _, nodes = peaks._table(read("reopened/tet10.csv"), "id,n1,n2,n3,n4,n5,n6,n7,n8,n9,n10")
    require(np.array_equal(ids, du) and np.array_equal(ids, sv) and np.all(stress >= 0), "Inconsistent nodal fields")
    groups = peaks._json(read("reopened/face-node-groups.json"))["selection_node_sets"]
    matches = [g for g in groups if all(g[k] == v for k, v in face.items())]
    require(len(matches) == 1, "Ambiguous face selection")
    group = matches[0]

    def locate(native):
        loc = np.searchsorted(ids, native)
        require(np.all(loc < len(ids)) and np.array_equal(ids[loc], native), "Unknown connectivity node")
        return loc

    selected = locate(group["ids"])
    require(len(selected) == raw["regional_nodes"] and len(selected) >= 6, "Inconsistent face membership")
    tri, area, rim = _triangles(locate(nodes), selected, xyz)
    center = xyz[selected].mean(axis=0)
    normal = np.linalg.svd(xyz[selected]-center, full_matrices=False)[2][-1]
    plane_tol = 1e-6*max(1., np.ptp(xyz[selected], axis=0).max())
    require(np.abs((xyz[selected]-center)@normal).max() <= plane_tol, "Expected one planar face")
    A = group["area_mm2"]
    require(peaks._numeric(A) and A > 0, "Missing face area")
    values = np.column_stack((stress, u))[tri]
    weights = np.repeat(area/3, 3)
    fields = (_QUAD@values).reshape(-1, 4)
    def mean(v):
        return np.average(v, weights=weights)

    summary = dict(cad_area_mm2=A, tessellated_area_mm2=area.sum(), relative_area_error=abs(area.sum()/A-1),
                   tri6_count=len(tri)//4, nodes=len(selected), stress_area_mean_MPa=mean(fields[:, 0]),
                   stress_rms_MPa=np.sqrt(mean(fields[:, 0]**2)),
                   displacement_rms_mm=np.sqrt(mean((fields[:, 1:]**2).sum(axis=1))),
                   stress_peak_to_rim=_rim_distance(raw["stress"]["xyz_mm"], xyz[rim]))
    return dict(xyz=xyz[tri], values=values, fields=fields, weights=weights,
                center=center, normal=normal, tolerance=plane_tol, summary=summary)


def _interpolate(points, mesh, components):
    """Linear interpolation within real subtriangles. Do not fill holes by retriangulating."""
    xy = mesh["xyz"][:, :, components]
    centers = xy.mean(axis=1)
    radius = np.linalg.norm(xy-centers[:, None], axis=2).max()
    locator = cKDTree(centers)
    inverse = np.linalg.inv((xy[:, 1:]-xy[:, :1]).transpose(0, 2, 1))
    hit = np.zeros(len(points), bool)
    values = np.zeros((len(points), 4))
    for start in range(0, len(points), 256):
        p = points[start:start+256, components]
        lists = locator.query_ball_point(p, radius*(1+1e-10))
        j = np.concatenate(lists).astype(int)
        if not len(j):
            continue
        i = np.repeat(np.arange(len(p)), list(map(len, lists)))
        yz = np.einsum("nij,nj->ni", inverse[j], p[i]-xy[j, 0])
        bary = np.column_stack((1-yz.sum(axis=1), yz))
        inside = i[bary.min(axis=1) > 1e-9]
        require(len(inside) == len(np.unique(inside)), "Overlapping face triangles")
        ok = bary.min(axis=1) >= -1e-9
        ids = i[ok]+start
        hit[ids] = True
        values[ids] = np.einsum("ni,nij->nj", bary[ok], mesh["values"][j[ok]])
    return hit, values


def _compare(first, second):
    """Integrate in both directions on corresponding surfaces, always normalizing by the coarser field."""
    distance = (second["xyz"]-first["center"])@first["normal"]
    require(abs(distance).max() <= first["tolerance"]+second["tolerance"], "Face plane changed")
    require(np.isclose(first["summary"]["cad_area_mm2"], second["summary"]["cad_area_mm2"],
                       rtol=1e-6, atol=0), "CAD face area changed")
    axes = np.delete(np.arange(3), np.argmax(abs(first["normal"])))
    samples = []
    for src, dst in ((first, second), (second, first)):
        points = (_QUAD@src["xyz"]).reshape(-1, 3)
        keep, other = _interpolate(points, dst, axes)
        require(keep.any(), "Meshes have no common quadrature points")
        w = src["weights"][keep]
        coarse, fine = src["fields"][keep], other[keep]
        if dst is first:
            coarse, fine = fine, coarse
        diff = fine-coarse
        s = dict(unmapped_fraction=1-w.sum()/src["weights"].sum())
        for label, sl in (("stress", slice(0, 1)), ("displacement", slice(1, 4))):
            square = np.sum(diff[:, sl]**2, axis=1)
            base = w@np.sum(coarse[:, sl]**2, axis=1)
            s[label+"_relative_l2"] = np.sqrt((w@square)/base) if base > 0 else None
            s[label+"_max_difference_xyz_mm"] = points[keep][square.argmax()].tolist()
        samples.append(s)
    return samples


def evaluate(plan):
    peaks._fields(plan, "schema peak_plan limits", "face study")
    require(plan["schema"] == "assembly-face-study-v1", "Unsupported face study")
    source, limits = plan["peak_plan"], plan["limits"]
    peaks._validate(source)
    peaks._fields(source["region"], "face_group", "one complete approved planar face")
    peaks._fields(limits, "relative_area_error unmapped_fraction stress_relative_l2 displacement_relative_l2",
                  "face limits")
    require(all(peaks._numeric(t) and 0 <= t < 1 for t in limits.values()), "Invalid face limits")
    gate = peaks.evaluate(source)
    require(not gate["reasons"], "Cannot compare levels: "+", ".join(gate["reasons"]))
    rows, changes, reasons = [], [], []
    previous = None
    for i, (ref, raw) in enumerate(zip(source["levels"], gate["levels"], strict=True), 1):
        path = Path(ref["manifest"])
        files = peaks._json(peaks._pinned(path, ref["manifest_sha256"]))["files"]
        hashes = {entry["path"]: entry["sha256"] for entry in files}

        def read(name):
            return peaks._pinned(path.parent/name, hashes[name])
        current = _surface(read, source["region"]["face_group"], raw)
        rows.append(dict(level=i, **current["summary"]))
        if rows[-1]["relative_area_error"] > limits["relative_area_error"]:
            reasons.append(f"area_at_{i}")
        if previous is not None:
            samples = _compare(previous, current)
            changes.append(dict(to_level=i, coarse_sampling=samples[0], fine_sampling=samples[1]))
            for k in ("unmapped_fraction", "stress_relative_l2", "displacement_relative_l2"):
                if any(s[k] is None or s[k] > limits[k] for s in samples):
                    reasons.append(f"{k}_at_{i}")
        previous = current
    return dict(scope="one_planar_face_nodal_fields", peak_result=gate, limits=limits, levels=rows,
                transitions=changes, field_reasons=reasons, field_converged=not reasons,
                converged=gate["converged"] and not reasons, design_acceptance=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = evaluate(peaks._json(peaks._pinned(args.plan, args.sha256)))
        result.update(input_sha256=args.sha256, module_sha256={
            name: peaks._digest(Path(__file__).with_name(name).read_bytes())
            for name in ("assembly_face_study.py", "assembly_convergence.py", "machine_loads.py")})
        message = json.dumps(result, allow_nan=False, ensure_ascii=False, indent=2)
        with args.output.open("x", encoding="utf-8") as out:
            out.write(message)
    except (ArithmeticError, ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(converged=result["converged"], peak_converged=result["peak_result"]["converged"],
                          field_reasons=result["field_reasons"], output=str(args.output))))
    return 0 if result["converged"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
