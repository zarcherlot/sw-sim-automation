"""Controls for time-varying prescribed temperatures, native export pairs and startup modes."""
import copy
import math
from pathlib import Path
import sys
import unittest

import numpy as np
from scipy.integrate import quad
from scipy.special import erfc

# Share the repository's rotated Tri6 strip fixture and the same import path as its evaluation suite.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]/"evaluation"))
from test_transient_shell_dirichlet import L, W, strip, xyz
from audit_temperature_curve import audit
from oscillating_slab import solve as oscillating_slab
from steady_shell_thermal import load_mesh, select_boundary, stiffness
from transient_shell_dirichlet import shell_capacity, solve


class PrescribedCurveTests(unittest.TestCase):
    def test_rotated_mesh_against_dense_mass_elimination_with_initial_jump_and_supply(self):
        n,e,r = strip(3)
        mesh = load_mesh(n,e,1e-9)
        rho_c = r['density_kg_m3']*r['specific_heat_J_kgK']
        M = shell_capacity(mesh,rho_c,r['thickness_m']).toarray()
        K = stiffness(mesh,r['conductivity_W_mK']*r['thickness_m']).toarray()
        _,_,prescriptions,_ = select_boundary(mesh,r,1e-9)
        fixed = np.array(sorted(prescriptions))
        free = np.setdiff1d(np.arange(len(mesh.ids)),fixed)
        on_right = np.array(['right' in prescriptions[i] for i in fixed])
        left, right = r['boundaries']
        left['temperature_C'] = r['initial_C']
        right.pop('temperature_C')
        times = [0,.07,.2,.4]
        temperatures = [35.,-8.,27.,3.]  # t=0+ differs from the stored uniform initial field.
        right['time_temperature_C'] = list(map(list,zip(times,temperatures)))
        times_q, factors = [0.,.13,.2], [0.,1.,-.5]
        r.update(scheme='crank_nicolson', step_s=.1, steps=2, sample_times_s=[.035,.16],
                 heat_sources=[{'id':'body','element_ids':mesh.element_ids.tolist(),'volumetric_power_W_per_m3':41.,
                                'time_factors':list(map(list,zip(times_q,factors)))}])
        result,ids,field = solve(n,e,r)
        self.assertEqual(result['interior_temperature_knots_s'],[.07])
        self.assertEqual(result['interior_source_knots_s'],[.13])
        hist = {r['time_s']:r for r in result['history']}
        self.assertEqual(hist[0]['volume_mean_C'],r['initial_C'])
        self.assertEqual(hist[.035]['state'],'exact_partial_step')
        self.assertEqual(hist[.16]['state'],'exact_partial_step')
        fixed_values = lambda t: np.where(on_right, np.interp(t,times,temperatures)-r['initial_C'],0.)
        unit_load = M.sum(axis=1)*41./rho_c
        u = np.zeros(len(ids))
        u[fixed] = fixed_values(0.)
        u[free] = np.linalg.solve(M[np.ix_(free,free)],-M[np.ix_(free,fixed)] @ u[fixed])
        self.assertAlmostEqual(hist[0]['initial_boundary_impulse_into_J'],M.sum(axis=0) @ u,places=13)
        previous = 0.
        for stop in (.035,.07,.1,.13,.16,.2):
            dt = stop-previous
            A = M + .5*dt*K
            integral = .5*dt*(np.interp(previous,times_q,factors)+np.interp(stop,times_q,factors))
            new = np.zeros_like(u)
            new[fixed] = fixed_values(stop)
            rhs = (M-.5*dt*K) @ u + integral*unit_load
            new[free] = np.linalg.solve(A[np.ix_(free,free)], rhs[free]-A[np.ix_(free,fixed)] @ new[fixed])
            self.assertAlmostEqual(hist[stop]['storage_change_J'], M.sum(axis=0) @ new,places=13)
            if stop not in (.035,.16):
                u,previous = new,stop
        np.testing.assert_allclose(field,r['initial_C']+u,atol=1e-11,rtol=0)
        self.assertLess(result['max_cumulative_energy_imbalance_J'],1e-13)
        np.testing.assert_array_equal(solve(n,e,{**r, 'sample_times_s':[]})[2],field)

    def test_shared_corner_compares_the_entire_law_and_ignores_knots_past_end(self):
        n,e,r = strip(2)
        r.update(scheme='crank_nicolson',step_s=.1,steps=2)
        for edge in r['boundaries']:
            edge.update(temperature_C=4.,time_factors=[[0,0],[.1,-.5],[.2,1],[.4,1]])
        top = {'id':'top','ends_m':[xyz(0,W),xyz(L,W)],
               'time_temperature_C':[[0,0],[.05,-1],[.1,-2],[.2,4],[.3,-10]]}
        r['boundaries'].append(top)
        result,_,_ = solve(n,e,r)
        self.assertEqual(result['boundaries']['top']['initial_right_limit_C'],0.)
        top['time_temperature_C'][1][1] = 1
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            solve(n,e,r)

    def test_zero_celsius_multiplier_and_invalid_or_ambiguous_requests(self):
        n,e,r = strip(2)
        r.update(scheme='crank_nicolson',step_s=.1,steps=2,initial_C=0.)
        for edge in r['boundaries']:
            edge.update(temperature_C=0.,time_factors=[[0,-1],[.2,2]])
        np.testing.assert_array_equal(solve(n,e,r)[2],0.)
        for changes in ({'time_temperature_C':[[0,0],[.2,0]]}, {'temperature_C':None},
                        {'time_factors':[[0,0],[.1,1]]}, {'time_factors':[[0,0],[.2,1],[.2,2]]},
                        {'time_factors':[[0,0],[.2,math.inf]]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                cfg = copy.deepcopy(r)
                cfg['boundaries'][1].update(changes)
                solve(n,e,cfg)


    def test_source_quadrature_on_a_step_crossing_the_end_of_a_ramp(self):
        n,e,r = strip(3)
        mesh = load_mesh(n,e,1.e-9)
        flux = 5.
        ramp_end = .03
        power = L*W*flux
        capacity = L*W*r['thickness_m']*r['density_kg_m3']*r['specific_heat_J_kgK']
        r.update(boundaries=[], step_s=.04, steps=3, sample_times_s=[.015,.035,.055],
                 heat_sources=[dict(id="heater", element_ids=mesh.element_ids.tolist(), surface_flux_W_per_m2=flux,
                                    time_factors=[[0.,0.],[ramp_end,1.],[.12,1.]])])
        for scheme in ('crank_nicolson','backward_euler'):
            with self.subTest(scheme=scheme):
                r['scheme'] = scheme
                result,_,field = solve(n,e,r)
                history = {row['time_s']:row for row in result['history']}
                self.assertEqual(result['integrated_steps'],4)
                self.assertEqual(result['interior_source_knots_s'],[ramp_end])
                self.assertEqual(history[ramp_end]['state'],'integration_endpoint')
                self.assertEqual(history[.015]['state'],'exact_partial_step')
                for t,row in history.items():
                    curve_energy = power*(t*t/(2*ramp_end) if t < ramp_end else t-ramp_end/2)
                    endpoint_energy = power*min(t/ramp_end,1.)*t
                    expected = endpoint_energy if scheme == 'backward_euler' else curve_energy
                    self.assertAlmostEqual(row['source_curve_integral_J'],curve_energy,places=13)
                    self.assertAlmostEqual(row['generated_J'],expected,places=13)
                    self.assertAlmostEqual(row['storage_change_J'],expected,places=12)
                    self.assertAlmostEqual(row['source_quadrature_error_J'],expected-curve_energy,places=13)
                self.assertAlmostEqual(history[ramp_end]['source_interval_mean_W'],power/2,places=13)
                self.assertAlmostEqual(history[ramp_end]['source_quadrature_W'],
                                       power if scheme == 'backward_euler' else power/2,places=13)
                np.testing.assert_allclose(field,r['initial_C']+expected/capacity,atol=1.e-11,rtol=0)
                np.testing.assert_array_equal(solve(n,e,{**r,'sample_times_s':[]})[2],field)

    def test_backward_euler_uses_the_prescribed_end_temperature_and_consistent_mass(self):
        n,e,r = strip(3)
        r.update(scheme='backward_euler',initial_C=0.,step_s=.04,steps=1)
        r['boundaries'][0]['temperature_C'] = 0.
        right = r['boundaries'][1]
        right.update(temperature_C=12.,time_factors=[[0.,0.],[.04,1.]])
        mesh = load_mesh(n,e,1.e-9)
        _,_,constraints,_ = select_boundary(mesh,r,1.e-9)
        fixed = np.array(sorted(constraints))
        free = np.setdiff1d(np.arange(len(mesh.ids)),fixed)
        M = shell_capacity(mesh,r['density_kg_m3']*r['specific_heat_J_kgK'],r['thickness_m']).toarray()
        K = stiffness(mesh,r['conductivity_W_mK']*r['thickness_m']).toarray()
        A = M+r['step_s']*K
        expected = np.zeros(len(mesh.ids))
        expected[fixed] = [12. if 'right' in constraints[i] else 0. for i in fixed]
        expected[free] = np.linalg.solve(A[np.ix_(free,free)],-A[np.ix_(free,fixed)]@expected[fixed])
        result,_,field = solve(n,e,r)
        np.testing.assert_allclose(field,expected,atol=1.e-12,rtol=0)
        self.assertAlmostEqual(result['history'][-1]['prescribed_out_J'],-M.sum(axis=0)@field,places=13)


class CurveExportsAndSlabTests(unittest.TestCase):
    raw = ('<?xml version="1.0"?><curves><functioncurve name="End" type="1" shape="0">'
           '<data points="0 0"/><data points="1 -0.333333"/><data points="2 0.1"/></functioncurve></curves>').encode('utf-16')
    graph = ('End\nX Title: Time (sec)\nY Title: Temperature (Celsius)\n'
             'Point, X, Y1 (Temperature (Celsius))\n1,0,0,\n2,1,-3.333,\n3,2,1,\n').encode()

    def test_native_factor_and_printed_celsius_have_distinct_signed_ordinates(self):
        output = audit(self.raw,self.graph,10,1)
        self.assertEqual(output['knots_after_study'],1)
        self.assertEqual(output['display_boundary']['time_temperature_C'][1],[1,-3.333])
        self.assertEqual(output['multiplier_boundary']['time_factors'][1],[1,-.333333])
        self.assertAlmostEqual(output['max_abs_scaled_minus_display_C'],.00033,places=12)
        for data in (self.graph.replace(b'End',b'Other'), self.graph.replace(b'(sec)',b'(min)'),
                     self.graph.replace(b'Celsius',b'Kelvin'), self.graph.replace(b'3,2,1,',b'3,1.5,1,'),
                     self.graph.replace(b'2,1,-3.333,',b'2,1,-3.333,4')):
            with self.subTest(data=data), self.assertRaises(ValueError):
                audit(self.raw,data,10,1)
        with self.assertRaisesRegex(ValueError,'cover'):
            audit(self.raw,self.graph,10,3)

    def test_nonzero_phase_against_step_response_convolution(self):
        Lx, x, alpha, A, phase, omega = .7,.42,.08,-17.,.63,4.
        times = [0.,.006,.13,.63]
        cfg = dict(length_m=Lx,x_m=x,diffusivity_m2_s=alpha,amplitude_K=A,frequency_Hz=omega/(2*np.pi),
                   phase_rad=phase,initial_C=23.,times_s=times,modes=4096)
        data = oscillating_slab(**cfg)
        def step(t):
            if not t:
                return 0.
            lengths = (2*np.arange(12)+1)*Lx
            return (erfc((lengths-x)/(2*np.sqrt(alpha*t)))-erfc((lengths+x)/(2*np.sqrt(alpha*t)))).sum()
        for t,row in zip(times,data['samples']):
            expected = 23 + A*np.sin(phase)*step(t) + quad(lambda s: A*omega*np.cos(omega*(t-s)+phase)*step(s),0,t)[0]
            self.assertAlmostEqual(row['temperature_C'],expected,places=10)
        self.assertAlmostEqual(data['initial_right_limit_C'],23+A*np.sin(phase))
        right = oscillating_slab(**{**cfg,'x_m':Lx})
        self.assertAlmostEqual(right['samples'][0]['temperature_C'],23.)
        self.assertAlmostEqual(right['samples'][-1]['temperature_C'],23+A*np.sin(omega*times[-1]+phase))
        cold = oscillating_slab(**{**cfg,'diffusivity_m2_s':1e-8})
        self.assertTrue(np.isfinite(cold['transfer_magnitude']))
        self.assertLess(cold['transfer_magnitude'],1e-12)


if __name__ == '__main__':
    unittest.main()
