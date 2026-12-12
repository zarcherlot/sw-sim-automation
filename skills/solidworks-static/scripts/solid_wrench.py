"""Independent small-strain homogeneous solid. Straight-sided tetrahedra, N and mm."""
import numpy as np
from scipy.sparse.linalg import splu
from skfem import MeshTet, Basis, ElementVector, ElementTetP1, ElementTetP2, asm
from skfem.models.elasticity import linear_elasticity, lame_parameters
from machine_loads import distribute, vector, require


def solve(points, cells, fixed, loaded, cases, young, nu, density_kg_mm3, order, solver=None):
    """Solve independent right-hand sides. Area and uniform node weights are distinct coupling hypotheses."""
    require(order in (1,2) and np.isfinite([young,nu,density_kg_mm3]).all()
            and young>0 and -1<nu<.5 and density_kg_mm3>0 and cases, "Invalid elastic model")
    mesh = MeshTet(points.T.copy(), cells.T.copy(), sort_t=False)
    boundary = {tuple(sorted(mesh.facets[:,i])):i for i in mesh.boundary_facets()}
    def select(facets):
        keys = [tuple(sorted(row)) for row in facets]
        require(keys and len(set(keys))==len(keys) and all(k in boundary for k in keys), "Invalid exterior patch")
        return np.array([boundary[k] for k in keys])
    support,seat = select(fixed),select(loaded)
    require(not np.intersect1d(fixed,loaded).size, "Support overlaps loaded patch")
    scalar = ElementTetP1() if order==1 else ElementTetP2()
    basis = Basis(mesh,ElementVector(scalar),intorder=2)
    coords = basis.doflocs[:,::3].T
    fixed_ids = basis.get_dofs(facets=support).all()
    free = np.setdiff1d(np.arange(basis.N),fixed_ids)
    ids = basis.get_dofs(facets=seat).all()[::3]//3
    areas = np.zeros(len(coords))
    a,b,c = points[loaded].transpose(1,0,2)
    fa = np.linalg.norm(np.cross(b-a,c-a),axis=1)/2
    if order==1:
        load_nodes = loaded
    else:
        load_nodes = basis.edge_dofs[0,mesh.f2e[:,seat]].T//3
    np.add.at(areas,load_nodes.ravel(),np.repeat(fa/3,3))
    require(abs(areas.sum()-fa.sum())<=1e-10*fa.sum(),"Area transfer failed")
    matrix = asm(linear_elasticity(*lame_parameters(young,nu)),basis).tocsr()
    # The P2 consistent body load has negative corner coefficients.
    volume = basis.dx.sum(axis=1)
    nodal_mass = np.zeros(len(coords))
    weights = np.full(4,.25) if order==1 else np.r_[np.full(4,-.05),np.full(6,.2)]
    np.add.at(nodal_mass,basis.element_dofs[::3].T.ravel()//3,(volume[:,None]*weights).ravel())
    nodal_mass *= density_kg_mm3
    rhs = np.zeros((basis.N,len(cases)))
    for j,case in enumerate(cases):
        mode = case["coupling"]
        require(mode in ("uniform","area"), "Unsupported coupling")
        idx = ids if mode=="uniform" else np.flatnonzero(areas)
        w = np.ones(len(idx)) if mode=="uniform" else areas[idx]
        rhs[:,j].reshape(-1,3)[:] = nodal_mass[:,None]*vector(case["gravity_m_s2"])
        rhs[:,j].reshape(-1,3)[idx] += distribute(coords[idx],w,case["point_mm"],case["force_N"],case["moment_Nmm"])
    reduced = matrix[free][:,free]
    u = np.zeros_like(rhs)
    solve_many = solver or (lambda K,f: splu(K.tocsc()).solve(f))
    u[free,:] = np.asarray(solve_many(reduced,rhs[free,:])).reshape(len(free),-1)
    residual = matrix@u-rhs
    results = []
    for j,case in enumerate(cases):
        force = rhs[:,j].reshape(-1,3)
        reaction = np.zeros(basis.N)
        reaction[fixed_ids] = residual[fixed_ids,j]
        total = force+reaction.reshape(-1,3)
        disp = u[:,j].reshape(-1,3)
        norm = np.linalg.norm(disp,axis=1)
        i = np.argmax(norm)
        arm = coords-vector(case["point_mm"])
        error_f = np.linalg.norm(total.sum(axis=0))
        error_m = np.linalg.norm(np.cross(arm,total).sum(axis=0))
        scale = np.linalg.norm(force,axis=1).sum()
        relative = max(error_f/scale,error_m/(scale*np.linalg.norm(arm,axis=1).max()),
                       np.linalg.norm(residual[free,j])/np.linalg.norm(rhs[free,j]))
        energy = float(.5*u[:,j]@rhs[:,j])
        require(np.isfinite([energy,relative]).all() and energy>0 and relative<1e-6, "Equilibrium or work check failed")
        results.append(dict(case=case["name"],order=order,nodes=len(coords),elements=len(volume),
                            volume_mm3=float(volume.sum()),mass_kg=float(nodal_mass.sum()),support_dofs=len(fixed_ids),
                            load_nodes=len(ids),load_area_mm2=float(fa.sum()),energy_Nmm=energy,peak_mm=float(norm[i]),
                            peak_xyz_mm=coords[i].tolist(),peak_vector_mm=disp[i].tolist(),
                            support_force_N=reaction.reshape(-1,3).sum(axis=0).tolist(),
                            support_moment_Nmm=np.cross(arm,reaction.reshape(-1,3)).sum(axis=0).tolist(),
                            force_error_N=error_f,moment_error_Nmm=error_m,relative_residual=relative))
    return results
