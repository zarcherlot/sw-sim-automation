"""Project a static load's moment onto a stated free rigid rotation axis."""

import argparse
import hashlib
import json
import math
from pathlib import Path


def vector(data, name):
    if (not isinstance(data, (list, tuple)) or len(data) != 3
            or any(type(x) not in (int, float) or not math.isfinite(x) for x in data)):
        raise ValueError(f'{name} must have three finite numeric components')
    return data


def cross(a, b):
    ax, ay, az = a
    bx, by, bz = b
    return [ay*bz - az*by, az*bx - ax*bz, ax*by - ay*bx]


def audit(data, pivot_mm, axis, tolerance_nm):
    """Use the external wrench only, in the global frame of the native equilibrium record."""
    if type(data.get('static_step')) is not int or data['static_step'] < 1 or data.get('frame') != 'model_global':
        raise ValueError('Expected a positive static_step and the model_global frame')
    force = vector(data.get('applied_force_N'), 'applied force in N')
    origin_moment = vector(data.get('applied_moment_about_global_origin_Nm'), 'applied moment in N m')
    origin_to_pivot_m = [x/1000 for x in vector(pivot_mm, 'pivot in mm')]
    axis = vector(axis, 'axis direction')
    length = math.hypot(*axis)
    if not 0 < length < math.inf:
        raise ValueError('Use a finite nonzero rotation axis')
    if not math.isfinite(tolerance_nm) or tolerance_nm < 0:
        raise ValueError('Use a finite nonnegative absolute moment tolerance')
    unit = [x/length for x in axis]
    moment = [m - r for m, r in zip(origin_moment, cross(origin_to_pivot_m, force))]
    generalized_torque = math.fsum(a*m for a, m in zip(unit, moment))
    return {
        'schema': 'static-released-rigid-rotation/1', 'static_step': data['static_step'], 'frame': 'model_global',
        'assumed_pivot_mm': pivot_mm, 'unit_axis': unit, 'applied_force_N': force,
        'applied_moment_about_global_origin_Nm': origin_moment, 'applied_moment_about_assumed_pivot_Nm': moment,
        'generalized_applied_torque_Nm': generalized_torque, 'absolute_tolerance_Nm': tolerance_nm,
        'passes_compatibility_screen': abs(generalized_torque) <= tolerance_nm,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('equilibrium', type=Path, help='Native face-force-equilibrium.json with global applied force and moment')
    parser.add_argument('--pivot-mm', type=float, nargs=3, required=True, metavar=('X', 'Y', 'Z'))
    parser.add_argument('--axis', type=float, nargs=3, required=True, metavar=('X', 'Y', 'Z'))
    parser.add_argument('--torque-tol-nm', type=float, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = args.equilibrium.read_bytes()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('The equilibrium JSON must contain an object')
        report = audit(data, args.pivot_mm, args.axis, args.torque_tol_nm)
        report.update(source=str(args.equilibrium.resolve()), source_sha256=hashlib.sha256(raw).hexdigest())
        with args.output.open('x', encoding='utf-8') as file:
            json.dump(report, file, indent=2, allow_nan=False)
            file.write('\n')
    except (ValueError, OSError, OverflowError) as error:
        parser.error(str(error))
    print(json.dumps({'generalized_applied_torque_Nm': report['generalized_applied_torque_Nm'],
                      'passes_compatibility_screen': report['passes_compatibility_screen']}))
    return 0 if report['passes_compatibility_screen'] else 3


if __name__ == '__main__':
    raise SystemExit(main())
