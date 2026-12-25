"""What the session does with a poor surface mesh of imported triangles.

DP-8002. Gmsh can leave long thin triangles, or inverted elements, on the
patches it cuts an STL into, and the cells on them fail the OpenFOAM mesh
check. A run meshes such a surface again in rounder patches
(``resources/gmsh/round_patches.py``); so does
:meth:`.session_generate.GenerateController.run`, with the words and the rules
here. Other patches have other numbers, so a model on which something names
its entities by number keeps the ones it has, and the pass says so.
"""
from __future__ import annotations

import os

from foammesh.core.quantities import count_text, names_text
from foammesh.support import resource_module

TESSELLATED = ('.stl', '.obj', '.ply')
#: Logged calls that put something on numbered entities of the open model.
MODEL_EDITS = (
    'model.geo.', 'model.occ.', 'model.removeEntities',
    'model.addDiscreteEntity', 'model.mesh.embed',
    'model.mesh.setTransfinite', 'model.mesh.setRecombine',
    'model.mesh.setAlgorithm', 'model.mesh.setCompound',
    'model.mesh.setPeriodic', 'model.mesh.setSmoothing',
    'model.mesh.setReverse', 'model.mesh.setOutwardOrientation',
    'session.script', 'session.geo_lines', 'session.onelab_run',
    'session.coherence', 'session.build', 'session.create_topology',
    'session.create_geometry', 'session.reclassify', 'session.plugin_edit')
#: Logged calls that change the mesh a volume pass starts from.
MESH_EDITS = ('session.regularize', 'session.remove_elements',
              'session.delete_entity_mesh', 'session.reclassify_subset',
              'session.quad_layout', 'session.cvt_apply',
              'session.regenerate', 'session.remesh_surfaces')


def runtime_module():
    """``resources/gmsh/round_patches.py``, loaded once per process."""
    return resource_module.load('foammesh._round_patches',
                                'gmsh/round_patches.py')


def is_tessellated(paths) -> bool:
    return bool(paths) and all(
        str(path).lower().endswith(TESSELLATED) for path in paths)


def files(paths) -> tuple:
    """*paths* as they are now: a file prepared again is another surface."""
    def written(path):
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return 0
    return tuple((str(path), written(path)) for path in paths)


def rows_by_number(job, case_path) -> str:
    """The stored rows that name entities by number, or ``''``: a run is held
    to them as the session is."""
    from .execution import geometry_build_steps

    runtime = runtime_module()
    named = runtime.numbered_rows(
        dict(job or {}, geometry_build=geometry_build_steps(case_path)))
    return runtime.rows_text(named) if named else ''


def edits_by_number(entries, groups, volume: bool) -> str:
    """What was put on entities of the open model by hand, or ``''``.

    *entries* is the op log, *groups* the names of the physical groups not
    made from the patch names. A *volume* pass also starts from the edits of
    the surface mesh; a surface pass makes that mesh again.
    """
    found: dict = {}
    for entry in entries:
        op = str(entry.get('op') or '')
        kwargs = entry.get('kwargs') or {}
        if op == 'session.stage_import':
            found.clear()
        elif 'again' in entry:
            continue
        elif op == 'model.addPhysicalGroup':
            name = str(kwargs.get('name'))
            if name in groups:
                found[f'the physical group {name!r}'] = op
        elif op == 'mesh.generate':
            found = {name: made for name, made in found.items()
                     if made not in MESH_EDITS}
        elif op == 'model.mesh.clear' and not any(
                (*(entry.get('args') or ()), kwargs.get('dimTags'))):
            # DP-8326: the whole mesh was deleted, and they with it
            found = {name: made for name, made in found.items()
                     if made not in MESH_EDITS}
        elif volume and op in MESH_EDITS:
            found['the changes made to the surface mesh'] = op
        elif op.startswith(MODEL_EDITS) and op not in MESH_EDITS:
            found['the changes made to the model'] = op
    return runtime_module().rows_text(found) if found else ''


def faults_of(stage) -> dict:
    """The ``surface`` a pass answered with (``Session.generate``)."""
    for answer in reversed(getattr(stage, 'results', None) or ()):
        if isinstance(answer, dict) and 'surface' in answer:
            return dict(answer['surface'] or {})
    return {}


def poor_count(faults) -> int:
    return sum((faults.get('poor') or {}).values())


def problem(faults) -> str:
    """What is wrong with the surface mesh, as a clause."""
    invalid = sum((faults.get('invalid') or {}).values())
    what = (count_text(invalid, 'inverted element') if invalid else
            count_text(poor_count(faults),
                       'triangle far longer than it is wide',
                       'triangles far longer than they are wide'))
    return (f'the surface mesh has {what} on '
            + (names_text(faults.get('patches') or ()) or 'the import'))


def doubt(faults) -> str:
    """What to say beside a mesh made on *faults*, or ``''``."""
    if not faults:
        return ''
    return (f'{problem(faults)}, and the cells on it can fail the OpenFOAM '
            'mesh check, which this mesh has not had')


def remeshed_note(before, after) -> str:
    left = count_text(poor_count(after), 'such triangle')
    return (f'{problem(before)}, so the surface was meshed again in rounder '
            'patches' + (f'; {left} left' if poor_count(after) else ''))


def kept_note(faults, *, rows='', edits='', opened=False) -> str:
    """Why the surface was not meshed again, and what does it."""
    said = (f'{problem(faults)}, and the cells on it can fail the OpenFOAM '
            'mesh check. ')
    if rows:
        return said + (
            'It was not meshed again in rounder patches, because these name '
            'entities by their number, and other patches have other numbers: '
            f'{rows}. Take them out to have it done.')
    if edits:
        return said + (
            'It was not meshed again in rounder patches, because these are '
            'on entities of this model, and other patches have other numbers: '
            f'{edits}. Generate & Proceed starts from the geometry again and '
            'does it.')
    if opened:
        return said + (
            'A model opened or built here is meshed on the patches it has. '
            'Import the file on the Geometry step and use Generate & '
            'Proceed, which makes rounder patches where they are needed.')
    if faults.get('invalid'):
        return said + (
            'Rounder patches do not cure it. Generate & Proceed also tries '
            'smaller patches, and the imported triangles as they are.')
    return said + 'Rounder patches are no better.'


def stopped_text(note, faults) -> str:
    """The refusal of a volume pass, from its :func:`kept_note`."""
    return note + (
        ' The volume was not meshed: on such a surface the mesher can run '
        'without end.' if faults.get('invalid') else
        ' The volume was not meshed. Run it again to mesh it as it is.')
