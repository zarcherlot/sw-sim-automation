
"""Transfer reopened SOLIDWORKS modal meshes to a local CalculiX solve."""
import argparse
import csv
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import subprocess

import numpy as np
from ccx_static_evidence import cells, check_coordinates, format_ccx_real, frd_vectors, keyword_blocks, number


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_mesh(run):
    tables = run / "mesh-reopened"
    receipt = read(run / "modal-run.json")
    native = receipt["reopened"]
    nodes, elements = tables / "nodes.csv", tables / "elements.csv"
    require(digest(nodes)==native["nodes_sha256"] and digest(elements)==native["elements_sha256"],
            "Reopened modal table fingerprints differ.")
    for tag in "model","cwr":
        path = run / receipt[tag]
        require(path.resolve().is_relative_to(run.resolve()) and digest(path)==receipt[tag+"_sha256"],
                f"Native {tag} fingerprint differs.")
    with nodes.open(encoding="utf-8-sig", newline="") as stream:
        xyz = {int(row["id"]):np.array([float(row[axis+"_m"]) for axis in "xyz"])
               for row in csv.DictReader(stream)}
    with elements.open(encoding="utf-8-sig", newline="") as stream:
        items = [[int(float(x)) for x in row] for row in itertools.islice(csv.reader(stream),1,None)]
    require(len(xyz)==native["nodes"] and len(items)==native["elements"] and len(set(row[0] for row in items))==len(items),
            "Modal mesh counts or IDs differ.")
    return xyz,items


def ordered_elements(xyz, items, family, quadratic):
    if family=="solid":
        corners=4
        edges=((0,1),(1,2),(2,0),(0,3),(1,3),(2,3))
    elif family in ("shell","membrane"):
        corners=3
        edges=((0,1),(1,2),(2,0))
    else:
        corners=2
        edges=()
    count=corners+(len(edges) if quadratic else 0)
    result=[]
    for item in items:
        eid,*raw=item
        ids=raw[:count]
        require(len(ids)==count and len(set(ids))==count and all(n in xyz for n in ids),
                f"Element {eid} contains invalid connectivity.")
        top=ids[:corners]
        if family=="solid":
            a,b,c,d=(xyz[key] for key in top)
            determinant=float(np.dot(b-a,np.cross(c-a,d-a)))
            require(abs(determinant)>1e-18,f"Degenerate tetrahedron {eid}.")
            if determinant<0:
                top[1],top[2]=top[2],top[1]
        if family=="membrane":
            a,b,c=(xyz[key] for key in top)
            determinant=float(np.cross(b-a,c-a)[2])
            require(abs(determinant)>1e-18,f"Degenerate plane-stress triangle {eid}.")
            if determinant<0:
                top[1],top[2]=top[2],top[1]
        if count>corners:
            mid=ids[corners:]
            targets=np.array([(xyz[top[a]]+xyz[top[b]])*.5 for a,b in edges])
            points=np.array([xyz[m] for m in mid])
            score=np.sum((targets[:,None,:]-points[None,:,:])**2,axis=2)
            order=score.argmin(axis=1).tolist()
            if len(set(order))!=len(order):
                from scipy.optimize import linear_sum_assignment
                _,order=linear_sum_assignment(score)
            for (a,b),i in zip(edges,order):
                require(math.sqrt(float(score[edges.index((a,b)),i]))<0.3*float(np.linalg.norm(xyz[top[a]]-xyz[top[b]])),
                        f"Cannot pair curved midside node in element {eid}.")
            top += [mid[i] for i in order]
        result.append((eid,top))
    return result


def target_nodes(item, xyz):
    nodes=item.get("nodes")
    if nodes:
        return list(nodes)
    geometry=item["geometry"]
    if geometry["kind"]=="vertex":
        point=np.array(geometry["xyz_m"])
        match=[key for key,value in xyz.items() if np.linalg.norm(point-value)<2e-7]
        require(len(match)==1,"A fixture vertex does not map to one mesh node.")
        return match
    raise ValueError(f"No native nodes for modal fixture entity {geometry['kind']}.")


def axis_of(vector):
    vector=np.asarray(vector,dtype=float)
    require(vector.shape==(3,) and np.isfinite(vector).all(),"Missing restraint direction.")
    axis=int(np.argmax(np.abs(vector)))
    require(abs(abs(vector[axis])-1)<1e-7 and np.linalg.norm(np.delete(vector,axis))<1e-7,
            f"Constraint direction is not global-axis aligned: {vector}.")
    return axis+1


def direction_basis(normal):
    axis = np.asarray(normal, dtype=float)
    require(axis.shape == (3,) and np.isfinite(axis).all(), "Missing modal restraint normal.")
    size = np.linalg.norm(axis)
    require(size > 0, "Zero modal restraint normal.")
    axis = axis / size
    tangent = np.cross(axis, np.eye(3)[np.argmin(abs(axis))])
    tangent /= np.linalg.norm(tangent)
    return np.stack((axis, tangent, np.cross(axis, tangent)))


def reference_basis(reference, coordinate_type, position, flags):
    if coordinate_type == 1:
        transform = np.asarray(reference.get("plane_transform"), dtype=float)
        require(transform.ndim == 1 and len(transform) >= 9 and np.isfinite(transform).all(),
                "Missing verified Cartesian restraint frame.")
        basis = transform[:9].reshape(3, 3)
        require(np.allclose(basis @ basis.T, np.eye(3), rtol=0, atol=1e-7),
                "Cartesian restraint frame must be orthonormal.")
        return basis
    require(coordinate_type == 3, "Modal restraint uses an unsupported coordinate system.")
    points = np.asarray(reference.get("axis_points_m"), dtype=float)
    require(points.shape == (2, 3) and np.isfinite(points).all(), "Missing axis for modal restraint.")
    axis_basis = direction_basis(points[1] - points[0])
    axis = axis_basis[0]
    radial = position - points[0]
    radial -= np.dot(radial, axis) * axis
    radius = np.linalg.norm(radial)
    if radius <= 1e-9:
        require(not any(flags[i] for i in (0, 1, 3, 4)),
                "A radial or tangential restraint intersects its reference axis.")
        radial = axis_basis[1]
    else:
        radial /= radius
    return np.stack((radial, np.cross(axis, radial), axis))


def independent_rows(directions, width):
    """Eliminate duplicate constraints and choose distinct, well-scaled dependent DOFs."""
    rows = np.asarray(directions, dtype=float)[:, :width].copy()
    pivots = []
    for index in range(min(rows.shape)):
        tail = abs(rows[index:])
        i, pivot = np.unravel_index(tail.argmax(), tail.shape)
        if tail[i, pivot] < 1e-9:
            break
        rows[[index, i + index]] = rows[[i + index, index]]
        rows[index] /= rows[index, pivot]
        scale = rows[:, pivot].copy()
        scale[index] = 0
        rows -= scale[:, None]*rows[index]
        pivots.append(int(pivot))
    rows[abs(rows) < 1e-9] = 0
    return list(zip(pivots, rows))


def fixture_constraints(definition, xyz, overrides, max_dof=6):
    directions = {}
    for boundary in definition["boundaries"]:
        if boundary["State"]!=0:
            continue
        require(boundary["Type"]==2,f"Non-restraint {boundary['Name']} requires a modal load adapter.")
        param=boundary["parameters"]
        require(param and param["kind"]=="restraint",f"Missing restraint readback: {boundary['Name']}.")
        kind=param["restraint_type"]
        if boundary["Name"] in overrides:
            supplied=overrides[boundary["Name"]]
            used=[node for node,point in xyz.items() if np.linalg.norm(point-np.asarray(supplied["point_m"]))<2e-7]
            require(len(used)==1,f"Unverified joint location for {boundary['Name']}.")
            degrees = supplied["dofs"]
            require(degrees and all(type(dof) is int and 1 <= dof <= 6 for dof in degrees),
                    "Approved joint overrides must specify valid global DOFs.")
            for dof in degrees:
                directions.setdefault((used[0], (dof-1)//3*3), []).append(np.eye(3)[(dof-1)%3])
            continue
        require(boundary["selected"],f"Missing modal restraint selections for {boundary['Name']}.")
        for item in boundary["selected"]:
            nodes=target_nodes(item,xyz)
            require(nodes and set(nodes) <= xyz.keys(), "A fixture references unknown mesh nodes.")
            if kind=="swsRestraintTypeFixed":
                directions_at_node = [(i, np.eye(3)[i % 3]) for i in range(6)]
            elif kind=="swsRestraintTypeImmovable":
                directions_at_node = list(enumerate(np.eye(3)))
            else:
                flags=param["translation_enabled"]+param["rotation_enabled"]
                values = param["translation"]+param["rotation"]
                require(len(flags)==len(values)==6 and all(type(flag) is bool for flag in flags) and
                        all(not enabled or abs(value)<1e-12 for enabled,value in zip(flags,values)),
                        "Invalid or nonzero modal restraint.")
                if kind in ("swsRestraintTypeFlatFace","swsRestraintTypeSymmetric") and not any(flags):
                    normal, tangent, transverse = direction_basis(item["geometry"].get("normal"))
                    directions_at_node = [(0, normal)]
                    if kind=="swsRestraintTypeSymmetric":
                        directions_at_node.extend(((3, tangent), (4, transverse)))
                else:
                    require(any(flags), f"Unsupported modal restraint {kind} without component flags.")
                    reference = boundary.get("reference") or {}
                    for node in nodes:
                        basis = reference_basis(reference, param["coordinate_type"], xyz[node], flags)
                        for i, enabled in enumerate(flags):
                            if enabled:
                                directions.setdefault((node, (i//3)*3), []).append(basis[i%3])
                    continue
            for node in nodes:
                for i, direction in directions_at_node:
                    directions.setdefault((node, (i//3)*3), []).append(direction)
    fixed, equations = {}, {}
    for (node, start), rows in sorted(directions.items()):
        width = min(3, max_dof - start)
        if width <= 0:
            continue
        for pivot, row in independent_rows(rows, width):
            tail = [(start+i+1, float(v)) for i,v in enumerate(row) if i != pivot and v]
            dof = start+pivot+1
            if tail:
                equations.setdefault(node, []).append([(dof, 1.0), *tail])
            else:
                fixed.setdefault(node, set()).add(dof)
    return fixed, equations


def fixture_dofs(definition, xyz, overrides):
    fixed, equations = fixture_constraints(definition, xyz, overrides)
    require(not equations, "This solver requires axis-aligned restraint subspaces.")
    return fixed, {}, None


def contact_scope(definition):
    evidence = definition.get("contact")
    solids = len(definition.get("solid_geometry", ()))
    active_materials = [row for row in definition["materials"] if row.get("State", 0) == 0]
    if evidence is None:
        require(solids <= 1 and len(active_materials) == 1,
                "Re-export a multiregion modal study to establish its contact scope.")
        return "legacy_single_region"
    require(isinstance(evidence, dict) and {"local_sets", "component_overrides", "sheet_bodies", "global_contact"} <= evidence.keys(),
            "Incomplete modal contact inventory.")
    require(evidence["global_contact"] in {"free","interacting"} and
            all(type(evidence[key]) is int and evidence[key]>=0 for key in ("local_sets","component_overrides","sheet_bodies")),
            "Invalid modal contact inventory.")
    require(evidence["local_sets"] == 0 and evidence["component_overrides"] == 0,
            "Contact sets or component overrides require an explicit interaction transfer.")
    bodies = solids + evidence["sheet_bodies"]
    require(bodies <= 1 or evidence["global_contact"] == "free",
            "Interacting bodies require an explicit contact or coupling transfer.")
    return "no_interactions"


def check_legacy_mesh_region(elements, corners):
    # An old archive cannot establish whether disconnected element regions interacted.
    adjacent, faces = [set() for _ in elements], {}
    for index, (_, ids) in enumerate(elements):
        for face in itertools.combinations(sorted(ids[:corners]), corners-1):
            other = faces.setdefault(face,index)
            if other!=index:
                adjacent[index].add(other)
                adjacent[other].add(index)
    pending, seen = [0], {0}
    while pending:
        fresh = adjacent[pending.pop()]-seen
        seen.update(fresh)
        pending.extend(fresh)
    require(len(seen)==len(elements),"Re-export the disconnected modal mesh with its native contact inventory.")


def section(definition, family):
    active=[row for row in definition["materials"] if row["State"]==0] if family in ("shell","membrane") else definition["materials"]
    require(active,"No active modal material.")
    unified=[]
    for item in active:
        material=item["material"]
        props=material["properties_SI"]
        require(material["model_type"]==0 and not any(props[k]["temperature_curve"] for k in ("EX","NUXY","DENS")),
                "Modal material is not constant isotropic elasticity.")
        young,poisson,density=(float(props[k]["value"]) for k in ("EX","NUXY","DENS"))
        require(young>0 and density>0 and -1<poisson<.5,"Invalid modal material constants.")
        thickness=None
        if family in ("shell","membrane"):
            factor={0:1e-3,1:1e-2,2:1,3:.0254,4:.3048}.get(item["ShellUnit"])
            require(factor is not None and item["ShellThickness"]>0 and item["ShellOffsetOption"]==0 and
                    item["Formulation"] in (0,1),"Unsupported shell thickness, offset or formulation.")
            thickness=item["ShellThickness"]*factor
        unified.append((young,poisson,density,thickness))
    first=unified[0]
    require(all(all(a==b or a is not None and b is not None and math.isclose(a,b,rel_tol=1e-10)
                    for a,b in zip(item,first)) for item in unified),"Modal deck requires a homogeneous section and material.")
    return first


def export_deck(run, output, config):
    field_encoding = config.get("field_encoding", "ascii")
    require(field_encoding in ("ascii", "binary"), "Modal field encoding must be ascii or binary.")
    receipt = read(run/"modal-run.json")
    for name, key in (("definition.json", "definition_sha256"),
                      ("definition-reopened.json", "reopened_definition_sha256")):
        if key in receipt:
            require(digest(run/name) == receipt[key], f"The archived {name} fingerprint differs.")
    model=read(run/"definition.json")
    native=read(run/"definition-reopened.json")
    require(all(model[k]==native[k] for k in ("study","configuration","analysis_type","mesh_type","mesh_quality")),
            "The reopened modal study does not match the archived setup.")
    require(model.get("contact") == native.get("contact"), "The modal contact scope changed on reopen.")
    scope = contact_scope(model)
    options = model.get("options", {})
    require(not options.get("UseSoftSpring2") and not options.get("ThermalResults"),
            "Soft-spring or thermally prestressed modes need a separate transfer.")
    xyz,items=load_mesh(run)
    family={0:"solid",1:"shell",2:"shell",4:"beam"}.get(model["mesh_type"])
    require(family in ("solid","shell"),f"No tested CalculiX section for {family}.")
    if config.get("membrane_xy"):
        require(family=="shell" and np.ptp([point[2] for point in xyz.values()])<2e-7,
                "Membrane approximation requires a planar XY mid-surface.")
        family="membrane"
    quadratic=model["mesh_quality"]==1
    element_type={("solid",True):"C3D10",("solid",False):"C3D4",("shell",True):"S6",
                  ("shell",False):"S3",("membrane",True):"CPS6",("membrane",False):"CPS3"}[family,quadratic]
    elements=ordered_elements(xyz,items,family,quadratic)
    require(elements,"The reopened modal mesh has no elements.")
    if scope=="legacy_single_region":
        check_legacy_mesh_region(elements,4 if family=="solid" else 3)
    used=set(node for _,ids in elements for node in ids)
    geometric=config.get("shell_regions")
    support_evidence=[]
    if geometric:
        require(family=="shell","Planar shell regions are required for this transfer.")
        from modal_shell_regions import assign_regions,match_fixtures
        model,support_evidence=match_fixtures(model,xyz,elements)
        regions=assign_regions(model,xyz,elements,section)
        first=regions[0][0]
        young,poisson,density,thickness=(first[k] for k in ("young_Pa","poisson","density_kg_m3","thickness_m"))
    else:
        young,poisson,density,thickness=section(model,family)
    max_dof = {"solid": 3, "membrane": 2, "shell": 6}[family]
    constraints,equations=fixture_constraints(model,xyz,config.get("fixtures",{}),max_dof)
    require((constraints.keys() | equations.keys()) <= used,"A restraint refers to an unused mesh node.")
    material_source="saved study"
    if family in ("membrane","shell") and any(
            row.get("material_source")=="shell default material"
            for row in model["materials"] if row["State"]==0):
        approved=config.get("approved_shell_material")
        require(not geometric and approved is not None and
                all(row.get("material_source")=="shell default material" for row in model["materials"] if row["State"]==0),
                "An unassigned shell requires an approved explicit material source.")
        young,poisson,density=(float(approved[key]) for key in ("young_Pa","poisson","density_kg_m3"))
        require(all(map(math.isfinite,(young,poisson,density))) and young>0 and density>0 and -1<poisson<.5,"Invalid explicit modal material.")
        material_source=approved["provenance"]
        require(isinstance(material_source,str) and material_source.strip(),"Missing approved shell material provenance.")
    output.mkdir(parents=True,exist_ok=True)
    names={node:row for row,node in enumerate(sorted(used),1)}
    path=output/"modal.inp"
    lines=["*HEADING","SolidWorks mesh modal verification","*NODE,NSET=ALLNODES"]
    origin_z=float(np.mean([xyz[node][2] for node in used])) if family=="membrane" else None
    # CalculiX planar elements require z=0. Move the coincident native XY mid-surface rigidly to that plane.
    points={node:np.array([xyz[node][0],xyz[node][1],0.0]) for node in used} if family=="membrane" else xyz
    lines += [",".join([str(names[i]),*(f"{x:.12g}" for x in points[i])]) for i in sorted(used)]
    if geometric:
        for region,rows in regions:
            key=region["name"]
            lines.append(f"*ELEMENT,TYPE={element_type},ELSET={key}")
            lines.extend(",".join([str(eid),*(str(names[node]) for node in ids)]) for eid,ids in rows)
            lines += [f"*MATERIAL,NAME=M{key}","*ELASTIC",f"{region['young_Pa']:.12g},{region['poisson']:.12g}",
                      "*DENSITY",f"{region['density_kg_m3']:.12g}",
                      f"*SHELL SECTION,ELSET={key},MATERIAL=M{key}",f"{region['thickness_m']:.12g}"]
    else:
        lines += [f"*ELEMENT,TYPE={element_type},ELSET=BODY"]
        lines += [",".join([str(eid),*(str(names[node]) for node in ids)]) for eid,ids in elements]
        lines += ["*MATERIAL,NAME=PART","*ELASTIC",f"{young:.12g},{poisson:.12g}","*DENSITY",f"{density:.12g}"]
        if family=="shell":
            lines += ["*SHELL SECTION,ELSET=BODY,MATERIAL=PART",f"{thickness:.12g}"]
        else:
            lines += ["*SOLID SECTION,ELSET=BODY,MATERIAL=PART"]
            if family=="membrane": lines.append(f"{thickness:.12g}")
    rows=[f"{names[node]},{dof},{dof}" for node,dofs in sorted(constraints.items()) for dof in sorted(dofs)]
    if rows: lines += ["*BOUNDARY",*rows]
    for node, constraints_at_node in equations.items():
        for terms in constraints_at_node:
            values = ",".join(f"{names[node]},{dof},{format_ccx_real(weight)}" for dof,weight in terms)
            lines.extend(("*EQUATION", str(len(terms)), values))
    output_keyword = "*NODE OUTPUT" if field_encoding == "binary" else "*NODE FILE"
    output_keyword += ",OUTPUT=2D"
    lines += ["*STEP","*FREQUENCY",str(config["mode_count"]),output_keyword,"U","*END STEP"]
    path.write_text("\n".join(lines)+"\n",encoding="ascii",newline="\n")
    model_source={"family":family,"element_type":element_type,"nodes":len(used),"elements":len(elements),
                  "young_Pa":young,"poisson":poisson,"density_kg_m3":density,"thickness_m":thickness,
                  "material_source":material_source,"native_midplane_z_m":origin_z,
                  "boundary_rows":len(rows),"deck_sha256":digest(path),"native_ids":list(sorted(used)),
                  "contact_scope":scope,"constraint_equations":{names[node]: eq for node,eq in equations.items()}}
    if geometric:
        model_source.update(regions=[spec for spec,_ in regions],fixture_coverage=support_evidence)
    if field_encoding == "binary":
        model_source["field_encoding"] = field_encoding
    write(output/"transfer.json",model_source)
    return path


def parse_spectrum(path):
    text=path.read_text(encoding="ascii",errors="replace")
    match=re.search(r"E\s*I\s*G\s*E\s*N\s*V\s*A\s*L\s*U\s*E\s*O\s*U\s*T\s*P\s*U\s*T",text,re.I)
    require(match,"Missing CalculiX eigenvalue table.")
    values=[]
    numeric=re.compile(r"\s*(\d+)\s+([+0-9.EeDd-]+)\s+([+0-9.EeDd-]+)\s+([+0-9.EeDd-]+)(?:\s+[+0-9.EeDd-]+)?\s*$")
    for line in text[match.end():].splitlines():
        row=numeric.fullmatch(line)
        if not row:
            if values and line.strip(): break
            continue
        number=int(row[1])
        if number!=len(values)+1: break
        lam,angular,hz=[float(row[i].replace("D","E").replace("d","e")) for i in (2,3,4)]
        require(all(math.isfinite(v) for v in (lam,angular,hz)),"Non-finite eigenvalue row.")
        if lam>1e-5:
            require(math.isclose(angular*angular,lam,rel_tol=5e-5) and math.isclose(hz*2*math.pi,angular,rel_tol=5e-5),
                    "Eigenvalue and frequency columns disagree.")
        values.append({"mode":number,"eigenvalue_rad2_s2":lam,"angular_rad_s":angular,"hz":hz})
    require(values,"CalculiX eigenvalue table is empty.")
    return values


def read_deck_nodes(path):
    """Read the explicit Cartesian nodes of a generated modal input."""
    nodes = {}
    with path.open(encoding="ascii") as stream:
        for keyword, options, rows in keyword_blocks(stream):
            if keyword != "NODE":
                continue
            require(set(options) <= {"NSET", "SYSTEM"} and options.get("SYSTEM", "R") == "R",
                    "Expected inline Cartesian modal deck nodes.")
            for line in rows:
                if line.startswith("**"):
                    continue
                node, x, y, z = cells(line)
                identifier = int(node)
                require(identifier > 0 and identifier not in nodes, f"Invalid or duplicate modal deck node {node}.")
                nodes[identifier] = tuple(map(number, (x, y, z)))
    require(nodes, "Missing modal deck nodes.")
    return nodes


def check_frd_geometry(deck, frd):
    """Bind the echoed CalculiX node IDs and coordinates to the actual modal deck."""
    expected = read_deck_nodes(deck)
    with frd.open("rb") as stream:
        for header in stream:
            if header.startswith(b"    2C"):
                break
        else:
            raise ValueError("Missing FRD geometry.")
        fields = header.split()
        require(len(fields) == 3 and int(fields[1]) == len(expected), "FRD geometry node count differs from the deck.")
        encoding = int(fields[2])
        if encoding == 1:
            rows, labels = frd_vectors(line.decode("ascii") for line in stream)
            require(not labels, "Unexpected components in the ASCII FRD geometry block.")
            check_coordinates(rows, expected)
        else:
            require(encoding in (2, 3), f"Unsupported modal FRD geometry format {encoding}.")
            real = np.dtype("<f4" if encoding == 2 else "<f8")
            layout = np.dtype([("id", "<i4"), ("xyz", real, (3,))])
            block_size = layout.itemsize * len(expected)
            payload = stream.read(block_size)
            require(len(payload) == block_size, "Truncated binary FRD geometry.")
            rows = np.frombuffer(payload, dtype=layout)
            ids = rows["id"].tolist()
            require(set(ids) == expected.keys(), "FRD geometry node IDs differ from the deck.")
            points = np.asarray([expected[node] for node in ids], dtype=real)
            matches = (np.isfinite(rows["xyz"]) &
                       np.isclose(rows["xyz"], points, atol=0, rtol=8*np.finfo(real).eps)).all(axis=1)
            mismatched = np.flatnonzero(~matches)
            if len(mismatched):
                raise ValueError(f"FRD coordinates differ from the deck for node {ids[mismatched[0]]}.")
    return {"nodes": len(expected), "frd_coordinate_format": encoding}


def read_ascii_frd_fields(path, widths):
    """Yield (mode or None, field, values) with each requested field's component count."""
    mode = None
    with path.open(encoding="ascii", errors="replace") as stream:
        for line in stream:
            if line.startswith("    1PMODE"):
                mode = int(line.split()[-1])
            elif line.startswith("  100CL") and "MODAL" not in line:
                mode = None
            elif line.startswith(" -4"):
                _, name, count, *_ = line.split()
                if name not in widths:
                    continue
                width = widths[name]
                require(int(count) in (width, width+1), f"Unexpected FRD component count for {name}.")
                rows, labels = frd_vectors(stream, width)
                require(len(labels) in (0, width) or len(labels) == width+1 and labels[-1] == "ALL",
                        f"Unexpected FRD component labels for {name}.")
                yield mode, name, {node: [number(value) for value in row] for node, row in rows.items()}


def read_binary_displacements(path, node_ids, modes):
    """Decode CalculiX's displacement-only, type 2 binary FRD on a little-endian host."""
    payload = path.read_bytes()
    layout = np.dtype([("id", "<i4"), ("displacement", "<f4", (3,))])
    nodes = set(node_ids)
    require(nodes and modes, "Binary FRD requires the transferred node IDs and a solver spectrum.")
    block_size = layout.itemsize * len(nodes)
    by_mode = {}
    cursor = 0
    for mode in modes:
        number = mode["mode"]
        start = payload.find(b"\n  100CL", cursor)
        require(start >= 0, f"Missing binary FRD header for mode {number}.")
        end = payload.find(b"\n", start + 1)
        header = payload[start + 1:end].split() if end >= 0 else []
        require(len(header) == 7 and header[0] == b"100CL" and header[-1] == b"2" and
                header[-2] == f"{number}MODAL".encode("ascii") and int(header[3]) == len(nodes),
                f"Binary FRD mode identity, encoding or node count differs for mode {number}.")
        frequency = float(header[2])
        require(math.isfinite(frequency), f"Non-finite binary FRD frequency for mode {number}.")
        if mode["eigenvalue_rad2_s2"] > 0:
            require(math.isclose(frequency, mode["hz"], rel_tol=2e-5, abs_tol=2e-5),
                    f"Binary FRD frequency differs from the listing for mode {number}.")
        cursor = end + 1
        require(payload.startswith(b" -4  DISP ", cursor), "Expected binary FRD displacement data.")
        cursor = payload.index(b"\n", cursor) + 1
        for component in (b"D1", b"D2", b"D3", b"ALL"):
            end = payload.index(b"\n", cursor)
            require(payload[cursor:end].split()[:2] == [b"-5", component],
                    "Unexpected binary FRD displacement components.")
            cursor = end + 1
        require(cursor + block_size <= len(payload), f"Truncated binary FRD data for mode {number}.")
        rows = np.frombuffer(payload, dtype=layout, count=len(nodes), offset=cursor)
        cursor += block_size
        vectors = dict(zip(rows["id"].tolist(), rows["displacement"].tolist()))
        require(vectors.keys() == nodes and np.isfinite(rows["displacement"]).all(),
                f"Binary FRD nodal vectors differ from the transferred node set for mode {number}.")
        by_mode[number] = vectors
    require(payload[cursor:].strip() == b"9999", "Expected the binary FRD end marker after the listed modes.")
    return by_mode


def solve(run, output, config, ccx):
    path=export_deck(run,output,config)
    env=os.environ|{"OMP_NUM_THREADS":"2"}
    process=subprocess.run([str(ccx),"-i",path.stem],cwd=output,capture_output=True,env=env,timeout=400,check=False)
    (output/"ccx.stdout").write_bytes(process.stdout)
    (output/"ccx.stderr").write_bytes(process.stderr)
    require(process.returncode==0 and b"*ERROR" not in process.stdout.upper(),"CalculiX did not solve the modal deck.")
    spectrum=parse_spectrum(output/"modal.dat")
    geometry=check_frd_geometry(path,output/"modal.frd")
    write(output/"spectrum.json",{"solver":str(ccx),"solver_sha256":digest(ccx),"modes":spectrum,"geometry_verification":geometry})
    print(json.dumps(spectrum))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("config",type=Path)
    parser.add_argument("ccx",type=Path)
    args=parser.parse_args()
    solve(args.native.resolve(),args.output.resolve(),read(args.config),args.ccx.resolve())
