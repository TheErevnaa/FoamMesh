# SPDX-License-Identifier: GPL-3.0-or-later
"""Growing the boundary layer from thousands of surfaces (DP-9401).

Gmsh's own kernel looks through the whole model for equal entities after each
surface it extrudes. MEASURED (4.15.2, plates of 400 and 1,600 surfaces): the
one call took 1.8 s and 47 s, and 5,599 surfaces take some 15 minutes without
a line in the log. Looked through once, after the call, the 1,600 took 0.3 s
and gave the same surfaces and volumes under the same numbers.
"""
from __future__ import annotations

COHERENCE = 'Geometry.AutoCoherence'
#: Up to this many surfaces the call takes no second, and stays as it was: the
#: points and curves get other numbers when equal ones are merged at the end.
MANY = 200


def extrude_once(gmsh, arguments):
    """``(what extrudeBoundaryLayer returned, equal entities merged after)``.

    Sides two columns share are returned under both their numbers where the
    second value is true: see :func:`with_shared_sides`.
    """
    geo = gmsh.model.geo
    # Off or 2 is the person's own choice in the native options.
    if len(arguments[0]) <= MANY or gmsh.option.getNumber(COHERENCE) != 1:
        return list(geo.extrudeBoundaryLayer(*arguments)), False
    gmsh.option.setNumber(COHERENCE, 0)
    try:
        produced = list(geo.extrudeBoundaryLayer(*arguments))
        geo.removeAllDuplicates()
    finally:
        gmsh.option.setNumber(COHERENCE, 1)
    return produced, True


def with_shared_sides(gmsh, extruded):
    """*extruded* with each side that was merged away under the number kept.

    Reads the synchronized model. The sides of a column stand behind its
    volume; the top stands before it.
    """
    there = {tag for _dim, tag in gmsh.model.getEntities(2)}
    result, column, kept = list(extruded), None, []
    for index, (dim, tag) in enumerate(extruded):
        ahead = extruded[index + 1][0] if index + 1 < len(extruded) else 2
        if dim == 3:
            column = tag
            sides = gmsh.model.getBoundary([(3, column)], oriented=False)
            end = next((later for later in range(index + 1, len(extruded))
                        if extruded[later][0] == 3), len(extruded) + 1) - 1
            known = {abs(int(item[1])) for item in extruded[index - 1:end]}
            kept = sorted(abs(int(side)) for _dim, side in sides
                          if abs(int(side)) not in known)
        elif (dim == 2 and ahead != 3 and column is not None
                and abs(int(tag)) not in there and kept):
            # The wall itself is one of those left, and has the lowest number.
            result[index] = (dim, kept.pop())
    return result
