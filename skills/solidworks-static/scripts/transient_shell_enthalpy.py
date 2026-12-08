"""Consistent apparent-heat-capacity storage on straight-sided Tri6 shells."""
import numpy as np
from scipy.sparse.linalg import spsolve

from steady_solid_thermal import local_matrix
from thermal_conductivity import IntegratedThermalProperty, element_potential_range
from triangle_shape import shape


def storage_quadrature(depth):
    """Positive degree-five rule on each subtriangle, normalized to unit total weight."""
    if type(depth) is not int or not 0 <= depth <= 3:
        raise ValueError("enthalpy_quadrature_refinement must be an integer from 0 through 3.")
    bary = [[1/3, 1/3, 1/3]]
    weights = [.225]
    for a,b,w in ((.0597158717897698,.4701420641051151,.1323941527885062),
                  (.7974269853530872,.1012865073234564,.1259391805448272)):
        for rotation in range(3):
            bary.append(np.roll([a,b,b], rotation))
            weights.append(w)
    tiles = [np.eye(3)]
    for _ in range(depth):
        children = []
        for a,b,c in tiles:
            ab,bc,ca = (a+b)/2, (b+c)/2, (c+a)/2
            children.extend(([a,ab,ca], [ab,b,bc], [ca,bc,c], [ab,bc,ca]))
        tiles = children
    points = np.vstack([bary @ np.asarray(tile) for tile in tiles])
    return np.array([shape(p,6)[0] for p in points]), np.tile(weights,len(tiles))/len(tiles)


class EnthalpyStorage:
    def __init__(self, mesh, heat, density, thickness, initial, definition, depth):
        self.law = IntegratedThermalProperty(definition, "C", "specific heat [J/(kg K)]", allow_fahrenheit=True)
        self.mass = abs(mesh.det)*(.5*thickness*density)
        self.heat = heat.tocsr()
        self.conn = mesh.nodes
        self.initial = initial
        self.h0 = float(self.law.integral(initial))
        self.basis,self.weights = storage_quadrature(depth)
        self.outer = np.einsum("qi,qj->qij",self.basis,self.basis).reshape(len(self.weights),36)
        node_mass = np.bincount(self.conn.ravel(),weights=np.repeat(self.mass,6))
        self.roundoff_J = 128*np.finfo(float).eps*node_mass.max()*(
            self.law.integrals[-1] + self.law.values.max()*max(abs(self.law.t[0]),abs(self.law.t[-1])))

    def residual(self, rise, previous_h, width, carried_heat):
        temperature = self.initial + rise[self.conn] @ self.basis.T
        # Constant endpoint continuation permits Newton trial steps. The complete accepted
        # polynomial, including off-node extrema, must remain inside the verified table.
        limited = np.clip(temperature,self.law.t[0],self.law.t[-1])
        cp = np.interp(limited,self.law.t,self.law.values)
        enthalpy = self.law.integral(limited) + (temperature-limited)*cp
        block = (((enthalpy-previous_h)*self.weights) @ self.basis)*self.mass[:,None]
        storage = np.bincount(self.conn.ravel(),weights=block.ravel(),minlength=len(rise))
        return storage + width*(self.heat @ rise) + carried_heat, enthalpy, cp, temperature

    def stage(self, guess, previous_h, width, fixed, prescribed, free, carried_heat=0.):
        field = guess.copy()
        field[fixed] = prescribed
        for iteration in range(65):
            residual,h,cp,T = self.residual(field,previous_h,width,carried_heat)
            free_residual = residual[free]
            norm = np.linalg.norm(free_residual)
            peak = float(np.max(abs(free_residual),initial=0.))
            if iteration == 0:
                tolerance = self.roundoff_J + 1.e-11*peak
            if peak <= tolerance:
                polynomial = element_potential_range(field,self.conn) + self.initial
                self.law.integral(polynomial)
                return field,h,T,residual,iteration,polynomial

            tangent = ((cp*self.weights) @ self.outer)*self.mass[:,None]
            jac = local_matrix(self.conn,tangent,len(field)) + width*self.heat
            delta = spsolve(jac[free][:,free],-free_residual)
            for reduction in range(20):
                fraction = .5**reduction
                trial = field.copy()
                trial[free] += fraction*delta
                trial_r = self.residual(trial,previous_h,width,carried_heat)[0]
                if np.linalg.norm(trial_r[free]) < (1.-1.e-4*fraction)*norm:
                    field = trial
                    break
            else:
                raise ValueError("The enthalpy Newton line search did not reduce the free residual.")
        raise ValueError("The implicit enthalpy step did not converge.")


def enthalpy_response(mesh, heat, req, fixed, prescribed, probes, weighted, read_flux, intervals,
                      *, supply=None, prescribed_at=None):
    initial,dt = req["initial_C"], req["step_s"]
    store = EnthalpyStorage(mesh,heat,req["density_kg_m3"],req["thickness_m"],initial,
                            req["specific_heat_table_J_kgK"],req.get("enthalpy_quadrature_refinement",1))
    store.law.integral(initial+prescribed)
    field = np.zeros(len(mesh.ids))
    old_h = store.h0
    free = np.setdiff1d(np.arange(len(field)),fixed)
    history = [{"time_s":0., "state":"uniform_before_step", "storage_change_J":0., "prescribed_out_J":0.,
                "volume_mean_C":initial, "probe_temperatures_C":{key:initial for key in probes}}]
    if weighted is not None:
        history[0]["probe_C"] = initial
    gamma = 1.-1./np.sqrt(2.)
    outlet = gradient_out = prior_storage = generated = 0.
    zero = np.zeros(len(field))
    if supply is None:
        supply = lambda time: zero
    if prescribed_at is not None:
        values = prescribed_at(0)
        if np.any(values):
            field,old_h,_,impulse,_,_ = store.stage(field,old_h,0.,fixed,values,free)
            prior_storage = float(store.mass @ ((old_h-store.h0) @ store.weights))
            outlet = -float(impulse[fixed].sum())
            history[0]["initial_boundary_impulse_into_J"] = -outlet
    max_free = max_rate_balance = max_energy = 0.
    accepted = 0
    for start,stop,committed in intervals:
        width = float(stop-start)
        end_load = supply(stop)
        end_values = prescribed if prescribed_at is None else prescribed_at(stop)
        stage_ranges = None
        if req["scheme"]=="sdirk2" and accepted>0:
            stage_time=float(start)+gamma*width
            stage_load=supply(stage_time)
            stage_values=prescribed if prescribed_at is None else prescribed_at(stage_time)
            stage,_,stage_T,_,n1,p1 = store.stage(field,old_h,gamma*width,fixed,stage_values,free,-gamma*width*stage_load)
            carried_heat = (1.-gamma)*width*(heat@stage-stage_load)-gamma*width*end_load
            new,new_h,T,residual,n2,polynomial = store.stage(stage,old_h,gamma*width,fixed,end_values,free,carried_heat)
            stage_ranges = {"nodal_C":[initial+stage.min(),initial+stage.max()],
                            "quadrature_C":[stage_T.min(),stage_T.max()],"polynomial_C":p1.tolist()}
            gradient_field = (1.-gamma)*stage+gamma*new
            input_power = float((1.-gamma)*stage_load.sum()+gamma*end_load.sum())
            updates = [n1,n2]
        else:
            new,new_h,T,residual,n,polynomial = store.stage(field,old_h,width,fixed,end_values,free,-width*end_load)
            gradient_field = new
            input_power = float(end_load.sum())
            updates = [n]
        edge_flux = read_flux(new)
        gradient = sum(v["outward_power_W"] for v in edge_flux.values())
        quadrature_flux = edge_flux if gradient_field is new else read_flux(gradient_field)
        flux_energy = gradient_out + width*sum(v["outward_power_W"] for v in quadrature_flux.values())
        reaction = float(residual[fixed].sum())/width
        energy_out = outlet-width*reaction
        energy_in = generated+width*input_power
        storage = float(store.mass @ ((new_h-store.h0) @ store.weights))
        rate = (storage-prior_storage)/width
        free_error = float(np.max(abs(residual[free]),initial=0.))/width
        max_free = max(max_free,free_error)
        imbalance=energy_in-energy_out-storage
        max_rate_balance = max(max_rate_balance,abs(rate-reaction-input_power))
        max_energy = max(max_energy,abs(imbalance))
        row = dict(time_s=float(stop),state="integration_endpoint" if committed else "exact_partial_step",
                   storage_change_J=storage,prescribed_out_J=energy_out,generated_J=energy_in,
                   volume_mean_C=float(store.mass @ (T @ store.weights)/store.mass.sum()),
                   prescribed_reaction_into_W=reaction,storage_discrete_rate_W=rate,balance_W=rate-reaction-input_power,
                   source_quadrature_W=input_power,energy_balance_J=imbalance,max_free_residual_W=free_error,newton_updates=updates,
                   endpoint_prescribed_edges=edge_flux,gradient_power_into_W=-gradient,
                   integrated_outward_gradient_J=flux_energy,
                   nodal_range_C=[initial+new.min(),initial+new.max()],quadrature_range_C=[T.min(),T.max()],
                   polynomial_range_C=polynomial.tolist(),internal_stage_ranges=stage_ranges,
                   probe_temperatures_C={key:initial+float(np.dot(w,new[rows])) for key,(rows,w,_) in probes.items()})
        if weighted is not None:
            row["probe_C"] = initial+float(weighted @ new)
        history.append(row)
        if committed:
            field,old_h = new,new_h
            outlet,generated,gradient_out,prior_storage = energy_out,energy_in,flux_energy,storage
            accepted += 1
    result = dict(source="independent transient Tri6 finite-element enthalpy solution",scheme=req["scheme"],
                  first_step="backward_euler",step_s=dt,steps=req["steps"],integrated_steps=accepted,history=history,
                  storage_law="Integral of piecewise-linear specific heat, with uniform density",
                  material_knots_C_J_kgK=np.column_stack((store.law.t,store.law.values)).tolist(),
                  enthalpy_relative_to_initial_J_kg=(store.law.integrals-store.h0).tolist(),
                  material_mass_kg=float(store.mass.sum()),integration_points_per_element=len(store.weights),
                  max_free_residual_W=max_free,max_step_energy_imbalance_W=max_rate_balance,max_cumulative_energy_imbalance_J=max_energy)
    return result,mesh.ids,initial+field
