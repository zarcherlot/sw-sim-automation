"""Nodal basis on the reference Tri3 and straight-sided Tri6 triangle."""
import numpy as np


EDGES = np.array(((0, 1), (1, 2), (2, 0)))
GRAD_BARY = np.array(((-1., -1.), (1., 0.), (0., 1.)))


def shape(bary, slots):
    if slots == 3:
        return bary, GRAD_BARY
    i, j = EDGES.T
    values = np.r_[bary * (2 * bary - 1), 4 * bary[i] * bary[j]]
    deriv = np.vstack(((4 * bary[:, None] - 1) * GRAD_BARY,
                       4 * (bary[i, None] * GRAD_BARY[j] + bary[j, None] * GRAD_BARY[i])))
    return values, deriv
