"""Integrate positive piecewise-linear thermal properties and invert the Kirchhoff potential."""
import numpy as np


class IntegratedThermalProperty:
    """Exact primitive on a verified temperature interval; ordinates use the caller's units."""

    def __init__(self, definition, temperature_unit, name, *, allow_fahrenheit=False):
        if not isinstance(definition, dict) or definition.keys() != {"temperature_unit", "points"}:
            raise ValueError(f"{name} table needs temperature_unit and [temperature, property] points.")
        source_unit = definition["temperature_unit"]
        source_units = ("C", "K", "F") if allow_fahrenheit else ("C", "K")
        if source_unit not in source_units or temperature_unit not in ("C", "K"):
            raise ValueError(f"Expected a {name} axis in {source_units} and a C or K study.")
        values = np.asarray(definition["points"])
        if (values.ndim != 2 or values.shape[1] != 2 or len(values) < 2 or
                values.dtype.kind not in "fiu" or not np.isfinite(values).all()):
            raise ValueError(f"Expected at least two finite temperature/{name} pairs.")
        self.t, self.values = values.astype(float).T
        if source_unit == "F":
            self.t = (self.t - 32.) * (5./9.)
            source_unit = "C"
        if np.any(self.t < (-273.15 if source_unit == "C" else 0.0)) or np.any(self.values <= 0):
            raise ValueError(f"{name} must be positive throughout the table at physical temperatures.")
        if source_unit != temperature_unit:
            self.t = self.t + (273.15 if temperature_unit == "K" else -273.15)
        dt = np.diff(self.t)
        if not np.all(dt > 0):
            raise ValueError(f"{name} knots must have strictly increasing temperatures.")
        self.slope = np.diff(self.values) / dt
        self.integrals = np.r_[0., np.cumsum(dt * (self.values[:-1] + self.values[1:]) * .5)]
        if not np.isfinite(self.integrals).all() or not np.isfinite(self.slope).all() or not np.all(np.diff(self.integrals) > 0):
            raise ValueError(f"{name} table integrals exceed the available numerical range.")

    @staticmethod
    def _interval(values, knots):
        values = np.asarray(values, dtype=float)
        # Admit only floating-point roundoff at endpoints, including a change of temperature scale.
        margin = 32 * np.finfo(float).eps * max(abs(knots[0]), abs(knots[-1]), np.finfo(float).tiny)
        if not np.isfinite(values).all() or np.any(values < knots[0]-margin) or np.any(values > knots[-1]+margin):
            raise ValueError("Value outside the verified thermal property table.")
        values = np.clip(values, knots[0], knots[-1])
        i = np.clip(np.searchsorted(knots, values, side="right") - 1, 0, len(knots)-2)
        return values, i

    def integral(self, temperature):
        t, i = self._interval(temperature, self.t)
        dt = t - self.t[i]
        return self.integrals[i] + dt * (self.values[i] + .5*self.slope[i]*dt)


class ConductivityTable(IntegratedThermalProperty):
    """Temperatures use the caller's C or K scale; potentials are measured in W/m."""

    def __init__(self, definition, temperature_unit):
        super().__init__(definition, temperature_unit, "conductivity")
        self.k, self.u = self.values, self.integrals

    potential = IntegratedThermalProperty.integral

    def temperature(self, potential):
        u, i = self._interval(potential, self.u)
        du = u - self.u[i]
        fraction = du / (self.u[i+1] - self.u[i])
        # k^2 is affine in U. hypot stays positive for rising, falling and constant segments.
        k = np.hypot(np.sqrt(1-fraction)*self.k[i], np.sqrt(fraction)*self.k[i+1])
        return self.t[i] + 2*du / (self.k[i]+k)


def element_potential_range(values, connectivity):
    """Extrema of U on affine Tri3 or Tri6, including off-node edge and interior extrema."""
    lower, upper = float(values.min()), float(values.max())
    if connectivity.shape[1] == 3:
        return np.array([lower, upper])
    a, b, c, ab, bc, ca = values[connectivity].T
    for start, end, mid in ((a,b,ab), (b,c,bc), (c,a,ca)):
        quad = 2*(start+end-2*mid)
        linear = end-start-quad
        t = np.divide(-linear, 2*quad, out=np.zeros_like(quad), where=quad != 0)
        within = (t > 0) & (t < 1)
        extrema = (start + .5*linear*t)[within]
        lower = float(extrema.min(initial=lower))
        upper = float(extrema.max(initial=upper))
    # p(r,s)=a+dr*r+ds*s+rr*r^2+rs*r*s+ss*s^2. Saddles are bounded by the edges.
    rr, ss = 2*(a+b-2*ab), 2*(a+c-2*ca)
    rs = 4*(bc-ab-ca+a)
    dr, ds = b-a-rr, c-a-ss
    det = 4*rr*ss-rs*rs
    r = np.divide(rs*ds-2*ss*dr, det, out=np.zeros_like(det), where=det > 0)
    s = np.divide(rs*dr-2*rr*ds, det, out=np.zeros_like(det), where=det > 0)
    within = (det > 0) & (r > 0) & (s > 0) & (r+s < 1)
    extrema = (a + .5*(r*dr+s*ds))[within]
    return np.array([extrema.min(initial=lower), extrema.max(initial=upper)])
