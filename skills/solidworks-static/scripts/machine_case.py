"""Run verified, reduced-order boom pose studies. No native or design acceptance."""
import argparse
import hashlib
import json
from pathlib import Path
import numpy as np

from machine_loads import cylinder, pose_wrench, require, rotation, vector
from member_response import box_cantilever


def evaluate(case):
    """A uniform cantilever with tip attachments, world loads and prescribed cylinder pressure.

    The hydraulic eye lies on the free-end section (eccentricity permitted).
    This is imposed loading, not a linkage solution for an unknown cylinder force.
    """
    require(case["schema"]=="box-cantilever-v1" and case["poses"], "Missing poses or unsupported schema")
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
        require(isinstance(name,str) and name.strip() and name not in results, "Ambiguous case ID")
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
        require(forces and all(abs(vector(f["point_mm"])[0]-tip[0])<1e-7 for f in forces),
                "All attachments must be on the free-end plane")
        self_weight = [dict(kg=mass,center_mm=.5*tip)]
        applied,torque = pose_wrench(pose,forces,self_weight,gravity,base)
        f,m = pose_wrench(pose,forces,[],gravity,base+R@tip)
        result = box_cantilever(length,b,h,t,young*1e6,nu,R.T@f,R.T@m/1000,R.T@gravity*mass/length)
        f_error = np.linalg.norm(R@result["support_force_N"]+applied)
        m_error = np.linalg.norm(R@result["support_moment_Nm"]+torque/1000)
        require(f_error<1e-9*max(1,np.linalg.norm(applied)) and
                m_error<1e-9*max(1,np.linalg.norm(torque)/1000), "Support balance failed")
        results[name] = dict(local=result,tip_mm_world=R@result["tip_displacement_m"]*1000,
                             applied_N_world=applied,moment_Nm_about_support_world=torque/1000,
                             residual_N=f_error,residual_Nm=m_error,hydraulic=hydraulic)
    return dict(scope="diagnostic_linear_fixed_root",member_mass_kg=mass,poses=results)


def unique_fields(pairs):
    data = {}
    for k,v in pairs:
        require(k not in data,"Duplicate input key")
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
    require(digest==args.sha256.lower(), "Input hash mismatch")
    case = json.loads(raw.decode("utf-8-sig"),object_pairs_hook=unique_fields)
    result = evaluate(case)
    result["input_sha256"] = digest
    result["module_sha256"] = {p:hashlib.sha256(Path(__file__).with_name(p).read_bytes()).hexdigest()
                               for p in ("machine_case.py","machine_loads.py","member_response.py","beam_buckling.py")}
    message = json.dumps(result,default=lambda obj:obj.tolist(),allow_nan=False,ensure_ascii=False,indent=2)
    with args.output.open("x",encoding="utf-8") as stream:
        stream.write(message)


if __name__=="__main__":
    main()
