"""Off-source Green function for a planar rectangle with insulated sides/floor and a uniform top film."""
import math

import numpy as np


def green_temperature(xy, width, height, source_xy, kx, ky, thickness, power, film, ambient, terms):
    """Evaluate at off-source points in rectangle coordinates measured from its lower-left corner."""
    x, y = xy.T
    xs, ys = source_xy
    low, high = np.minimum(y, ys), np.maximum(y, ys)
    mean = ambient + power / (width*thickness) * (1/film + (height-high)/ky)
    w = np.pi/width
    alpha1 = w*np.sqrt(kx/ky)
    distance = abs(y-ys)
    r = np.exp(-alpha1*distance)
    one_minus_r = -np.expm1(-alpha1*distance)
    # Sum the 1/n kernel exactly; this also works on the source horizontal away from the vertex.
    minus = one_minus_r**2 + 4*r*np.sin(w*(x-xs)/2)**2
    plus = one_minus_r**2 + 4*r*np.sin(w*(x+xs)/2)**2
    c = power / (np.pi*thickness*np.sqrt(kx*ky))
    temperature = mean - c/4*(np.log(minus)+np.log(plus))
    for n in range(1, terms+1):
        alpha = n*alpha1
        reflection = (alpha-film/ky)/(alpha+film/ky)
        ratio = ((1+np.exp(-2*alpha*low))*(1+reflection*np.exp(-2*alpha*(height-high)))
                 / (1-reflection*np.exp(-2*alpha*height)))
        temperature += c/n*np.exp(-alpha*distance)*np.cos(n*w*x)*np.cos(n*w*xs)*(ratio-1)
    return temperature


def check_rectangular_field(mesh, kt, thickness, groups, convection, source, temperature, unit, options, tolerance):
    """Pair only the verified top-film rectangle with its continuum solution at finite distances."""
    if not isinstance(options, dict) or "exclude_radius_m" not in options or options.keys()-{"exclude_radius_m","series_terms"}:
        raise ValueError("Rectangle reference needs exclude_radius_m and optionally series_terms.")
    radius, terms = options["exclude_radius_m"], options.get("series_terms", 80)
    if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0 or type(terms) is not int or terms < 1:
        raise ValueError("Use a positive comparison radius and a positive integer series length.")
    if not convection or len(set(convection.values())) != 1 or source["power_W"] == 0:
        raise ValueError("Rectangle reference needs one nonzero power and a uniform top film and ambient temperature.")
    film, ambient = next(iter(convection.values()))
    origin = mesh.xyz[:, :2].min(axis=0)
    xy = mesh.xyz[:, :2]-origin
    width, height = xy.max(axis=0)
    src = np.asarray(source["xyz_m"][:2])-origin
    if np.ptp(mesh.xyz[:, 2]) > tolerance or np.min([*src, width-src[0], height-src[1]]) <= tolerance:
        raise ValueError("Rectangle reference requires a global XY rectangle with an interior source.")
    # Confirm that the complete outer boundary realizes the assumed four conditions, including split CAD edges.
    lengths = np.zeros(4)
    for name, edges in groups.items():
        endpoints = xy[np.array([edge.ends(mesh) for edge in edges])]
        on_side = np.column_stack([np.all(abs(endpoints[:, :, axis]-value) <= tolerance, axis=1)
                                   for axis, value in [(0,0), (0,width), (1,0), (1,height)]])
        if np.any(on_side.sum(axis=1) != 1) or np.any(on_side[:,3] != (name in convection)):
            raise ValueError("Rectangle reference requires the entire top to convect and the other sides to be insulated.")
        lengths += on_side.T @ np.linalg.norm(endpoints[:,1]-endpoints[:,0], axis=1)
    if (not np.allclose(lengths, [height,height,width,width], rtol=0, atol=4*tolerance)
            or abs(abs(mesh.det).sum()/2-width*height) > 2*(width+height)*tolerance):
        raise ValueError("Mesh area and exterior edges do not cover the reference rectangle.")
    if np.isscalar(kt):
        kx = ky = kt/thickness
    else:
        tensor = mesh.basis_global @ kt @ mesh.basis_global.T / thickness
        kx, ky = tensor[0,0], tensor[1,1]
        if abs(tensor[0,1]) > 1e-10*np.sqrt(kx*ky):
            raise ValueError("Rectangle reference requires material principal directions along its sides.")
    distance = np.linalg.norm(xy-src, axis=1)
    rows = np.flatnonzero(distance >= radius)
    if not len(rows):
        raise ValueError("No mesh nodes at or beyond the requested comparison radius.")
    power = source["power_W"]
    args = (xy[rows],width,height,src,kx,ky,thickness,power,film,ambient)
    base = green_temperature(*args,terms)
    reference = green_temperature(*args,2*terms)
    errors = temperature[rows]-reference
    worst = int(np.argmax(abs(errors)))
    return {"exclude_radius_m": radius, "compared_nodes": len(rows), "series_terms": 2*terms,
            "max_series_doubling_change_K": float(np.max(abs(reference-base))),
            "max_abs_nodal_difference_K": float(abs(errors[worst])), "rms_nodal_difference_K": float(np.sqrt(np.mean(errors**2))),
            "worst_node_id": int(mesh.ids[rows[worst]]), "worst_xyz_m": mesh.xyz[rows[worst]].tolist(),
            f"worst_reference_temperature_{unit}": float(reference[worst]),
            f"mean_top_temperature_{unit}": ambient + power/(film*thickness*width),
            "top_heat_loss_W": power, "continuum_source_temperature": None,
            "logarithmic_coefficient_K": power/(2*np.pi*thickness*np.sqrt(kx*ky))}
