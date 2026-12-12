"""Prismatic and nonprismatic members. SI units unless a parameter says otherwise."""
import numpy as np
from scipy.linalg import eigh
from beam_buckling import axial_preload, bending_matrices, first_flexural_mode, CLAMPS, require


def positive_modes(k, g):
    """Two symmetric eigensolves for positive definite K and compressive G."""
    direct, modes = eigh(k,g)
    inverse = eigh(g,k,eigvals_only=True)[::-1]
    require(np.all(np.isfinite(direct)) and direct.min()>0 and np.min(inverse)>0,
            "Unstable stiffness or noncompressive loading")
    count = min(4,len(direct))
    require(np.allclose(direct[:count]*inverse[:count],1,atol=1e-6,rtol=0),
            "Disagreement in the lowest positive modes")
    q = modes[:,0]
    residual = np.linalg.norm(k@q-direct[0]*(g@q))/(np.linalg.norm(k@q)+direct[0]*np.linalg.norm(g@q))
    require(residual<1e-5, "Excessive first eigenmode residual")
    return dict(first=float(direct[0]),reciprocal_first=float(1/inverse[0]),
                residual=float(residual),modes=direct[:count].tolist())


def column(x, areas, inertias, young, compression, end):
    """Fixed base, aligned principal axes. No local, torsional or interactive modes."""
    h = np.diff(np.asarray(x,float))
    a = np.asarray(areas,float)
    I = np.asarray(inertias,float)
    require(h.ndim==1 and len(h)>=2 and h.shape==a.shape and I.shape==(len(a),2)
            and np.isfinite(np.r_[h,a,I.ravel(),young,compression]).all()
            and min(h.min(),a.min(),I.min(),young,compression)>0 and end in CLAMPS,
            "Invalid sections, traction or restraint")
    _,stress_resultant,receipt = axial_preload(h,young*a,-compression)
    axes = []
    for rigidity in (young*I).T:
        factor,_,mode,residual = first_flexural_mode(h,rigidity,stress_resultant,"fixed",end)
        k,g,_ = bending_matrices(h,rigidity,stress_resultant)
        free = np.delete(np.arange(len(k)),[0,1,*[len(k)-2+j for j in CLAMPS[end]]])
        data = positive_modes(k[np.ix_(free,free)],g[np.ix_(free,free)])
        require(abs(data["first"]/factor-1)<1e-6, "Energy and eigenvalue mismatch")
        axes.append(dict(data,element_energy_factor=factor,inverse_residual=residual,
                         shape=(mode[:,0]/max(abs(mode[:,0]))).tolist()))
    return dict(factor=min(axis["first"] for axis in axes),axes=axes,preload=receipt)


def plate(length, width, thickness, young, nu, pressure, intervals):
    """Kirchhoff plate, x=0 clamped, other edges simply supported, uniform axial compression.

    Sine expansion across width. For each axial shape the energy quotient
    increases with transverse wave number, so the first wave gives the minimum.
    """
    require(np.isfinite([length,width,thickness,young,nu,pressure]).all() and
            min(length,width,thickness,young,pressure)>0 and -1<nu<.5 and type(intervals)==int
            and intervals>=3 and thickness<.1*min(length,width), "Unsupported thin plate")
    h = length/intervals
    curvature,slope,_ = bending_matrices(np.full(intervals,h),1.,-np.ones(intervals))
    mass = np.zeros_like(slope)
    for i in range(intervals):
        ix = slice(2*i,2*i+4)
        mass[ix,ix] += h/420*np.array([[156,22,54,-13],[22,4,13,-3],
                                       [54,13,156,-22],[-13,-3,-22,4]])
    rigidity = young*thickness**3/(12*(1-nu**2))
    wave = np.pi/width
    k = rigidity*(curvature+2*wave**2*slope+wave**4*mass)
    g = pressure*thickness*slope
    free = np.delete(np.arange(len(k)),[0,1,len(k)-2])
    result = positive_modes(k[np.ix_(free,free)],g[np.ix_(free,free)])
    return dict(factor=result["first"],transverse_waves=1,axes=[result],
                preload=dict(applied_axial_force_N=-pressure*width*thickness,
                             anchor_reaction_N=pressure*width*thickness))


def _box_stress(length, width, height, area, iy, iz, f, m, w):
    """Signed normal stress on the positive x face, tension positive.

    At distance s from the tip, sigma = N/A + My*z/Iy - Mz*y/Iz.
    The field is affine in y,z and quadratic in s at each outer corner.
    """
    root, span = [], []
    for y in (-width/2, width/2):
        for z in (-height/2, height/2):
            constant = f[0]/area + m[1]*z/iy - m[2]*y/iz
            linear = w[0]/area - f[2]*z/iy - f[1]*y/iz
            curvature = -w[2]*z/iy - w[1]*y/iz
            stations = [length, 0.]
            if curvature and abs(linear) < length*abs(curvature) and linear != 0:
                stationary = -linear/curvature
                if stationary > 0:
                    stations.append(stationary)
            for s in stations:
                stress = constant+s*(linear+.5*s*curvature)
                require(np.isfinite(stress), "Nonfinite axial stress")
                point = dict(stress_Pa=stress, x_m=length-s, y_m=y, z_m=z)
                span.append(point)
                if s == length:
                    root.append(point)

    def extremes(points):
        low = min(points, key=lambda p: p["stress_Pa"])
        high = max(points, key=lambda p: p["stress_Pa"])
        control = max((low, high), key=lambda p: abs(p["stress_Pa"]))
        return dict(minimum=low, maximum=high, controlling=control, absolute_Pa=abs(control["stress_Pa"]))

    return dict(root=extremes(root), full_length=extremes(span))


def box_cantilever(length, width, height, wall, young, nu, tip_force, tip_moment, gravity_per_length):
    """Uniform closed box. Euler-Bernoulli bending, Bredt torsion. Local x along the boom."""
    forces = np.asarray([tip_force,tip_moment,gravity_per_length],float)
    require(forces.shape==(3,3) and np.isfinite(forces).all() and
            np.isfinite([length,width,height,wall,young,nu]).all() and
            -1<nu<.5 and min(length,width,height,wall,young)>0 and 2*wall<min(width,height),
            "Invalid closed section or loading")
    f,m,w = forces
    e = np.array([1.,0.,0.])
    b,h = width-2*wall,height-2*wall
    area = width*height-b*h
    iy = (width*height**3-b*h**3)/12
    iz = (height*width**3-h*b**3)/12
    enclosed = (width-wall)*(height-wall)
    torsion = 4*enclosed**2*wall/(2*(width+height-2*wall))
    shear = young/(2*(1+nu))
    force = f+w*length
    moment = m+np.cross(e,length*f+.5*length**2*w)
    displacement = (length**3*f/3+length**4*w/8+length**2*np.cross(m,e)/2)/(young*np.array([1,iz,iy]))
    displacement[0] = (f[0]*length+.5*length**2*w[0])/(young*area)
    stress = _box_stress(length,width,height,area,iy,iz,f,m,w)
    return dict(support_force_N=-force,support_moment_Nm=-moment,tip_displacement_m=displacement,
                twist_rad=m[0]*length/(shear*torsion),torsional_shear_Pa=m[0]/(2*enclosed*wall),
                axial_stress=stress, root_extreme_axial_Pa=stress["root"]["absolute_Pa"],
                extreme_axial_Pa=stress["full_length"]["absolute_Pa"])
