"""Shared, standalone Tri6 thermal test geometry."""
import csv
import io

import numpy as np


L, W = .4, .08
ORIGIN = np.array([.3, -1.2, .55])
BASIS = np.array([[.6, .8, 0.], [0., 0., 1.]])


def xyz(x, y):
    return (ORIGIN + np.array([x,y]) @ BASIS).tolist()


def csv_data(header, rows):
    stream = io.StringIO()
    w = csv.writer(stream)
    w.writerow(header.split(","))
    w.writerows(rows)
    return stream.getvalue().encode("ascii")


def strip(nx):
    ny = 2
    nodes, cells, by_pair = [], [], {}
    def node(i,j):
        key = (i,j)
        if key not in by_pair:
            by_pair[key] = 11+3*len(nodes)
            nodes.append([by_pair[key], *xyz(L*i/(2*nx), W*j/(2*ny))])
        return by_pair[key]
    for i in range(0,2*nx,2):
        for j in range(0,2*ny,2):
            a,b,c,d = (i,j),(i+2,j),(i+2,j+2),(i,j+2)
            for corners in ((a,b,c),(a,d,c)):  # opposite winding with shuffled midsides
                middle = [tuple((s+t)//2 for s,t in zip(corners[m],corners[n])) for m,n in ((2,0),(0,1),(1,2))]
                cells.append([7+5*len(cells), *(node(*v) for v in (*corners,*middle))])
    bounds = [{"id":name,"ends_m":[xyz(x,0),xyz(x,W)],"temperature_C":85.,
               "native_node_ids":sorted(n for (i,_),n in by_pair.items() if i==end)}
              for name,x,end in (("left",0,0),("right",L,2*nx))]
    req = dict(thickness_m=.011, conductivity_W_mK=1.6, density_kg_m3=25., specific_heat_J_kgK=4.,
               boundaries=bounds, initial_C=18., scheme="bdf2", step_s=.00625, steps=80,
               probes=[{"id":"plane_center","xyz_m":xyz(L/4,W/2),"sampling":"element_shape"}])
    return csv_data("id,x_m,y_m,z_m", reversed(nodes)), csv_data("id,n1,n2,n3,n4,n5,n6", reversed(cells)), req
