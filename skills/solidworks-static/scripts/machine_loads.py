"""Rigid poses, cylinder forces, bore selection and load transfer. N, mm, MPa, kg, s."""
import numpy as np


def require(condition, message):
    if not condition:
        raise ValueError(message)


def vector(x):
    x = np.asarray(x, float)
    require(x.shape == (3,) and np.isfinite(x).all(), "Expected a finite 3-vector")
    return x


def unit(x):
    x = vector(x)
    require(np.linalg.norm(x) > 0, "Undefined axis")
    return x/np.linalg.norm(x)


def rotation(x):
    x = np.asarray(x, float)
    require(x.shape == (3,3) and np.allclose(x.T@x,np.eye(3),atol=1e-10,rtol=0)
            and np.linalg.det(x)>0, "Expected a proper rotation")
    return x


def pose_wrench(pose, forces, masses, gravity, origin):
    """Local attachment points and free moments, world-frame forces and gravity."""
    R = rotation(pose["rotation"])
    offset = vector(pose["translation_mm"])-vector(origin)
    force = np.zeros(3)
    moment = np.zeros(3)
    for item in forces:
        f = vector(item["force_N"])
        force += f
        moment += np.cross(R@vector(item["point_mm"])+offset, f) + R@vector(item["local_moment_Nmm"])
    for item in masses:
        require(np.isfinite(item["kg"]) and item["kg"] > 0, "Invalid mass")
        f = vector(gravity)*item["kg"]
        force += f
        moment += np.cross(R@vector(item["center_mm"])+offset,f)
    require(forces or masses, "No load")
    return force, moment


def cylinder(base, eye, bore, rod, cap_pressure, rod_pressure, unsupported_length, end_factor, young):
    """Differential thrust and Euler screening of the exposed, solid straight rod."""
    require(np.isfinite([bore,rod,cap_pressure,rod_pressure,unsupported_length,end_factor,young]).all()
            and bore > rod > 0 and min(cap_pressure,rod_pressure) >= 0
            and min(unsupported_length,end_factor,young)>0, "Invalid hydraulic or column input")
    axis = unit(vector(eye)-vector(base))
    thrust = np.pi/4*(cap_pressure*bore**2-rod_pressure*(bore**2-rod**2))
    euler = np.pi**2*young*(np.pi*rod**4/64)/(end_factor*unsupported_length)**2
    return dict(force_at_eye_N=axis*thrust, force_at_base_N=-axis*thrust, euler_N=euler,
                compression_to_euler=max(0.,thrust)/euler)


def _triangles(xyz, faces):
    p = np.asarray(xyz,float)
    faces = np.asarray(faces)
    require(p.ndim==2 and p.shape[1]==3 and np.isfinite(p).all() and faces.ndim==2 and faces.shape[1]==3
            and np.issubdtype(faces.dtype,np.integer) and faces.size and faces.min()>=0 and faces.max()<len(p)
            and len(np.unique(np.sort(faces,axis=1),axis=0))==len(faces), "Invalid or duplicated facets")
    return p, faces


def orient_exterior_patch(xyz, faces, outward_normals):
    """Import a single consistently wound CAD patch using independently oriented solid normals.

    The normals must come from the owning solid, never from the intended radial direction.
    A patch whose mesh convention opposes the solid is reversed as a unit.
    """
    p, faces = _triangles(xyz, faces)
    normals = np.asarray(outward_normals, float)
    require(normals.shape == (len(faces), 3) and np.isfinite(normals).all() and
            np.allclose(np.linalg.norm(normals, axis=1), 1., rtol=0, atol=1e-8),
            "Expected one outward solid unit normal per facet")
    a, b, c = p[faces].transpose(1, 0, 2)
    cross = np.cross(b-a, c-a)
    length = np.linalg.norm(cross, axis=1)
    require(np.all(length > 0), "Degenerate exterior facet")
    alignment = np.sum(cross*normals, axis=1)/length
    require(np.all(alignment > .9) or np.all(alignment < -.9),
            "Mixed winding or inconsistent solid normals in CAD patch")
    return faces if alignment[0] > 0 else faces[:, ::-1]


def bore_facets(xyz, faces, axis_point, axis, radius, spans, tolerance, area_tolerance,
                *, facet_owners=None, owner=None):
    """Select a complete bore on a material-outward exterior mesh.

    Untagged input is a single pre-isolated oriented body. For assemblies pass a body/instance
    ID for every triangle and the approved owner. Never orient a candidate to fit a bore.
    """
    p, faces = _triangles(xyz, faces)
    require((facet_owners is None) == (owner is None), "Supply both facet owners and the approved owner")
    if owner is not None:
        owners = np.asarray(facet_owners, dtype=object)
        def valid_id(value):
            return (isinstance(value, str) and value.strip() or
                    isinstance(value, (int, np.integer)) and not isinstance(value, bool))
        require(owners.shape == (len(faces),) and valid_id(owner) and all(map(valid_id, owners)),
                "Invalid exterior facet ownership")
    require(len(spans) and 0 < tolerance < radius and np.isfinite(radius)
            and 0 <= area_tolerance < 1, "Invalid bore geometry or tolerance")
    r = p-vector(axis_point)
    axis = unit(axis)
    z = r@axis
    offsets = r-z[:,None]*axis
    radial = np.linalg.norm(offsets,axis=1)
    wall = np.abs(radial-radius) <= tolerance
    groups = []
    previous = -np.inf
    for lo,hi in sorted(spans):
        require(np.isfinite([lo,hi]).all() and lo > previous + tolerance and hi-lo>2*tolerance,
                "Invalid or overlapping bore intervals")
        previous = hi
        mask = wall & (z>=lo-tolerance) & (z<=hi+tolerance)
        selected = mask[faces].all(axis=1)
        if owner is not None:
            require(np.all(owners[selected] == owner), "Ambiguous bore or wrong solid/instance owner")
        tri = faces[selected]
        require(len(tri) and abs(z[tri].min()-lo)<=tolerance and abs(z[tri].max()-hi)<=tolerance,
                "Empty or incomplete bearing surface")
        a,b,c = p[tri].transpose(1,0,2)
        cross = np.cross(b-a,c-a)
        area = .5*np.linalg.norm(cross,axis=1)
        require(area.min()>0 and abs(area.sum()/(2*np.pi*radius*(hi-lo))-1)<=area_tolerance,
                "Bearing area differs from the full approved wall")
        # On an inner wall material lies away from the axis. The oriented triangle normal
        # must point into the cavity at every centroid, independent of the axis sign.
        direction = offsets[tri].mean(axis=1)
        require(np.all(np.sum(cross*direction,axis=1) < -.9*2*area*np.linalg.norm(direction,axis=1)),
                "Expected inward radial normals on the bore, found an outer shaft or inconsistent winding")
        # Topological edge incidence catches internal holes and disconnected sectors.
        directed = np.concatenate([tri[:,[0,1]],tri[:,[1,2]],tri[:,[2,0]]])
        edges,counts = np.unique(np.sort(directed,axis=1),axis=0,return_counts=True)
        rim = edges[counts==1]
        require(len(np.unique(directed,axis=0))==len(directed) and counts.max()<=2 and len(rim)>0 and
                np.all((np.abs(z[rim]-lo)<=tolerance).all(axis=1) | (np.abs(z[rim]-hi)<=tolerance).all(axis=1)),
                "Open sector or nonmanifold wall")
        for end in (lo,hi):
            ring = rim[(np.abs(z[rim]-end)<=tolerance).all(axis=1)]
            require(len(ring)>=3 and np.all(np.unique(ring,return_counts=True)[1]==2),
                    "Invalid bore rim connectivity")
            lengths = np.linalg.norm(p[ring[:,0]]-p[ring[:,1]],axis=1)
            u,v = offsets[ring].transpose(1,0,2)
            angles = np.arctan2(abs(np.cross(u,v)@axis), np.sum(u*v, axis=1))
            require(abs(lengths.sum()/(2*np.pi*radius)-1)<=area_tolerance and
                    abs(angles.sum()-2*np.pi)<1e-7, "Missing circumferential coverage")
        groups.append(tri)
    return np.concatenate(groups)


def distribute(xyz, weights, reference, force, moment):
    """Weighted minimum-norm nodal forces satisfying the six rigid-body equations."""
    points = np.asarray(xyz,float)
    r = points-vector(reference)
    w = np.asarray(weights,float)
    f,m = vector(force),vector(moment)
    require(w.shape==(len(r),) and len(w)>=3 and np.isfinite(w).all() and min(w)>0 and
            np.isfinite(r).all() and (np.any(f) or np.any(m)), "Invalid remote load or weights")
    w = w/w.sum()
    center = w@r
    d = r-center
    inertia = np.eye(3)*(w@np.sum(d*d,axis=1)) - d.T@(d*w[:,None])
    require(np.linalg.cond(inertia)<1e10, "Remote coupling cannot transmit all moments")
    spin = np.linalg.solve(inertia,m-np.cross(center,f))
    nodal = w[:,None]*(f + np.cross(spin,d))
    scale = np.sum(np.linalg.norm(nodal,axis=1))
    require(np.linalg.norm(nodal.sum(axis=0)-f)<=1e-9*scale and
            np.linalg.norm(np.cross(r,nodal).sum(axis=0)-m)<=1e-9*scale*np.max(np.linalg.norm(r,axis=1)),
            "Remote wrench fails force or moment equilibrium")
    return nodal


def bearing_springs(angles, radius, width, gap, stiffness, normal_force):
    """Frictionless radial Winkler lining under a prescribed transverse force in the 0 direction."""
    theta = np.asarray(angles,float)
    require(theta.ndim==1 and len(theta)>=8 and np.isfinite(theta).all() and
            np.allclose(np.diff(np.r_[theta,theta[0]+2*np.pi]),2*np.pi/len(theta)) and
            np.isfinite([radius,width,gap,stiffness,normal_force]).all() and gap>=0
            and min(radius,width,stiffness,normal_force)>0, "Invalid periodic contact model")
    cosine = np.cos(theta)
    area = 2*np.pi*radius*width/len(theta)
    def pressure(x):
        return stiffness*np.maximum(x*cosine-gap,0)
    lo,hi = 0.,(gap+normal_force/(stiffness*area*cosine.max()))/cosine.max()
    for _ in range(70):
        u = (lo+hi)/2
        if area*pressure(u)@cosine < normal_force:
            lo = u
        else:
            hi = u
    p = pressure(u)
    resultant = area*np.array([p@cosine,p@np.sin(theta)])
    require(np.linalg.norm(resultant-[normal_force,0])<1e-8*normal_force, "Unbalanced bearing forces")
    return dict(translation_mm=u, pressure_MPa=p, active=p>0, reaction_N=resultant)


def cylindrical_faces(surfaces, point, axis, radius, length, tolerance, *, solid_count):
    """Select a complete inward cylindrical wall split into rectangular UV patches.

    The adapter supplies centre-parameter points and outward normals from the
    oriented B-rep. Axial UV distance is in mm and angle in radians. Irregular
    trims must use the independently checked exterior mesh route.
    """
    point,axis = vector(point),unit(axis)
    require(type(solid_count)==int and solid_count==1, "Expected one closed solid")
    require(np.isfinite([radius,length,tolerance]).all() and 0<tolerance<min(radius,length)/4,
            "Invalid bore dimensions")
    basis = unit(np.cross(axis,np.eye(3)[np.argmin(abs(axis))]))
    tangent = np.cross(axis,basis)
    chosen = []
    for face in surfaces:
        if face["type"]!="Cylinder" or abs(face["radius"]-radius)>tolerance:
            continue
        uv = np.asarray(face["bounds"],float)
        require(uv.shape==(2,2) and np.isfinite(uv).all(), "Invalid trim domain")
        arc,span = uv[1]-uv[0]
        normal = unit(face["normal"])
        if (np.linalg.norm(np.cross(unit(face["axis"]),axis))*length>tolerance
                or abs(span-length)>tolerance or abs(normal@axis)*radius>tolerance
                or np.linalg.norm(vector(face["point"])+normal*radius-point)>tolerance):
            continue
        require(0<arc<=2*np.pi+1e-9 and
                abs(face["area"]/(arc*face["radius"]*span)-1)<1e-6, "Irregularly trimmed cylinder")
        mid = np.arctan2(normal@tangent,normal@basis)
        chosen.append(((mid-arc/2)%(2*np.pi),arc,face["id"]))
    chosen.sort()
    ids = [c[2] for c in chosen]
    require(len(ids)>0 and len(ids)==len(set(ids)), "Empty or duplicate cylindrical selection")
    for i,(start,arc,_) in enumerate(chosen):
        end = chosen[(i+1)%len(ids)][0]+(2*np.pi if i+1==len(ids) else 0)
        require(abs(end-start-arc)*radius<=tolerance, "Incomplete or overlapping angular coverage")
    return ids
