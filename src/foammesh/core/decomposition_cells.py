"""The decomposition cells box, checked for the page that holds it.

A view reads OpenFOAM's rules through the core (DP-9418).
"""
from foammesh.openfoam.decomposition import cells_clause

__all__ = ['cells_clause']
