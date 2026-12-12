"""Independent checks for histories of accepted steps, cyclic loading, heat and vibration."""
from hashlib import sha256
import numpy as np
from machine_loads import require


def field_digest(fields):
    """Canonical hash for a complete state on a given mesh, keeping field names and shapes."""
    digest = sha256()
    require(fields, "Empty history state")
    for key in sorted(fields):
        a = np.ascontiguousarray(fields[key],dtype="<f8")
        require(key and a.size and np.isfinite(a).all(), "Invalid history field")
        digest.update(repr((key,a.shape)).encode())
        digest.update(a.tobytes())
    return digest.hexdigest()


def increments(initial, records, final):
    """Reject skipped, repeated, failed, or disconnected accepted steps."""
    start,state = initial
    require(np.isfinite(start) and records, "Missing step history")
    for row in records:
        require(row["accepted"] is True and row["from"]==start and
                np.isfinite(row["to"]) and row["to"]>start and row["prior_sha256"]==state and
                len(state)==64 and all(k in "0123456789abcdef" for k in state), "Broken state or clock")
        start,state = row["to"],row["state_sha256"]
    require((start,state)==final and len(state)==64 and all(k in "0123456789abcdef" for k in state),
            "Incorrect handoff state")


def cyclic_bar(time_s, strain, young, initial_yield, hardening):
    """Small-strain uniaxial linear isotropic hardening. Stress and work density in MPa."""
    times,eps = np.asarray(time_s,float),np.asarray(strain,float)
    require(times.ndim==1 and len(times)>1 and eps.shape==times.shape and eps[0]==0
            and np.isfinite([times,eps]).all() and np.all(np.diff(times)>0) and
            np.isfinite([young,initial_yield,hardening]).all() and min(young,initial_yield)>0
            and hardening>=0, "Invalid material or clock")
    plastic = accumulated = 0.
    result = []
    def state(i):
        return field_digest(dict(strain=eps[i],plastic=plastic,accumulated=accumulated))
    initial = prior = state(0)
    for i in range(1,len(eps)):
        trial = young*(eps[i]-plastic)
        dl = max(0.,abs(trial)-initial_yield-hardening*accumulated)/(young+hardening)
        plastic += np.sign(trial)*dl
        accumulated += dl
        stress = young*(eps[i]-plastic)
        tangent = young*hardening/(young+hardening) if dl>0 else young
        require(abs(stress)<=initial_yield+hardening*accumulated+1e-10*initial_yield,
                "Yield condition failed")
        next_state = state(i)
        result.append({"from":times[i-1],"to":times[i],"accepted":True,
                       "prior_sha256":prior,"state_sha256":next_state,
                       "stress_MPa":stress,"tangent_MPa":tangent,"plastic_strain":plastic,
                       "dissipated_MPa":initial_yield*accumulated})
        prior = next_state
    increments((times[0],initial),result,(times[-1],state(len(eps)-1)))
    return result


def heat_balance(times_s, internal_J, external_W, transfers, power_tol_W, energy_tol_J):
    """Stored energy by body and trapezoidal integration of signed input power.

    Each interface is (i, j, measured_into_i_W, measured_into_j_W). Two
    independent side histories are required. Positive power enters a body.
    """
    t = np.asarray(times_s,float)
    u = np.asarray(internal_J,float)
    p = np.array(external_W,float,copy=True)
    require(t.ndim==1 and len(t)>=2 and u.ndim==2 and u.shape==p.shape and u.shape[0]==len(t)
            and u.shape[1]>0 and np.isfinite(t).all() and np.isfinite([u,p]).all() and
            np.isfinite([power_tol_W,energy_tol_J]).all() and min(power_tol_W,energy_tol_J)>=0
            and np.all(np.diff(t)>0), "Invalid thermal histories")
    imbalance = 0.
    for i,j,left,right in transfers:
        a,b = np.asarray(left,float),np.asarray(right,float)
        require(type(i)==type(j)==int and i!=j and min(i,j)>=0 and max(i,j)<p.shape[1]
                and a.shape==b.shape==t.shape and np.isfinite([a,b]).all(), "Invalid contact flux")
        imbalance = max(imbalance,float(np.abs(a+b).max()))
        p[:,i] += a
        p[:,j] += b
    mismatch = np.diff(u,axis=0)-.5*np.diff(t)[:,None]*(p[1:]+p[:-1])
    error = max(float(np.abs(mismatch).max()),float(np.abs(mismatch.cumsum(0)).max()))
    require(imbalance<=power_tol_W and error<=energy_tol_J, "Unbalanced interface or storage history")
    return dict(max_interface_W=imbalance,max_energy_error_J=error)


def transfer(time, input_signal, output_signal, band):
    """Sampled peaks and phase at the dominant input line of a baseline-removed record."""
    a,b,t = (np.asarray(z,float) for z in (input_signal,output_signal,time))
    require(a.ndim==1 and a.shape==b.shape==t.shape and len(a)>=8 and np.isfinite([a,b,t]).all(),
            "Invalid motion series")
    dt = np.diff(t)
    require(dt.min()>0 and np.allclose(dt,dt[0],rtol=1e-7,atol=1e-12) and
            0<band[0]<band[1]<=.5/dt[0]+1e-10, "Invalid time step or frequency band")
    f = np.fft.rfftfreq(len(t),dt[0])
    mask = np.flatnonzero((f>=band[0])&(f<=band[1]))
    A,B = [np.fft.rfft((x-x.mean())*np.hanning(len(x))) for x in (a,b)]
    require(len(mask) and np.max(abs(A[mask]))>0 and np.max(abs(B[mask]))>0, "Missing spectral excitation")
    k = mask[np.argmax(abs(A[mask]))]
    ratio = B[k]/A[k]
    return dict(input_peak=float(abs(a).max()),output_peak=float(abs(b).max()),frequency_Hz=float(f[k]),
                amplitude_ratio=float(abs(ratio)),phase_rad=float(np.angle(ratio)),dt_s=float(dt[0]))
