"""Run verified, reduced-order boom pose studies. No native or design acceptance."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import numpy as np

from machine_loads import cylinder, pose_wrench, require, rotation, vector
from member_response import box_cantilever


def _fields(obj, path, required, optional=()):
    require(isinstance(obj, dict), f"{path} must be an object")
    for key in obj:
        require(key in required or key in optional, f"{path}: unsupported field or units {key!r}")
    for key in required:
        require(key in obj, f"{path}: missing {key}")


def _number(value, path):
    try:
        ok = (isinstance(value, (int, float, np.integer, np.floating))
              and not isinstance(value, bool) and math.isfinite(value))
    except OverflowError:
        ok = False
    require(ok, f"{path} must be a finite number")


def _triple(values, path):
    require((isinstance(values, (list, tuple)) or isinstance(values, np.ndarray) and values.ndim == 1)
            and len(values) == 3,
            f"{path} must be a 3-vector")
    for value in values:
        _number(value, path)


def _validate(case):
    # Validate the complete request before solving the first pose. Unit suffixes are part
    # of the schema. Never coerce strings or booleans through NumPy's float conversion.
    _fields(case, "case", ("schema", "section", "gravity_m_s2", "poses"), ("purpose",))
    require(case["schema"] == "box-cantilever-v1", "Unsupported schema")
    if "purpose" in case:
        require(isinstance(case["purpose"], str) and case["purpose"].strip(), "Invalid purpose")
    _triple(case["gravity_m_s2"], "gravity_m_s2")
    section = case["section"]
    _fields(section, "section", ("length_mm", "width_mm", "height_mm", "wall_mm",
                                 "young_MPa", "poisson", "density_kg_m3"))
    for key, value in section.items():
        _number(value, "section."+key)
        require(-1 < value < .5 if key == "poisson" else value > 0, f"Invalid section.{key}")
    require(isinstance(case["poses"], list) and case["poses"], "poses must be a nonempty array")
    names = set()
    for i, pose in enumerate(case["poses"]):
        path = f"poses[{i}]"
        _fields(pose, path, ("name", "rotation", "translation_mm", "forces"), ("cylinder",))
        name = pose["name"]
        require(isinstance(name, str) and name.strip() and name.strip() not in names, f"Ambiguous {path}.name")
        names.add(name.strip())
        matrix = pose["rotation"]
        require((isinstance(matrix, (list, tuple)) or isinstance(matrix, np.ndarray) and matrix.ndim == 2)
                and len(matrix) == 3,
                f"{path}.rotation must be 3 by 3")
        for row in matrix:
            _triple(row, path+".rotation")
        rotation(matrix)
        _triple(pose["translation_mm"], path+".translation_mm")
        require(isinstance(pose["forces"], list) and (pose["forces"] or "cylinder" in pose),
                f"{path}.forces must be an array with at least one attachment including any cylinder")
        for j, load in enumerate(pose["forces"]):
            where = f"{path}.forces[{j}]"
            _fields(load, where, ("force_N", "point_mm", "local_moment_Nmm"))
            for key, value in load.items():
                _triple(value, where+"."+key)
            require(abs(load["point_mm"][0]-section["length_mm"]) < 1e-7,
                    f"{where}.point_mm must be on the free-end plane")
        if "cylinder" in pose:
            c = pose["cylinder"]
            where = path+".cylinder"
            _fields(c, where, ("base_mm", "local_eye_mm", "bore_mm", "rod_mm", "cap_MPa", "rod_MPa",
                               "unsupported_length_mm", "effective_length_factor", "young_MPa"))
            for key, value in c.items():
                if key in ("base_mm", "local_eye_mm"):
                    _triple(value, where+"."+key)
                else:
                    _number(value, where+"."+key)
                    require(value >= 0 if key in ("cap_MPa", "rod_MPa") else value > 0, f"Invalid {where}.{key}")
            require(c["bore_mm"] > c["rod_mm"], f"{where}.bore_mm must exceed rod_mm")
            require(abs(c["local_eye_mm"][0]-section["length_mm"]) < 1e-7,
                    f"{where}.local_eye_mm must be on the free-end plane")


def evaluate(case):
    """A uniform cantilever with tip attachments, world loads and prescribed cylinder pressure.

    The hydraulic eye lies on the free-end section (eccentricity permitted).
    This is imposed loading, not a linkage solution for an unknown cylinder force.
    """
    _validate(case)
    section = case["section"]
    length,b,h,t = [section[k]/1000 for k in ("length_mm","width_mm","height_mm","wall_mm")]
    young = section["young_MPa"]
    nu = section["poisson"]
    density = section["density_kg_m3"]
    gravity = vector(case["gravity_m_s2"])
    area = b*h-(b-2*t)*(h-2*t)
    require(np.isfinite([density,area]).all() and min(area,density)>0 and 0<t<=.1*min(b,h)
            and length>=5*max(b,h), "Requires a thin-walled slender member")
    mass = density*area*length
    tip = np.array([1000*length,0.,0.])
    results = {}
    for pose in case["poses"]:
        name = pose["name"]
        R = rotation(pose["rotation"])
        base = vector(pose["translation_mm"])
        forces = list(pose["forces"])
        hydraulic = None
        if "cylinder" in pose:
            c = pose["cylinder"]
            pin = vector(c["local_eye_mm"])
            world = base+R@pin
            hydraulic = cylinder(c["base_mm"],world,c["bore_mm"],c["rod_mm"],
                                 c["cap_MPa"],c["rod_MPa"],c["unsupported_length_mm"],
                                 c["effective_length_factor"],c["young_MPa"])
            forces.append(dict(point_mm=pin,force_N=hydraulic["force_at_eye_N"],local_moment_Nmm=[0,0,0]))
        self_weight = [dict(kg=mass,center_mm=.5*tip)]
        attachments = [
            dict(source=f"forces[{j}]" if j < len(pose["forces"]) else "cylinder",
                 point_local_mm=load["point_mm"], point_world_mm=base+R@vector(load["point_mm"]),
                 force_world_N=load["force_N"], moment_local_Nmm=load["local_moment_Nmm"])
            for j, load in enumerate(forces)
        ]
        applied,torque = pose_wrench(pose,forces,self_weight,gravity,base)
        f,m = pose_wrench(pose,forces,[],gravity,base+R@tip)
        result = box_cantilever(length,b,h,t,young*1e6,nu,R.T@f,R.T@m/1000,R.T@gravity*mass/length)
        f_error = np.linalg.norm(R@result["support_force_N"]+applied)
        m_error = np.linalg.norm(R@result["support_moment_Nm"]+torque/1000)
        require(f_error<1e-9*max(1,np.linalg.norm(applied)) and
                m_error<1e-9*max(1,np.linalg.norm(torque)/1000), "Support balance failed")
        results[name] = dict(local=result,tip_mm_world=R@result["tip_displacement_m"]*1000,
                             applied_N_world=applied,moment_Nm_about_support_world=torque/1000,
                             residual_N=f_error,residual_Nm=m_error,hydraulic=hydraulic,
                             load_basis=dict(support="fixed_root", root_world_mm=base, local_to_world=R,
                                 force_count=len(pose["forces"]), cylinder_count=int(hydraulic is not None),
                                 attachments=attachments, cylinder_input=pose.get("cylinder"),
                                 gravity_world_m_s2=gravity, weight_world_N=mass*gravity,
                                 mass_center_world_mm=base+R@(.5*tip)))
    return dict(scope="diagnostic_linear_fixed_root",member_mass_kg=mass,poses=results,purpose=case.get("purpose"))


def unique_fields(pairs):
    data = {}
    for k,v in pairs:
        require(k not in data,f"Duplicate input key: {k}")
        data[k] = v
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input",type=Path)
    parser.add_argument("--sha256",required=True)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    raw = args.input.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        require(digest==args.sha256.lower(), "Input hash mismatch")
        case = json.loads(raw.decode("utf-8-sig"),object_pairs_hook=unique_fields)
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            result = evaluate(case)
    except (ValueError, ArithmeticError) as error:
        parser.error(str(error))
    result["input_sha256"] = digest
    result["module_sha256"] = {p:hashlib.sha256(Path(__file__).with_name(p).read_bytes()).hexdigest()
                               for p in ("machine_case.py","machine_loads.py","member_response.py","beam_buckling.py")}
    message = json.dumps(result,default=lambda obj:obj.tolist(),allow_nan=False,ensure_ascii=False,indent=2)
    with args.output.open("x",encoding="utf-8") as stream:
        stream.write(message)


if __name__=="__main__":
    main()
