"""Bodies that are a cell zone inside a region, and their interfaces.

DP-6678 (2) and (3). A rotating or a porous body is not a region of the mesh:
it is a cell zone inside the region around it (OpenFOAM 13's ``propeller``
tutorial: one region, a ``rotatingZone`` cell zone, and its sliding interface
a ``nonConformalCyclic`` pair inside that region). Nothing new is stored to
say so. It is read from what the case already holds:

* **the body** is a volume row whose Type is *Cell zone* (``cfdType``
  ``cellZone``) and which is no region of the mesh itself: on snappy no
  region of the Regions page is the body (by name, or by a region point
  inside it), on Gmsh its solid is not typed fluid or solid;
* **its interface** is a region interface (conformal or non-conformal)
  with that body on one side (``geometry:<volume key>``) and a region of the
  mesh, or ``surrounding``, on the other;
* **the form** is the interface's kind, the role its two surfaces hold:
  *non-conformal* is the split pair (a sliding interface), *conformal* leaves
  the faces internal with a face zone (enough for MRF, and what a porous
  body is).

So a person changes any of it with the controls there already are: the
volume's Type, the Regions page (snappy) or the solid's type (Gmsh), and the
role of the interface's surfaces. Every reader -- the two meshers, the
export, the hand-off -- asks this module, so they cannot disagree.
"""
from __future__ import annotations

from dataclasses import dataclass
import json

from foammesh.db import surface_intent as model

CELL_ZONE = 'cellZone'
ROTATING = 'rotating'
POROUS = 'porous'


@dataclass(frozen=True)
class ZoneInterface:
    """One interface between a cell-zone body and the region it lies in."""
    relation_key: str
    relation_id: str
    name: str
    #: ``regionInterfaceConformal`` or ``regionInterfaceNonConformal``.
    kind: str
    #: ``conformal`` (internal faces, a face zone) or ``nonConformal`` (the
    #: faces split into a pair of patches, coupled ``nonConformalCyclic``).
    form: str
    #: The body: its volume row key and that row's name.
    zone_volume: str
    zone_name: str
    #: Which side of the relation the body is: ``owner`` or ``neighbour``.
    zone_side: str
    #: Row keys of the body's side and of the region's side of the contact.
    zone_surface: str
    parent_surface: str
    #: The region the body lies in, ``''`` when the case names none (one
    #: region, or ``surrounding``).
    parent: str
    #: ``rotating`` or ``porous`` when the model that made the body said so.
    purpose: str = ''
    #: The body's own id (its volume row's ``regionUuid``), which the
    #: set-up data names it by.
    zone_uuid: str = ''

    @property
    def split(self) -> bool:
        return self.form == model.FORM_NON_CONFORMAL

    @property
    def shared(self) -> bool:
        """One surface is both sides of the contact (DP-6738)."""
        return bool(self.zone_surface
                    and self.zone_surface == self.parent_surface)


def _enum(value) -> str:
    return str(getattr(value, 'value', value) or '')


def _purposes(document) -> dict[str, str]:
    """``{body region uuid: rotating | porous}`` from the set-up data a
    FoamCAD load keeps (``setupData/document``)."""
    section = (document or {}).get('setupData')
    raw = section.get('document') if isinstance(section, dict) else None
    if not raw:
        return {}
    try:
        stored = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    found = {}
    for body in ((stored or {}).get('bodies') or {}).values():
        if not isinstance(body, dict):
            continue
        role = str(body.get('role') or '')
        token = str(body.get('regionUuid') or '')
        if token and role in (ROTATING, POROUS):
            found[token] = role
    return found


def body_purposes(document) -> dict[str, str]:
    """``{volume key: rotating | porous}`` of the bodies the case says are
    one: by the role the model gave the body, or because a rotating part of
    the set-up data (one added by hand too) names it."""
    from foammesh.core.import_export import setup_data

    document = document if isinstance(document, dict) else {}
    roles = _purposes(document)
    parts = [item for _key, section, item in setup_data.items(
        setup_data.read(document)) if section == setup_data.PARTS]
    turned = {str(part.get('regionUuid') or '') for part in parts} - {''}
    drawn = {str(part.get('bodyRow') or '') for part in parts
             if not part.get('regionUuid')} - {''}
    found = {}
    for key, row in (document.get('geometry') or {}).items():
        if not isinstance(row, dict) or _enum(row.get('gType')) != 'volume':
            continue
        body = _enum(row.get('regionUuid'))
        if body in turned or str(key) in drawn:
            found[str(key)] = ROTATING
        elif roles.get(body):
            found[str(key)] = roles[body]
    return found


def zone_bodies(document, case_path=None, *, bodies=None) -> dict[str, dict]:
    """``{volume key: row}`` of the bodies that are a cell zone in a region.

    *bodies* is :func:`foammesh.core.geometry.body_regions.body_regions` when
    the caller has it already.
    """
    document = document if isinstance(document, dict) else {}
    rows = {str(key): row
            for key, row in (document.get('geometry') or {}).items()
            if isinstance(row, dict)
            and _enum(row.get('gType')) == 'volume'
            and _enum(row.get('cfdType')) == CELL_ZONE}
    if not rows:
        return {}
    if bodies is None:
        from foammesh.core.geometry.body_regions import body_regions

        try:
            bodies = body_regions(document, case_path)
        except Exception:  # noqa: BLE001 - judged by name alone
            bodies = {}
    return {key: row for key, row in rows.items() if not bodies.get(key)}


def zone_interfaces(document, case_path=None, *,
                    bodies=None) -> list[ZoneInterface]:
    """Every valid interface between a cell-zone body and its region."""
    document = document if isinstance(document, dict) else {}
    relations = document.get('surfaceRelations')
    if not isinstance(relations, dict) or not relations:
        return []
    if bodies is None:
        from foammesh.core.geometry.body_regions import body_regions

        try:
            bodies = body_regions(document, case_path)
        except Exception:  # noqa: BLE001 - judged by name alone
            bodies = {}
    zones = zone_bodies(document, case_path, bodies=bodies)
    if not zones:
        return []
    from foammesh.core.geometry.body_regions import side_region

    purposes = body_purposes(document)
    found = []
    for key, relation in sorted(relations.items(),
                                key=lambda item: str(item[0])):
        if not isinstance(relation, dict):
            continue
        kind = model._text(relation.get('kind'))
        if kind not in (model.CONFORMAL, model.NON_CONFORMAL):
            continue
        if model._text(relation.get('state')) == model.UNRESOLVED:
            continue
        sides = {side: model._text(relation.get(f'{side}Region'))
                 for side in ('owner', 'neighbour')}
        held = {side: model.region_key(reference)
                for side, reference in sides.items()}
        on_zone = [side for side, volume in held.items()
                   if volume is not None and str(volume) in zones]
        if len(on_zone) != 1:
            continue
        zone_side = on_zone[0]
        other = 'neighbour' if zone_side == 'owner' else 'owner'
        volume = str(held[zone_side])
        row = zones[volume]
        parent = side_region(document, sides[other], bodies) or ''
        shared = model._flag(relation.get('sharedSurface'))
        zone_surface = model._text(relation.get(f'{zone_side}Surface'))
        parent_surface = (zone_surface if shared else
                          model._text(relation.get(f'{other}Surface')))
        found.append(ZoneInterface(
            relation_key=str(key),
            relation_id=model._text(relation.get('relationId')) or str(key),
            name=model._text(relation.get('name')) or str(key),
            kind=kind,
            # The one reading of a pair's form (shared with the periodic
            # pair's Form): a region interface's form is its kind.
            form=model.relation_form(relation) or model.FORM_CONFORMAL,
            zone_volume=volume, zone_name=model._text(row.get('name')),
            zone_side=zone_side, zone_surface=zone_surface,
            parent_surface=parent_surface, parent=parent,
            purpose=purposes.get(volume, ''),
            zone_uuid=model._text(row.get('regionUuid'))))
    return found


def zones_of_internal_faces(document, case_path=None, *,
                            bodies=None) -> dict[str, str]:
    """``{volume key: name}`` of the cell-zone bodies whose surfaces are
    internal faces, with no relation to name them by.

    DP-8034. That is how Geometry > Rotating or porous zone makes a porous
    body and one that turns with its cells (MRF).
    """
    if not has_zone_volume(document):
        return {}
    zones = zone_bodies(document, case_path, bodies=bodies)
    return {key: model._text(row.get('name')) for key, row in zones.items()
            if any(isinstance(surface, dict)
                   and _enum(surface.get('gType')) == 'surface'
                   and str(surface.get('volume')) == key
                   and model._text(surface.get('surfaceRole'))
                   in model.ZONE_FACE_ROLES
                   for surface in document['geometry'].values())}


def has_zone_volume(document) -> bool:
    """Does *document* hold a volume whose type is ``cellZone``? The cheap
    question that says whether anything here needs reading at all."""
    rows = document.get('geometry') if isinstance(document, dict) else None
    return any(
        isinstance(row, dict)
        and str(getattr(row.get('cfdType'), 'value', row.get('cfdType')))
        == 'cellZone'
        for row in (rows or {}).values())


def warm() -> None:
    """Load the modules the Export page's note of a cell-zone body reads
    with.

    The page reads its notes on the window's thread, and the first read
    paid these imports there (0.4 s measured with ``import vtk``, 0.09 s
    after). They are paid where a case is opened or a model is loaded
    instead, and only for a case that has such a body.
    """
    try:
        import foammesh.core.geometry.body_regions         # noqa: F401
        import foammesh.core.geometry.interface_split      # noqa: F401
        import foammesh.core.gmsh.execution                # noqa: F401
        import foammesh.core.gmsh.manifest                 # noqa: F401
        import foammesh.core.import_export.export_regions  # noqa: F401
        import foammesh.core.import_export.handoff         # noqa: F401
        import foammesh.core.import_export.jump_surfaces   # noqa: F401
        import foammesh.core.import_export.zone_split      # noqa: F401
        import foammesh.core.quality.asked_zones           # noqa: F401
        import foammesh.core.quality.zone_shape            # noqa: F401
        from vtkmodules.vtkCommonCore import vtkIdList     # noqa: F401
        from vtkmodules.vtkIOGeometry import vtkSTLReader  # noqa: F401
    except Exception:  # noqa: BLE001 - the first read then pays them
        pass


def su2_refusal(names, *, rotating: bool) -> tuple[str, str]:
    """Why an SU2 mesh cannot hold the cell zones *names*, and the remedy.

    Gmsh writes an SU2 file of one zone: its elements, its points and its
    boundary markers. An SU2 mesh has no cell zone inside a zone, so the
    body would reach SU2 as nothing at all. A rotating part in SU2 is a
    zone of its own in a multi-zone mesh (``NZONE``), joined to the rest by
    an interface marker pair; FoamMesh writes no multi-zone SU2 mesh. Said
    once here, for the pages and for the check before Gmsh runs.
    """
    names = [str(name) for name in names]
    listed = ', '.join(repr(name) for name in names)
    reason = ('SU2 is written by Gmsh as one zone with no cell zones, so the '
              'cell zone' + ('s ' if len(names) > 1 else ' ') + listed
              + ' would not reach it: ')
    if rotating:
        reason += ('a rotating part in SU2 is a zone of its own in a '
                   'multi-zone mesh, joined to the rest by an interface '
                   'marker pair, and FoamMesh writes no multi-zone SU2 mesh')
    else:
        reason += ('an SU2 mesh names its boundary markers and its zones, '
                   'and the cells of a body inside a zone have no name in '
                   'it')
    remedy = ('Export OpenFOAM, where the body is a cell zone inside its '
              'region.')
    return reason, remedy


def zone_interface_of(document, relation_key, case_path=None, *,
                      bodies=None) -> ZoneInterface | None:
    """The zone interface relation *relation_key* is, or ``None``."""
    for item in zone_interfaces(document, case_path, bodies=bodies):
        if item.relation_key == str(relation_key):
            return item
    return None
