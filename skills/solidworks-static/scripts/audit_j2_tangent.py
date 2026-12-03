"""Check a saved small-strain J2 stress and algorithmic tangent at integration points.

The NPZ stores Mandel components xx, yy, zz, sqrt(2)xy, sqrt(2)yz, sqrt(2)xz.
Perturbations keep the preceding increment's plastic history fixed.
"""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np


MANDEL_ORDER = ["xx", "yy", "zz", "sqrt2_xy", "sqrt2_yz", "sqrt2_xz"]


def return_stress(strain, old_plastic, old_alpha, bulk, shear, initial_yield, hardening):
    elastic_strain = strain - old_plastic
    trace = elastic_strain[..., :3].sum(axis=-1)
    dev = 2 * shear * elastic_strain
    dev[..., :3] -= (2 * shear / 3 * trace)[..., None]
    trial_eq = np.sqrt(1.5) * np.linalg.norm(dev, axis=-1)
    excess = trial_eq - (initial_yield + hardening * old_alpha)
    delta_alpha = np.maximum(excess, 0.) / (3 * shear + hardening)
    shrinkage = np.divide(3 * shear * delta_alpha, trial_eq, where=trial_eq > 0, out=np.zeros_like(trial_eq))
    stress = dev * (1 - shrinkage)[..., None]
    stress[..., :3] += (bulk * trace)[..., None]
    return stress, excess > 0


def audit(fields, prefix, young, poisson, initial_yield, post_yield_slope, step=None, rtol=1e-6):
    props = (young, poisson, initial_yield, post_yield_slope, rtol)
    if not all(np.isfinite(props)) or not (young > 0 and -1 < poisson < .5 and initial_yield > 0
                                          and 0 <= post_yield_slope < young and rtol > 0):
        raise ValueError("Expected stable isotropic elasticity, positive initial yield and 0 <= Et < E.")
    if step is None:
        step = 1e-6 * initial_yield / young
    if not np.isfinite(step) or step <= 0:
        raise ValueError("The finite-difference strain step must be positive and finite.")
    if np.asarray(fields["mandel_order"]).tolist() != MANDEL_ORDER:
        raise ValueError("Unexpected Mandel order or shear convention.")
    strain, old_plastic, old_alpha, stress, tangent = [
        np.asarray(fields[prefix + key], dtype=float) for key in
        ("strain_mandel", "prior_plastic_strain_mandel", "prior_eq_plastic_strain", "stress_MPa_mandel", "tangent_MPa_mandel")]
    if not strain.size or strain.shape[-1:] != (6,) or old_plastic.shape != strain.shape or stress.shape != strain.shape:
        raise ValueError("Strain, prior plastic strain and current stress must share a nonempty (..., 6) shape.")
    if old_alpha.shape != strain.shape[:-1] or tangent.shape != strain.shape + (6,):
        raise ValueError("Prior equivalent plastic strain and current tangent must correspond point by point.")
    if np.any(old_alpha < 0) or not all(np.isfinite(x).all() for x in (strain, old_plastic, old_alpha, stress, tangent)):
        raise ValueError("Invalid plastic history or nonfinite saved field.")

    hardening = young * post_yield_slope / (young - post_yield_slope)
    bulk = young / (3 * (1 - 2 * poisson))
    shear = young / (2 * (1 + poisson))
    state = (old_plastic, old_alpha, bulk, shear, initial_yield, hardening)
    calculated, active = return_stress(strain, *state)
    stress_error = np.linalg.norm(calculated - stress, axis=-1) / np.maximum(initial_yield, np.linalg.norm(calculated, axis=-1))
    smooth = np.ones_like(active, dtype=bool)
    numerical = np.empty_like(tangent)
    for column, perturbation in enumerate(step * np.eye(6)):
        plus, plus_flow = return_stress(strain + perturbation, *state)
        minus, minus_flow = return_stress(strain - perturbation, *state)
        smooth &= (plus_flow == active) & (minus_flow == active)
        numerical[..., column] = (plus - minus) / (2 * step)

    norm = np.linalg.norm(numerical, axis=(-2, -1))
    if not np.isfinite(numerical).all() or not np.isfinite(stress_error).all() or np.any(norm[smooth] == 0):
        raise ValueError("The material update or the strain perturbation cannot resolve a finite derivative.")
    tangent_error = np.linalg.norm(tangent[smooth] - numerical[smooth], axis=(-2, -1)) / norm[smooth]
    max_stress = float(np.max(stress_error))
    max_tangent = float(np.max(tangent_error)) if tangent_error.size else None
    if max_stress > rtol or (max_tangent is not None and max_tangent > rtol):
        status = "failed"
    elif not smooth.all():
        status = "indeterminate"
    else:
        status = "passed"
    return dict(status=status, points=int(active.size), plastically_loading_points=int(np.count_nonzero(active)),
                smooth_points_checked=int(np.count_nonzero(smooth)), branch_crossing_points=int(np.count_nonzero(~smooth)),
                young_MPa=young, poisson=poisson, initial_yield_MPa=initial_yield, uniaxial_tangent_MPa=post_yield_slope,
                isotropic_hardening_MPa=hardening, strain_step=step, relative_tolerance=rtol,
                max_relative_stress_error=max_stress, max_relative_tangent_frobenius_error=max_tangent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fields", type=Path)
    parser.add_argument("--prefix", default="", help="Optional state prefix prepended to the five field keys.")
    parser.add_argument("--young-mpa", type=float, required=True)
    parser.add_argument("--poisson", type=float, required=True)
    parser.add_argument("--yield-mpa", type=float, required=True)
    parser.add_argument("--uniaxial-tangent-mpa", type=float, required=True)
    parser.add_argument("--strain-step", type=float)
    parser.add_argument("--rtol", type=float, default=1e-6)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.fields.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
        source.seek(0)
        with np.load(source, allow_pickle=False) as fields:
            report = audit(fields, args.prefix, args.young_mpa, args.poisson, args.yield_mpa,
                           args.uniaxial_tangent_mpa, args.strain_step, args.rtol)
    report.update(fields_sha256=digest, prefix=args.prefix)
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf8")
    return {"passed": 0, "failed": 2, "indeterminate": 3}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
