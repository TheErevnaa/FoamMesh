"""Plan 40 UXD8 (section 4.6 item 4): the physics presets.

A preset is a named set of field values for one kind of problem. Choosing it
fills only the fields still at their registry default (the user has not touched
them) and lists what it filled; a field the user changed is left alone and is
listed as kept. "A derived value never overwrites a typed one" (Plan 40 §1).

This module is pure: it decides, the caller writes the patch. Apply preset
and the making of a case (DP-7645) both ask ``plan_for_case``.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from pathlib import Path

from foammesh.core.quantities import count_text

_BL = 'gmsh.boundary_layers.'
_FF = 'gmsh.describe_geometry.'
_CA = 'meshing.castellation.'
_SN = 'meshing.snap.'
_LA = 'meshing.layers.'
#: How the ids begin that a project of the one mesher does not use. The outer
#: domain (``_FF``) is no such setting: both meshers build it from the one
#: record of the Geometry step (DP-8959).
SNAPPY_LEAVES_OUT, GMSH_LEAVES_OUT = _BL, 'meshing.'


@dataclass(frozen=True)
class Preset:
    key: str
    title: str
    summary: str
    values: tuple  # ((field id, value), ...)


PRESETS: dict[str, Preset] = {p.key: p for p in (
    Preset(
        'internal_flow', 'Internal flow',
        'Pipes, ducts and manifolds: wall layers on, three cells between '
        'refinement levels, no far field.',
        ((_BL + 'enabled', True), (_BL + 'layer_count', 4),
         (_BL + 'ratio', 1.25), (_FF + 'enabled', False),
         (_CA + 'cells_between_levels', 3), (_LA + 'n_smooth_normals', 5))),
    Preset(
        'external_aero', 'External aerodynamics',
        'A body in open air: a box far field three diagonals out, five '
        'wall layers, four cells between levels so the wake is resolved.',
        ((_FF + 'enabled', True), (_FF + 'shape', 'box'),
         (_FF + 'padding', 3.0),
         (_BL + 'enabled', True), (_BL + 'layer_count', 5),
         (_BL + 'ratio', 1.2),
         (_CA + 'cells_between_levels', 4), (_CA + 'resolve_feature_angle', 45),
         (_LA + 'feature_angle', 70))),
    Preset(
        'heat_exchanger', 'Heat exchanger / multi-region',
        'Fluid and solid regions that share walls: snap features across '
        'regions, thin wall layers, four cells between levels.',
        ((_SN + 'multi_region_feature_snap', True),
         (_BL + 'enabled', True), (_BL + 'layer_count', 3),
         (_BL + 'ratio', 1.3), (_CA + 'cells_between_levels', 4),
         (_CA + 'resolve_feature_angle', 20))),
    Preset(
        'rotating_zone', 'Rotating zone',
        'A rotor or impeller in a cell zone: snap across the zone '
        'interface, four cells between levels, sharper feature angle.',
        ((_SN + 'multi_region_feature_snap', True),
         (_CA + 'cells_between_levels', 4),
         (_CA + 'resolve_feature_angle', 25),
         (_BL + 'enabled', True), (_BL + 'layer_count', 3),
         (_BL + 'ratio', 1.25))),
)}


@dataclass(frozen=True)
class PresetPlan:
    key: str
    #: field id -> value the preset will write (untouched fields only)
    fill: dict = field(default_factory=dict)
    #: field id -> (value the user has, value the preset would have set)
    kept: dict = field(default_factory=dict)
    #: field ids already at the preset's value; nothing to write
    already: tuple = ()
    #: field id -> the locked step that holds it; not written (DP-8959)
    left: dict = field(default_factory=dict)
    #: how the ids begin that this plan leaves to the other mesher
    other: str = ''
    #: the model's own fluid volumes, which leave the outer domain off
    own_fluid: tuple = ()

    def for_mesher(self, other: str) -> 'PresetPlan':
        """The plan without the fields that begin with *other*: those of the
        mesher the project does not use (DP-8959). Making a project fills
        them all."""
        def used(rows):
            return {fid: row for fid, row in rows.items()
                    if not (other and fid.startswith(other))}
        return replace(self, fill=used(self.fill), kept=used(self.kept),
                       other=other)

    def past_locks(self, held: dict) -> 'PresetPlan':
        """The plan without what a locked step holds, ``{field id: step}``.
        One such field refused all the others with it (DP-8959)."""
        left = {fid: held[fid] for fid in self.fill if held.get(fid)}
        return replace(self, left=left, fill={
            fid: value for fid, value in self.fill.items() if fid not in left})

    def summary(self, label=None) -> str:
        """The list shown after applying: what was filled, what was kept, and
        what a locked step kept the preset from setting."""
        title, fill, kept = PRESETS[self.key].title, self.fill, self.kept
        name, said = _said(label)
        lines = [f'{title}: filled {count_text(len(fill), "field")}.']
        lines += [f'  set {name(fid)} = {said(value)}'
                  for fid, value in fill.items()]
        if kept:
            lines.append(f'Kept {len(kept)} you changed:')
            lines += [f'  {name(fid)} = {said(have)} (preset: {said(want)})'
                      for fid, (have, want) in kept.items()]
        if self.own_fluid and not (self.other and _FF.startswith(self.other)):
            from foammesh.core.mesh import fluid_domain
            lines.append(fluid_domain.not_switched_on(self.own_fluid))
        lines += self._left_out(label)
        if self.other == SNAPPY_LEAVES_OUT:
            lines += self._unset_on_snappy()
        return '\n'.join(lines)

    def _left_out(self, label=None) -> list[str]:
        """What was not set because its step is locked, one line per step."""
        values, lines = dict(PRESETS[self.key].values), []
        name, said = _said(label)
        for step in dict.fromkeys(self.left.values()):
            held = [fid for fid, name in self.left.items() if name == step]
            others = [f'{name(fid)} = {said(values[fid])}' for fid in held
                      if not fid.startswith(_FF)]
            if len(others) < len(held):
                lines.append(
                    'The outer domain was not set, because the '
                    f'{step} step is locked. The preset wants a '
                    f'{values[_FF + "shape"]} with a padding of '
                    f'{values[_FF + "padding"]:g} × the model diagonal: '
                    f'unlock the {step} step and set it there.')
            if others:
                lines.append(
                    f'Not set, because the {step} step is locked: '
                    f'{", ".join(others)}. Unlock the {step} step and set '
                    f'{"it" if len(others) == 1 else "them"} there.')
        return lines

    def _unset_on_snappy(self) -> list[str]:
        """What the preset sets with Gmsh alone, in one sentence."""
        layers = dict(PRESETS[self.key].values).get(f'{_BL}enabled')
        return ['Wall layers are not set by a preset with snappyHexMesh: '
                'set them on the Layers step.'] if layers else []


def _said(label):
    """How a setting and its value are written. DP-9435: with *label*, by
    their names on the pages and On or Off; without, by id."""
    if label is None:
        return str, str
    return label, lambda value: (('On' if value else 'Off')
                                 if isinstance(value, bool) else str(value))


#: DP-9351. What the presets of a case have filled in, kept with the case: a
#: value still at it was set by a preset, not by the person.
FILLED_RECORD = ('foammesh', 'preset-filled.json')


def read_filled(case_path) -> dict:
    try:
        record = json.loads(Path(case_path, *FILLED_RECORD).read_text(
            encoding='utf-8'))
    except (OSError, TypeError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def remember_filled(case_path, fill: dict) -> None:
    if not case_path or not fill:
        return
    path = Path(case_path, *FILLED_RECORD)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**read_filled(case_path), **fill}),
                        encoding='utf-8')
    except (OSError, TypeError, ValueError):
        pass                    # the next preset then keeps these values


def preset_titles() -> dict[str, str]:
    return {key: preset.title for key, preset in PRESETS.items()}


def same_as_default(value, default) -> bool:
    """Whether a value is the registry default (the shared "untouched" test)."""
    value = None if value == '' else value
    default = None if default == '' else default
    if default is None or value is None:
        return default is None and value is None
    if isinstance(default, bool) or isinstance(value, bool):
        return bool(value) == bool(default)
    try:
        return math.isclose(float(value), float(default),
                            rel_tol=1e-9, abs_tol=1e-15)
    except (TypeError, ValueError):
        return str(value) == str(default)


def plan_preset(key: str, current: dict, defaults: dict,
                filled: dict | None = None) -> PresetPlan:
    """Decide what ``key`` writes. ``current`` and ``defaults`` map field ids.

    A field is untouched when its current value equals its default. A field
    that already holds the preset's value is neither filled nor kept.
    """
    preset = PRESETS[key]
    fill: dict = {}
    kept: dict = {}
    already: list = []
    for field_id, want in preset.values:
        have = current.get(field_id)
        if same_as_default(have, want):
            already.append(field_id)
        elif (same_as_default(have, defaults.get(field_id))
              or field_id in (filled or {})
              and same_as_default(have, filled[field_id])):
            fill[field_id] = want
        else:
            kept[field_id] = (have, want)
    return PresetPlan(key, fill, kept, tuple(already))


def plan_for_case(key: str, read, default,
                  filled: dict | None = None,
                  own_fluid=()) -> PresetPlan:
    """:func:`plan_preset` for the case that *read* answers for.

    *read* takes the field ids and answers ``{field id: value}``; *default*
    takes one field id and answers its registry default. *own_fluid*: the
    fluid volumes of the model (DP-9457), beside which the outer domain is
    not switched on.
    """
    ids = tuple(field_id for field_id, _ in PRESETS[key].values)
    plan = plan_preset(key, read(ids),
                       {field_id: default(field_id) for field_id in ids},
                       filled)
    if not own_fluid or not plan.fill.get(_FF + 'enabled'):
        return plan
    return replace(plan, own_fluid=tuple(own_fluid), fill={
        fid: value for fid, value in plan.fill.items()
        if fid != _FF + 'enabled'})
