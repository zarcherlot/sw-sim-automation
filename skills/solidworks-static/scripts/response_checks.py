"""Diagnostics for measured loading, impacts and discretization studies."""
import numpy as np
from scipy.signal import find_peaks


def _series(*items):
    arrays = [np.asarray(x,float) for x in items]
    if any(x.ndim!=1 or x.size<3 or x.shape!=arrays[0].shape or not np.isfinite(x).all() for x in arrays):
        raise ValueError("Invalid series")
    return arrays


def curve_features(travel, force):
    """First ascending 10–40% secant and signed work up to the sampled maximum."""
    x,y = _series(travel,force)
    i = int(np.argmax(y))
    if i<2 or y[i]<=0:
        raise ValueError("No positive loading branch")
    def crossing(threshold):
        j = int(np.flatnonzero(y[:i+1]>=threshold)[0])
        if j==0:
            raise ValueError("No initial loading range")
        return x[j-1]+(threshold-y[j-1])*(x[j]-x[j-1])/(y[j]-y[j-1])
    dx = crossing(.4*y[i])-crossing(.1*y[i])
    if dx<=0:
        raise ValueError("Invalid displacement direction")
    return dict(peak=float(y[i]),at_peak=float(x[i]),peak_at_end=i==len(y)-1,
                secant=float(.3*y[i]/dx),work=float(np.sum(np.diff(x[:i+1])*(y[:i]+y[1:i+1])*.5)))


def spectral_peaks(freq, frf, band, min_separation, count):
    """Dominant singular-value peaks, independent of sensor order and global phase."""
    h = np.asarray(frf)
    f = np.asarray(freq,float)
    if (h.ndim!=3 or f.shape!=(len(h),) or len(f)<3 or not np.isfinite(h).all() or
            not np.isfinite(f).all() or np.any(np.diff(f)<=0) or not 0<=band[0]<band[1]
            or not min_separation>0 or type(count)!=int or count<1):
        raise ValueError("Invalid frequency axis or FRF matrix")
    s = np.linalg.svd(h,compute_uv=False)[:,0]
    candidates = find_peaks(s)[0]
    indices = []
    for i in candidates[np.argsort(-s[candidates])]:
        if band[0]<=f[i]<=band[1] and all(abs(f[j]-f[i])>=min_separation for j in indices):
            indices.append(i)
        if len(indices)==count:
            break
    if len(indices)<count:
        raise ValueError("Insufficient isolated peaks")
    return f[sorted(indices)]


def block_life(ranges, counts, anchor_range, anchor_cycles, exponent):
    """Single-slope diagnostic using full ranges in MPa. No sequence or mean stress correction."""
    r,n = np.asarray(ranges,float), np.asarray(counts,float)
    if (r.ndim!=1 or r.shape!=n.shape or not r.size or not np.isfinite([r,n]).all()
            or np.any(r<=0) or np.any(n<0) or n.sum()<=0 or not np.isfinite([anchor_range,anchor_cycles,exponent]).all()
            or min(anchor_range,anchor_cycles,exponent)<=0):
        raise ValueError("Invalid stress-range spectrum or curve")
    damage = n @ ((r/anchor_range)**exponent) / anchor_cycles
    if not np.isfinite(damage) or damage<=0:
        raise ValueError("Invalid block damage")
    return float(n.sum()/damage)


def impact(time, velocity, contact, external, mass, limit):
    t,v,c,e = _series(time,velocity,contact,external)
    if (not np.isfinite([mass,limit]).all() or mass<=0 or limit<0 or (np.diff(t)<=0).any()
            or not np.any(c) or np.any(c<0)):
        raise ValueError("Invalid contact history or clock")
    dt = np.diff(t)
    f = c+e
    impulse = .5*(f[:-1]+f[1:])*dt
    work = .5*(f[:-1]*v[:-1]+f[1:]*v[1:])*dt
    error = np.max(np.abs(np.cumsum(impulse)-mass*(v[1:]-v[0])))
    energy = np.max(np.abs(np.cumsum(work)-.5*mass*(v[1:]**2-v[0]**2)))
    if error > limit or energy > limit*max(abs(v)):
        raise ValueError("Momentum or energy inconsistency")
    return dict(first_positive_s=float(t[np.flatnonzero(c)[0]]),impulse_Ns=float(impulse.sum()),
                momentum_error_Ns=float(error),work_error_J=float(energy))


def mesh_change(sizes, readings, absolute_floor, tolerance):
    h,v = _series(sizes,readings)
    if not (np.all(h>0) and np.all(np.diff(h)<0) and np.isfinite([absolute_floor,tolerance]).all()
            and absolute_floor>0 and tolerance>=0):
        raise ValueError("Refine one dimension at a time, coarse to fine")
    changes = abs(np.diff(v))/np.maximum(abs(v[1:]),absolute_floor)
    return dict(changes=changes.tolist(),stable=bool(max(changes[-2:])<=tolerance))
