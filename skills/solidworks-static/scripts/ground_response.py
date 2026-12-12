"""Two-dimensional groundwater flow and plane-strain infinite slope controls."""
import numpy as np
from scipy.sparse.linalg import spsolve
from skfem import MeshTri, Basis, ElementTriP2, asm
from skfem.models.poisson import laplace

def drainage(points,cells,center,radius,surface_point,surface_normal,k,drop):
    """Discharge per m length at a circular drain in a fixed-head domain."""
    normal = np.asarray(surface_normal,float)
    if (normal.shape!=(2,) or not np.isfinite([radius,k,drop,*normal]).all()
            or min(radius,k,drop,np.linalg.norm(normal))<=0):
        raise ValueError("Invalid hydraulic input")
    surface_normal = normal/np.linalg.norm(normal)
    m=MeshTri(points,cells)
    if not m.is_valid():
        raise ValueError("Invalid mesh")
    b=Basis(m,ElementTriP2(),intorder=4)
    exterior=m.boundary_facets()
    xy=m.p[:,m.facets[:,exterior]]  # coordinate x endpoint x facet
    dist=np.linalg.norm(xy-np.array(center)[:,None,None],axis=0)
    on_drain=np.all(np.isclose(dist,radius,atol=1e-7*radius,rtol=1e-8),axis=0)
    line=np.einsum('i,ijk->jk',surface_normal,xy-np.array(surface_point)[:,None,None])
    on_surface=np.all(np.abs(line)<1e-7*radius,axis=0)
    def select(mask):
        if not mask.any():raise ValueError('empty boundary')
        return b.get_dofs(facets=exterior[mask]).all()
    drain,top=select(on_drain),select(on_surface)
    perimeter=np.linalg.norm(xy[:,0,on_drain]-xy[:,1,on_drain],axis=0).sum()
    if np.intersect1d(drain,top).size or not .98 < perimeter/(2*np.pi*radius) < 1.02:
        raise ValueError('overlap or incomplete patch')
    ids,n = np.unique(m.facets[:,exterior[on_drain]],return_counts=True)
    if len(ids)<3 or not np.all(n==2):
        raise ValueError("Open drain perimeter")
    K=k*asm(laplace,b)
    free=np.setdiff1d(np.arange(b.N),np.union1d(drain,top))
    h=np.zeros(b.N)
    h[drain]=-drop
    h[free]=spsolve(K[free][:,free],-(K@h)[free])
    r=K@h
    q=-r[drain].sum()
    net=abs(r[top].sum()-q)
    if not(np.isfinite(h).all() and q>0 and net<1e-7*q and abs(r[free]).max()<1e-7*q):
        raise ValueError('invalid flux, field or residual')
    return dict(drain_dofs=len(drain),surface_dofs=len(top),perimeter_m=perimeter,
                inflow_m2_s=q,net_m2_s=net,free_max_m2_s=abs(r[free]).max())


def slope(depth, angle, gamma, water, cohesion, friction, young, nu, layers, step):
    """Periodic plane strain, gravity then zero-dilation strength reduction.

    Compressional stresses positive. The two tractions follow from the
    equilibrium of unit-area linear elements normal to the surface. Fixed
    longitudinal strain determines the remaining in-plane stress. Integrate
    the nonassociated plastic potential q (no volumetric plastic flow).
    This one-dimensional model excludes changes of geometry and end effects.
    """
    if not (np.isfinite([depth,angle,gamma,water,cohesion,friction,young,nu,step]).all()
            and gamma>water>=0 and 0<angle<90 and depth>0 and cohesion>=0 and 0<friction<90
            and young>0 and 0<nu<.5 and type(layers)==int and layers>=2 and .0001<=step<=.25):
        raise ValueError("Invalid slope or reduction input")
    a = np.deg2rad(angle)
    length = depth*np.cos(a)
    dz = length/layers
    z = np.linspace(0,length,layers+1)
    # Integrate the distributed gravity loads from the free surface to the bed.
    def traction(load):
        f = np.full(layers+1,load*dz)
        f[[0,-1]] *= .5
        return np.r_[0.,np.cumsum(f)[:-1]+.5*load*dz]
    shear = traction(gamma*np.sin(a))
    pore = traction(water*np.cos(a))
    normal = traction(gamma*np.cos(a))-pore
    x = nu/(1-nu)*normal
    tangent = np.tan(np.deg2rad(friction))
    compliance = (1-nu**2)/young
    slip = 2*(1+nu)*shear/young
    path = []

    def advance(factor):
        phi = np.arctan(tangent/factor)
        def yield_function(trial):
            return (np.hypot((trial-normal)/2,shear) - (trial+normal)*np.sin(phi)/2
                    - cohesion*np.cos(phi)/factor)
        # For sigma_x < sigma_normal the flow rule raises sigma_x toward
        # sigma_normal. At equality no more normal plastic strain is available.
        if np.any(yield_function(normal)>0):
            return None
        active = yield_function(x)>0
        lo,hi = x.copy(),normal.copy()
        for _ in range(48):
            mid = .5*(lo+hi)
            plastic = yield_function(mid)>0
            lo,hi = np.where(plastic,mid,lo),np.where(plastic,hi,mid)
        trial = np.where(active,hi,x)
        if np.any(active & (trial>=normal)):
            return None
        # Eliminate plastic multiplier from longitudinal strain compatibility.
        inc = np.zeros_like(x)
        inc[active] = (2*compliance*(trial-x)*shear)[active]/(normal-trial)[active]
        if not (np.isfinite(inc).all() and np.all(inc>=0) and yield_function(trial).max()<1e-7):
            raise ValueError("Inadmissible stress or slip increment")
        return trial,inc

    f = 1.
    while f<100.:
        state = advance(f)
        if state is None:
            break
        x,inc = state
        slip += inc
        path.append(dict(factor=float(f),surface_displacement_m=float(.5*dz*(slip[1:]+slip[:-1]).sum()),
                         basal_longitudinal_kPa=float(x[-1]),plastic_nodes=int(np.count_nonzero(inc))))
        f += step
    if not path or f>=100:
        raise ValueError("Invalid gravity state or no failure bracket")
    low,high = path[-1]["factor"],f
    for _ in range(32):
        trial = (low+high)/2
        if advance(trial) is None:
            high = trial
        else:
            low = trial
    return dict(depth_normal_m=z.tolist(),effective_normal_kPa=normal.tolist(),pore_kPa=pore.tolist(),
                shear_kPa=shear.tolist(),history=path,stable=low,unstable=high)
