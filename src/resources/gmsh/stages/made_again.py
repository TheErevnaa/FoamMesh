"""A volume Gmsh refuses because its surface mesh crosses itself (DP-8586).

"PLC Error:  A segment and a facet intersect at point" is all Gmsh says of it.
MEASURED (4.15.2, a box with a hole, read from an STL, with quadrangles):
about one such mesh in a hundred cannot be filled, and it is no chance. The
same STL at the same size was refused in each of 8 passes, and with
``Mesh.RandomFactor`` from 1e-7 to 1e-2. With cells 1, 2, 5 or 10 % smaller it
was filled each time. Gmsh makes the surfaces of an STL again in every volume
pass, so that is what is done, at the sizes of :data:`FINER`.

Most such surfaces have inverted elements after the surface pass already, and
get rounder patches before a volume is tried (DP-7964, DP-8002). This is for
those that are clean then and cross in the mesh the volume pass makes.

Surfaces that a volume pass leaves as they are give the same answer again, and
layers have their own way out (thinner ones): neither is tried again.
"""
from __future__ import annotations

from . import after_failure

#: Gmsh multiplies every size by it, whatever the size comes from.
SIZE = 'Mesh.MeshSizeFactor'
#: The sizes of the second and the third try, as shares of those asked for.
FINER = (.98, .95)
AGAIN = ('the volume mesher refused the surface mesh, because it crosses '
         'itself; the surfaces are meshed again, a little finer')
DONE = ('the volume mesher refused the first surface mesh, because it crossed '
        'itself, so the surfaces were meshed again with cells {} % smaller')


class Crossed(RuntimeError):
    """The refusal in words; ``__cause__`` is what Gmsh said."""


def refused(error) -> bool:
    text = str(error).lower()
    return 'plc error' in text and 'intersect' in text


def overlapping(error) -> bool:
    """"Invalid boundary mesh (overlapping facets) on surface 8 surface 8":
    MEASURED, the other thing Gmsh says of such a surface."""
    text = str(error).lower()
    return 'overlapping facets' in text or 'invalid boundary mesh' in text


def volume(gmsh, make, volumes, run=None) -> str | None:
    """*make()* the *volumes*; what to say when it took more than once."""
    try:
        make()
        return None
    except Exception as error:                               # noqa: BLE001
        if not (refused(error) or overlapping(error)) \
                or getattr(run, 'layer_columns', None):
            raise
        first = error
    from round_patches import remeshed_facets
    quiet = getattr(gmsh, '_t', gmsh)           # no line of a script
    if not remeshed_facets(quiet):
        if overlapping(first):
            raise first             # it names the two surfaces
        raise Crossed(words(quiet, volumes, run)) from first
    get, put = quiet.option.getNumber, quiet.option.setNumber
    held = get(SIZE)
    try:
        for share in FINER:
            after_failure.release(quiet)
            quiet.model.mesh.reclassifyNodes()
            quiet.model.mesh.clear(volumes)
            quiet.logger.write(AGAIN, 'warning')
            put(SIZE, held * share)
            try:
                make()
                return DONE.format(round(100 - 100 * share))
            except Exception as error:                       # noqa: BLE001
                if not (refused(error) or overlapping(error)):
                    raise
    finally:
        try:
            put(SIZE, held)
        except Exception:                                    # noqa: BLE001
            pass                # a session that ended has its own reason
    raise Crossed(words(quiet, volumes, run, 1 + len(FINER))) from first


def words(gmsh, volumes, run=None, tries=1) -> str:
    """Which body it was, and what to do."""
    model, name = gmsh.model, getattr(run, 'body_words', None)
    empty = [tag for dim, tag in volumes
             if not len(model.mesh.getElementTypes(dim, tag))]
    names = []
    for tag in empty or [tag for _dim, tag in volumes]:
        try:
            said = name(tag)
        except Exception:                                    # noqa: BLE001
            said = f'volume {tag}'
        if said not in names:
            names.append(said)
    bodies = ', '.join(names[:3]) + (
        f' and {len(names) - 3} more' if len(names) > 3 else '')
    often = f' in each of {tries} tries' if tries > 1 else ''
    quads = any(model.mesh.getElementProperties(kind)[3] == 4
                for kind in model.mesh.getElementTypes(2))
    return (f'{bodies or "the volume"} could not be filled: the surface mesh '
            f'round it crosses itself{often}. Use smaller cells on its '
            'surface, most of all where two walls are close together or a '
            'wall is curved'
            + (', or mesh the surface with triangles in place of '
               'quadrangles.' if quads else '.'))
