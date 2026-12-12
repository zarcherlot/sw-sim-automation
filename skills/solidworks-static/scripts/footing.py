"""Small-strain associated Mohr-Coulomb strip and axisymmetric Tresca footing.

Piecewise constant stress, continuous P1 test displacements on crossed triangles,
one-point hoop strain. Discrete equilibrium capacity, not a certified bound.
Positive y points down. Stresses are tension-positive, in kPa. Lengths in m.
"""
import numpy as np
from scipy import sparse as sp


def _mesh(a,n,extent):
    # Resolve the footprint edge from both sides, keeping the domain fixed.
    interior = np.linspace(0,1,n+1)
    exterior = np.linspace(0,1,int(np.ceil(n*np.log(extent)))+1)
    tail = a*np.expm1(np.log(extent)*exterior**1.5)
    x = np.r_[a*(1-(1-interior[:-1])**1.5), a+tail]
    y = np.r_[a*interior[:-1]**1.5, a+a*np.expm1(np.log(extent)*exterior)]
    corners = np.stack(np.meshgrid(x,y),axis=-1).reshape(-1,2)
    idx = np.arange(len(corners)).reshape(len(y),len(x))[:-1,:-1].ravel()
    quad = idx[:,None] + [0,1,len(x)+1,len(x)]
    nodes = np.vstack((corners,corners[quad].mean(axis=1)))
    center = len(corners)+np.arange(len(quad))
    tri = np.concatenate([np.column_stack((quad[:,i],quad[:,(i+1)%4],center)) for i in range(4)])
    return nodes,tri


def footing(width,cohesion,phi_deg,gamma,rough,circular,n,extent,*,history=None):
    """history = (E, nu, K0, strictly increasing displacements). None requests discrete limit analysis."""
    import clarabel as cl
    from path_evidence import field_digest
    if not (type(n)==int and n>=2 and type(rough)==type(circular)==bool and width>0 and
            0<=phi_deg<90 and gamma>=0 and cohesion>=0 and max(gamma,cohesion)>0 and extent>=4 and
            np.isfinite([width,cohesion,phi_deg,gamma,extent]).all() and (not circular or phi_deg==0)):
        raise ValueError("Unsupported geometry or strength model")
    a = width/2
    nodes,tri = _mesh(a,n,extent)
    x,y = nodes.T
    xc,yc = nodes[tri].mean(axis=1).T
    length = len(tri)
    dim = 4 if circular else 3
    count = dim*length
    dx,dy = nodes[tri].transpose(2,0,1)
    twice = (dx[:,1]-dx[:,0])*(dy[:,2]-dy[:,0])-(dy[:,1]-dy[:,0])*(dx[:,2]-dx[:,0])
    vol = .5*twice*(2*np.pi*xc if circular else 1)
    gx = (dy[:,[1,2,0]]-dy[:,[2,0,1]])/twice[:,None]
    gy = (dx[:,[2,0,1]]-dx[:,[1,2,0]])/twice[:,None]
    # sigma_rr=p+q, sigma_yy=p-q, tau=s, hoop=h
    B = np.zeros((length,3,2,dim))
    B[:,:,0,0],B[:,:,0,1],B[:,:,0,2] = gx,gx,gy
    B[:,:,1,0],B[:,:,1,1],B[:,:,1,2] = gy,-gy,gx
    if circular:
        B[:,:,0,3] = 1/(3*xc[:,None])
    i,j = np.broadcast_arrays((2*tri[:,:,None,None]+np.arange(2)[None,None,:,None]),
                              np.arange(count).reshape(length,1,1,dim))
    G = sp.coo_matrix(((B*vol[:,None,None,None]).ravel(),(i.ravel(),j.ravel())),
                      shape=(2*len(nodes),count)).tocsr()
    # Project only the mean stress over each crossed macroelement. Constraining
    # all four independent volumetric modes locks an incompressible axisymmetric cell.
    if circular:
        cell = np.arange(length) % (length//4)
        S = sp.coo_matrix((np.ones(length),(np.arange(length),cell))).tocsr()
        J = S @ sp.diags(1/(S.T@vol)) @ S.T @ sp.diags(vol)
        hydro = np.outer([1.,0,0,1.],[2/3,0,0,1/3])
        G = (G + G @ sp.kron(J-sp.eye(length),hydro)).tocsr()
    body = np.zeros(2*len(nodes))
    np.add.at(body,2*tri.ravel()+1,np.repeat(gamma*vol/3,3))
    seat = np.flatnonzero((x<=a)&(y==0))
    rigid = (x==0)|(x==x.max())|(y==y.max())
    if rough:
        rigid[seat] = True
    free = np.r_[2*np.flatnonzero(~rigid),2*np.flatnonzero((y<y.max())&~((x<=a)&(y==0)))+1]
    loaded = 2*seat+1
    base = 2*np.flatnonzero(y==y.max())+1
    phi = np.deg2rad(phi_deg)
    cone = [[np.sin(phi),0,0],[0,-1,0],[0,0,-1]]
    bounds = [cohesion*np.cos(phi),0,0]
    if circular:
        cone = [r+[0] for r in cone]
        for sign in (-1,1):
            cone += [[sign,0,0,-sign],[0,-1,0,0],[0,0,-1,0]]
            bounds += [2*cohesion,0,0]
    A = sp.vstack((G[free],-G[loaded],sp.kron(sp.eye(length),np.array(cone))),format="csc")
    b = np.r_[body[free],-body[loaded],np.tile(bounds,length)]
    cones = [cl.ZeroConeT(len(free)),cl.NonnegativeConeT(len(loaded))]+[cl.SecondOrderConeT(3)]*(length*len(bounds)//3)
    settings = cl.DefaultSettings()
    settings.verbose = False
    settings.max_threads = 1
    settings.max_iter = 110
    settings.tol_gap_rel = settings.tol_feas = 1e-7
    objective = -np.asarray(G[loaded].sum(axis=0)).ravel()
    area = np.pi*a*a if circular else a
    P = sp.csc_matrix((count,count))
    state = np.zeros(count)
    increments = [1.]
    if history is not None:
        E,nu,k0,depths = history
        increments = np.diff(np.r_[0.,depths])
        if not (len(increments)>0 and np.isfinite([E,nu,k0,*increments]).all() and E>0
                and -1<nu<.5 and k0>=0 and np.all(increments>0)):
            raise ValueError("Invalid initial stress or displacement history")
        # Exact elastic complementary energy of plane strain or axisymmetric stress.
        C = np.diag([2*(1+nu)*(1-2*nu),2*(1+nu),2*(1+nu)])/E
        if circular:
            C = np.array([[2*(1-nu),0,0,-2*nu],[0,2*(1+nu),0,0],[0,0,2*(1+nu),0],[-2*nu,0,0,1]])/E
        P = sp.kron(sp.diags(vol),C,format="csc")
        state[0::dim] = -(1+k0)*gamma*yc/2
        state[1::dim] = (1-k0)*gamma*yc/2
        if circular:
            state[3::dim] = -k0*gamma*yc
        if np.any(np.abs(state[1::dim])+state[0::dim]*np.sin(phi)>cohesion*np.cos(phi)+1e-9):
            raise ValueError("Initial stress outside yield surface")
    initial = G@state-body
    if history is not None and np.max(abs(initial[free]))>1e-7*max(1,body.sum()):
        raise ValueError("Unbalanced gravity state")
    rows = []
    for step,inc in enumerate(increments):
        q = -(P@state)+inc*objective
        result = cl.DefaultSolver(sp.triu(P,format="csc"),q,A,b,cones,settings).solve()
        if str(result.status) not in ("Solved","AlmostSolved"):
            raise ValueError(f"Unaccepted step {step}: {result.status}")
        trial = np.array(result.x)
        residual = G@trial-body
        force = residual[loaded].sum()
        pressure = force/area
        error = abs(force+residual[base].sum()+body.sum())
        if not (np.isfinite(trial).all() and pressure>1e-7*max(cohesion,gamma*width)
                and max(error,np.max(abs(residual[free])))<max(force,1.)*1e-5):
            raise ValueError("Invalid pressure, action/reaction or equilibrium")
        pressure_state = trial[0::dim]
        deviator = np.hypot(trial[1::dim],trial[2::dim])
        excess = deviator + pressure_state*np.sin(phi) - cohesion*np.cos(phi)
        if circular:
            excess = np.maximum(excess,abs(pressure_state-trial[3::dim])+deviator-2*cohesion)
        yield_error = float(max(0.,excess.max()))
        if yield_error>1e-4*max(cohesion,pressure,1.):
            raise ValueError("Yield residual exceeds the acceptance limit")
        before = field_digest(dict(stress=state))
        state = trial
        rows.append(dict(prior_sha256=before,state_sha256=field_digest(dict(stress=state)),
                         max_yield_excess_kPa=yield_error,pressure_kPa=float(pressure),reaction_error=float(error),status=str(result.status),
                         max_free=float(max(abs(residual[free]))),depth_m=float(sum(increments[:step+1])) if history else None))
    return dict(triangles=length,seat_nodes=len(seat),history=rows,pressure_kPa=rows[-1]["pressure_kPa"])
