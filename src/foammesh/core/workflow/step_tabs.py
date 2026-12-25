"""The tab each engine task is on, and what a sentence calls it.

DP-8092. The outline decided this for the window alone, so a sentence made
in the core named the task: "Describe geometry is locked", where no tab has
that name. The map is here, for the window and for the core.
"""
from __future__ import annotations

#: Tasks whose settings are hosted on another row's page, so they get no outline
#: row of their own. The task still exists, still has prerequisites and still
#: has to be settled -- it is settled from the page that hosts it.
#: Plan 54 W2: `gmsh.geometry` (the old `Edit geometry` row) is hosted too.
HOSTED_TASKS = frozenset({'gmsh.describe_geometry', 'gmsh.geometry'})

#: Plan 32 §4.2/§4.3. One outline row, in order, settles these tasks.
#:
#: The first entry is the row's own task -- the one whose page the row shows
#: and whose id the row's token carries -- and the rest are substeps that go
#: behind the same press. A task that appears as a substep gets no row of its
#: own: readiness, fidelity, resolution and summary ask the user nothing, they
#: read what the step above them produced and write a report, and listing them
#: as steps made a workflow of eight decisions read as thirteen.
#:
#: Written out rather than inferred. "Every task between this row and the next
#: visible one" would swallow a task added later into whichever row happened to
#: precede it with nobody deciding that, and the gap between two rows is not a
#: fact about anything: `common.export` is order 80 on snappy and order 110 on
#: Gmsh. The map is the decision; `test_every_task_belongs_to_exactly_one_row`
#: is the check that no descriptor task is missing from it.
ROW_TASKS: dict[str, dict[str, tuple[str, ...]]] = {
    'snappy': {
        'snappy.domain_regions': ('snappy.domain_regions',
                                  'common.reference_readiness'),
        'snappy.base_grid': ('snappy.base_grid',),
        # Plan 50 IP25 (D1, D2; DP-6380). One row, `Refinement`: the feature
        # angle, the refinement tables and the snap settings answer one
        # question -- how the background grid becomes a body-fitted mesh --
        # and the decisions are all on the first two. The press extracts the
        # features, castellates, snaps and measures the snap, in that order.
        'snappy.surface_features': ('snappy.surface_features',
                                    'snappy.castellation', 'snappy.snap',
                                    'snappy.fidelity_snap'),
        'snappy.layers': ('snappy.layers',),
        'snappy.qa': ('snappy.qa', 'common.fidelity',
                      'common.resolution', 'common.summary'),
        'common.export': ('common.export',),
    },
    # Plan 41 GN18 (section 4.1), Plan 54 W2. The seven rows of the Gmsh
    # route, in the order they are walked: Sizing, Structure, Layers,
    # Periodic, Generate, Quality, Export. Sizing is one row for the three
    # tasks that answer how fine the mesh is and where. Periodic is a
    # conditional row (`CONDITIONAL_ROWS`, Plan 54 W3).
    'gmsh': {
        'gmsh.global_sizing': ('gmsh.global_sizing',
                               'common.reference_readiness',
                               'gmsh.size_fields', 'gmsh.curve_controls'),
        'gmsh.volume_controls': ('gmsh.volume_controls',),
        'gmsh.boundary_layers': ('gmsh.boundary_layers',),
        'gmsh.periodic': ('gmsh.periodic',),
        'gmsh.compute': ('gmsh.compute', 'gmsh.fidelity_native',
                         'gmsh.publish'),
        'gmsh.qa': ('gmsh.qa', 'common.fidelity',
                    'common.resolution', 'common.summary'),
        'common.export': ('common.export',),
    },
}

#: DP-8640. The tasks whose settings are drawn on the page of another step,
#: and that step: such a page has one lock and one Unlock for all it draws.
#: (The Refinement page of snappyHexMesh is not here: its parts each lock with
#: a task of their own.)
PAGE_STEPS: dict[str, dict[str, str]] = {
    'gmsh': {
        'gmsh.describe_geometry': 'setup.preparation',
        'gmsh.size_fields': 'gmsh.global_sizing',
        'gmsh.curve_controls': 'gmsh.global_sizing',
    },
}

#: DP-8992. The tab and the button that run a check, by its task: a check that
#: a run makes behind its own press is made again by that press. Every other
#: check is one of Quality. The captions are the button's own
#: (``PROCEED_LABELS`` of the window).
_CHECKED_BY = {
    'snappy.fidelity_snap': ('Refinement', 'Refine & Proceed'),
    'gmsh.fidelity_native': ('Generate', 'Generate & Proceed'),
}


def checked_by(task_id: str) -> tuple[str, str]:
    """``(tab, button)`` of the check ``task_id``."""
    return _CHECKED_BY.get(str(task_id), ('Quality', 'Check & Proceed'))


#: Plan 40 UXB4 (#12, #13). What a sentence calls a task that is hosted on
#: another row and has none of its own: the row that hosts it. Plan 54 W2:
#: the Gmsh import and healing values live on Preparation, whose press
#: settles both hosted tasks.
HOSTED_ROW_TITLE = 'Preparation'

#: What is edited on the Geometry tab, whichever task made use of it.
_GEOMETRY_TAB = 'Geometry'
#: The built model's own files are named in words: "geometry (<step>)",
#: "patch names" (``geometry_build.refuse_while_meshed``).
_GEOMETRY_PATHS = frozenset({'geometry', 'region', 'surfaceRelations',
                             'interfacePairs', 'patch names'})
_FARFIELD = 'gmsh/farfield'


def tab_title(descriptor, task_id: str, paths=()) -> str:
    """The tab a sentence names for ``task_id``.

    A task behind another row's press is on that row. A task with no row is
    asked on Preparation; when only the geometry itself is spoken of
    (``paths``, the storage paths of the settings), it is on Geometry.
    """
    if task_id in HOSTED_TASKS:
        paths = [str(path).strip('/') for path in paths or ()]
        if paths and all(path.split('/')[0].split(' (')[0] in _GEOMETRY_PATHS
                         or path == _FARFIELD
                         or path.startswith(_FARFIELD + '/')
                         for path in paths):
            return _GEOMETRY_TAB
        return HOSTED_ROW_TITLE
    rows = ROW_TASKS.get(getattr(descriptor, 'engine_id', '')) or {}
    row = next((row for row, entry in rows.items() if task_id in entry),
               task_id)
    try:
        return str(descriptor.task(row).title)
    except (KeyError, LookupError, ValueError):
        return str(descriptor.task(task_id).title)


def blocker_names(descriptor, task_id: str, blocking) -> str:
    """The tabs *task_id* waits on. A part of its own tab keeps its title:
    "Quality waits on Quality" says nothing."""
    here = tab_title(descriptor, task_id)
    names = []
    for parent in blocking:
        name = tab_title(descriptor, parent)
        names.append(str(descriptor.task(parent).title)
                     if name == here else name)
    return ', '.join(dict.fromkeys(names))
