"""The faces of a CAD model too small for a mesh to follow (DP-8167).

MEASURED, Gmsh 4.15.2, on a 100 mm block with a step in its top face. With
layers, a step of 0.0001 mm ended in "Could not find extruded node (...) in
surface 83", 83 being a surface of the run that no page shows; one of
0.01 mm was refused by the volume mesher at every thickness of the layer.
Without layers, 0.0001 mm gave 21 cells inside out and 0.00005 mm a "PLC
Error", and with layers on two such blocks the volume pass did not end. Not
one of these named the face, which is known as soon as the model is read.
"""
from __future__ import annotations

import re

from .common import LayerPlanRefusal

from quantities import place_text

#: A face narrower than this share of the geometry is too small for any mesh:
#: 0.0001 mm on 200 mm fails without layers, 0.0005 mm is meshed.
SHARE_OF_GEOMETRY = 1e-6
#: The same as a share of the first layer: a step of 0.01 mm under a first
#: layer of 0.8 mm cannot be layered.
SHARE_OF_LAYER = 0.1
#: How many are named; the rest are counted.
NAMED = 3

_EXTRUDED_NODE = re.compile(
    r'Could not find extruded (?:node|vertex) \(([^()]*)\)( in surface \d+)?')


class ThinFacesStage:
    #: ``[{'patch', 'at', 'width', 'any'}]``, narrowest first; ``any`` when no
    #: mesh follows the face, whether it has layers or not.
    thin_faces: list = []
    #: ``(patch, bounding box)`` of every face, as the layers found them.
    face_boxes: list = []
    #: Set when the mesh passes start: what fails before is not of a face.
    meshing = False
    #: DP-8297. Set while the layers are built, before any mesh pass.
    layering = False

    def _first_layer(self) -> float:
        layers = (getattr(self, 'intent', None) or {}).get('layers') or {}
        heights = list(layers.get('cumulativeHeights') or ())
        return abs(float(heights[0])) if layers.get('enabled') and heights \
            else 0.0

    def find_thin_faces(self, surfaces) -> list:
        """Read the narrow faces off the CAD, before the layers change it.

        The width is twice the area over the length of the edges, which is
        the short side of a long strip. A model of triangles has none of
        this, and a model that cannot be read has no thin faces here.
        """
        self.face_boxes = [
            (self.surface_patch_name(tag)[0],
             self.gmsh.model.getBoundingBox(2, int(tag)))
            for tag in surfaces]
        occ = self.gmsh.model.occ
        known = {int(tag) for _dim, tag in occ.getEntities(2)}
        made = set(getattr(self, 'generated_names', None) or ())
        tags = [int(tag) for tag in surfaces if int(tag) in known]
        boxes = [self.gmsh.model.getBoundingBox(2, tag)
                 for tag in tags if tag not in made]
        if not boxes:
            return []
        size = sum((max(box[axis + 3] for box in boxes)
                    - min(box[axis] for box in boxes)) ** 2
                   for axis in range(3)) ** 0.5
        any_mesh = SHARE_OF_GEOMETRY * size
        narrow = max(any_mesh, SHARE_OF_LAYER * self._first_layer())
        found, lengths = [], {}
        for tag in tags:
            around = 0.0
            for _dim, curve in self.gmsh.model.getBoundary(
                    [(2, tag)], combined=False, oriented=False):
                if curve not in lengths:
                    lengths[curve] = float(occ.getMass(1, curve))
                around += lengths[curve]
            if around <= 0.0:
                continue
            area = float(occ.getMass(2, tag))
            centre = occ.getCenterOfMass(2, tag)
            width = 2.0 * area / around
            if area <= 0.0:
                # MEASURED: OpenCASCADE reads a strip of 0.00005 mm with its
                # two long edges only, no area and its centre at the origin.
                width = 0.0
                box = self.gmsh.model.getBoundingBox(2, tag)
                centre = [(box[axis] + box[axis + 3]) / 2
                          for axis in range(3)]
            if width < narrow:
                found.append({
                    'patch': self.surface_patch_name(tag)[0],
                    'at': [float(value) for value in centre],
                    'width': width, 'any': width < any_mesh})
        return sorted(found, key=lambda face: face['width'])

    def note_thin_faces(self, surfaces) -> None:
        """Say them before the mesh is made: Gmsh may never end on one."""
        try:
            self.thin_faces = self.find_thin_faces(surfaces)
        except Exception:                                # noqa: BLE001
            self.thin_faces = []           # a reading, never a refusal
        said = said_of(self)
        if said and said not in self.warnings:
            self.warnings.append(said)
            self.reporter.emit(
                'progress', 'mesh', 0.3,
                f'the mesh may fail, or never end: {said}',
                {'thinFaces': self.thin_faces, 'said': said})


def thin_faces_text(faces, layered) -> str:
    """Which faces are too small, by how much, and what to do; ``''``.

    *layered*: the height of the first layer, 0 without layers.
    """
    if not faces:
        return ''
    more = len(faces) - NAMED
    named = [f"{face['patch']} at {place_text(face['at'])} is "
             + (f"only {face['width']:.3g} m wide" if face['width'] > 0.0
                else 'less than 1e-07 m wide') for face in faces[:NAMED]]
    if more > 0:
        named.append(f'{more:,} more {"is" if more == 1 else "are"} as small')
    listed = (named[0] if len(named) == 1
              else ', '.join(named[:-1]) + ' and ' + named[-1])
    one = len(faces) == 1
    if any(face['any'] for face in faces):
        why = 'too small for a mesh to follow'
        cure = (' Take ' + ('it' if one else 'them') + ' away with "Remove '
                'faces too small to mesh" on Preparation, at a tolerance '
                'larger than that width')
    else:
        # DP-9153. Small only beside the layer: the layer is what to change,
        # and taking faces away could take the whole model.
        why = f'a small part of the first boundary layer of {layered:.3g} m'
        cure = (' Make the first layer thinner on Layers, or turn the '
                'boundary layers off')
    return f'{listed}, {why}.{cure}.'


def said_of(run) -> str:
    """What is said of the thin faces of *run*, ``''`` when it has none."""
    faces = getattr(run, 'thin_faces', None)
    return thin_faces_text(faces, run._first_layer()) if faces else ''


def overlap_words(run) -> str:
    """DP-8297. That bodies fill the same space, where layers were asked for.

    MEASURED on boxes that go into each other: layers cannot always be closed
    where one body crosses a wall of the other, and the failure named a
    thickness or a wall, never the bodies.
    """
    layers = (getattr(run, 'intent', None) or {}).get('layers') or {}
    pairs = getattr(run, 'shared_volumes', None) or {}
    if not pairs or not layers.get('enabled'):
        return ''
    said = sorted({' and '.join(run._body_label(one) for one in pair)
                   for pair in pairs})
    return ('; '.join(said) + ' fill the same space. Cut one body out of the '
            'other, or turn layers off.')


def _repaired_poles(run) -> str:
    """DP-9185. MEASURED (4.15.2): any repair of a CAD import, at the import
    or in the healing pass, takes the poles off a ball or the tip off a cone,
    and Gmsh then has no mesh for that face."""
    healing = (getattr(run, 'intent', None) or {}).get('healing') or {}
    on = [name for key, name in (
        ('sewFaces', 'Sew faces'), ('makeSolids', 'Make solids'),
        ('fixDegenerated', 'Fix degenerated'),
        ('fixSmallEdges', 'Fix small edges'),
        ('fixSmallFaces', 'Fix small faces')) if healing.get(key)]
    return (f'. A repair can take the poles off a ball or the tip off a cone, '
            f'which then cannot be meshed. Turn off {", ".join(on)} on '
            'Preparation') if on else ''


def failure_words(run, error, detail, first=None) -> str:
    """What :func:`_refused_words` says, and the bodies that overlap."""
    detail = _refused_words(run, error, detail, first)
    if 'Impossible to mesh periodic surface' in detail:
        detail += _repaired_poles(run)
    if run is None or not (getattr(run, 'meshing', False)
                           or getattr(run, 'layering', False)
                           or isinstance(error, LayerPlanRefusal)):
        return detail
    said = overlap_words(run)
    if not said or said in detail:
        return detail
    return detail.rstrip().rstrip('.') + '. ' + said


def _refused_words(run, error, detail, first=None) -> str:
    """*detail*, the text of *error*, with the face that caused it.

    Only of what the mesher refused: a plan of the layers or an import that
    was refused has said its own reason. *first* is the first attempt of the
    job, which had the layers as they were asked for: what is a small part of
    those is not always one of the thinner layers tried last.
    """
    if run is None or not getattr(run, 'meshing', False) \
            or isinstance(error, LayerPlanRefusal):
        return detail
    said = said_of(first) or said_of(run)
    missed = _EXTRUDED_NODE.search(detail)
    if missed and (said or missed.group(2)):
        return ('Gmsh could not grow the boundary layers: '
                + (said or lost_node_text(run, missed.group(1))))
    if not said or said in detail:
        return detail
    return detail.rstrip().rstrip('.') + '. ' + said


def lost_node_text(run, numbers) -> str:
    """Where two layers did not meet, when no face there is too small."""
    at = [float(value) for value in numbers.split(',')]
    return (f'at {place_text(at)}{nearest_patch(run, at)} the layers of two '
            'faces do not meet. Use a thinner first layer, or turn the '
            'boundary layers off there.')


def nearest_patch(run, at) -> str:
    """``, on face3,``: the face of the geometry nearest to *at*."""
    faces = getattr(run, 'face_boxes', None) or ()
    if not faces:
        return ''
    return ', beside %s,' % min(faces, key=lambda face: sum(
        max(face[1][axis] - at[axis], at[axis] - face[1][axis + 3], 0.0) ** 2
        for axis in range(3)))[0]
