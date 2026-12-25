#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Boundary-layer math: y+ / first-cell-height calculator and layer thicknesses.

snappyHexMesh supports two Foundation-v13 shrink algorithms; both are exposed
axis. FoamMesh exposes both (the dict writer emits the chosen one).
"""
from __future__ import annotations

import math
from enum import Enum


class ShrinkAlgorithm(str, Enum):
    # Only the medial-axis mover is registered as an
    # externalDisplacementMeshMover in OpenFOAM Foundation 13.
    MEDIAL_AXIS = 'displacementMedialAxis'


#: The thicknesses each thickness model of a layer group reads, by their field
#: names; the least thickness is read with every one. The form shows these
#: (DP-596), and a scale of the model moves and names these (DP-8135).
THICKNESSES_READ = {
    'firstAndOverall': ('first_layer_thickness', 'thickness'),
    'firstAndExpansion': ('first_layer_thickness',),
    'finalAndOverall': ('final_layer_thickness', 'thickness'),
    'finalAndExpansion': ('final_layer_thickness',),
    'overallAndExpansion': ('thickness',),
    'firstAndRelativeFinal': ('first_layer_thickness',
                              'final_layer_thickness'),
}


def _plain(field: str) -> str:
    return field.replace('_', '').lower()


def thickness_is_read(field: str, model) -> bool:
    """Whether snappyHexMesh is given this thickness of a layer group."""
    read = THICKNESSES_READ.get(str(getattr(model, 'value', model)))
    return (read is None or _plain(field) == 'minthickness'
            or _plain(field) in map(_plain, read))


def thickness_is_share(field: str, model, relative) -> bool:
    """Whether a thickness of a layer group is a share of the wall cell.

    Otherwise it is a length in metres. *relative* is the group's Relative
    sizes. "First and relative final" reads its first layer in metres and its
    last one as a share whatever that says (DP-7572, DP-8120).
    """
    if getattr(model, 'value', model) == 'firstAndRelativeFinal':
        name = _plain(field)
        if name == 'firstlayerthickness':
            return False
        if name == 'finallayerthickness':
            return True
    return relative not in (False, 'false', 0)


#: The thicknesses of a layer group, by their stored names and as the form
#: names them, in its order.
THICKNESS_NAMES = {
    'firstLayerThickness': 'First layer thickness',
    'finalLayerThickness': 'Final layer thickness',
    'thickness': 'Thickness',
    'minThickness': 'Min thickness',
}


def in_the_other_kind(value: float, to_share: bool, cell: float) -> float:
    """A share of the wall cell *cell* as a length, or the reverse.

    DP-8186. The number keeps what it stands for when Relative sizes or the
    thickness model makes the other kind of it. DP-8323: a share is the
    shortest that gives this length, so 0.5 is 0.5 again, not 0.499999998.
    """
    def length(share: float) -> float:
        return float(f'{share * cell:.9g}')

    if not to_share:
        return length(value)
    return next((share for share in (
        float(f'{value / cell:.{digits}g}') for digits in range(1, 13))
        if share and length(share) == float(f'{value:.9g}')),
        float(f'{value / cell:.9g}'))


def first_cell_height(velocity: float, length: float, nu: float,
                      target_yplus: float, rho: float = 1.0) -> float:
    """Estimate the wall-adjacent cell height for a target y+.

    Flat-plate turbulent correlation:  Cf = 0.026 / Re^(1/7),
    tau_w = Cf * 1/2 * rho * U^2,  u_tau = sqrt(tau_w/rho),  y = y+ * nu / u_tau.
    nu is kinematic viscosity (m^2/s). Returns wall distance to the cell centre;
    first-layer height ~ 2*y.
    """
    if min(velocity, length, nu, target_yplus, rho) <= 0:
        raise ValueError('all inputs must be positive')
    Re = velocity * length / nu
    Cf = 0.026 / Re ** (1.0 / 7.0)
    tau_w = Cf * 0.5 * rho * velocity ** 2
    u_tau = math.sqrt(tau_w / rho)
    return target_yplus * nu / u_tau


def yplus_from_height(y: float, velocity: float, length: float, nu: float,
                      rho: float = 1.0) -> float:
    """Inverse of :func:`first_cell_height` — y+ for a given wall distance."""
    if min(y, velocity, length, nu, rho) <= 0:
        raise ValueError('all inputs must be positive')
    Re = velocity * length / nu
    Cf = 0.026 / Re ** (1.0 / 7.0)
    tau_w = Cf * 0.5 * rho * velocity ** 2
    u_tau = math.sqrt(tau_w / rho)
    return y * u_tau / nu


def total_thickness(first: float, ratio: float, n: int) -> float:
    """Total stack thickness of *n* geometric layers (first layer + ratio)."""
    if n <= 0:
        return 0.0
    if abs(ratio - 1.0) < 1e-12:
        return first * n
    return first * (ratio ** n - 1.0) / (ratio - 1.0)


def final_layer_thickness(first: float, ratio: float, n: int) -> float:
    return first * ratio ** (n - 1) if n > 0 else 0.0


def expansion_for_first_and_overall(first: float, overall: float, n: int,
                                    tol: float = 1e-9, max_iter: int = 200) -> float:
    """Solve the expansion ratio so *n* layers starting at *first* sum to *overall*.

    Bisection on total_thickness(first, ratio, n) == overall.
    """
    if n <= 0 or first <= 0 or overall <= 0:
        raise ValueError('first, overall must be > 0 and n > 0')
    if abs(overall - first * n) < tol:
        return 1.0
    # DP-8885. The end of the bracket was the answer where none lies inside,
    # and a stack of another thickness was written for the one asked for.
    if n == 1:
        raise ValueError(
            'one layer requires first thickness equal overall thickness')
    least, most = (total_thickness(first, ratio, n) for ratio in (0.1, 10.0))
    if not least <= overall <= most:
        raise ValueError(
            f'{n} layers from a first thickness of {first:g} cannot add up '
            f'to an overall thickness of {overall:g}: they reach '
            f'{least:.3g} to {most:.3g}, with an expansion ratio of 0.1 to '
            '10')
    lo, hi = (1.0, 10.0) if overall > first * n else (0.1, 1.0)
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        t = total_thickness(first, mid, n)
        if abs(t - overall) < tol:
            return mid
        if t < overall:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)
