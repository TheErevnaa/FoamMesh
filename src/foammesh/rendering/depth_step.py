#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""One step of depth for lines and faces in the same place (DP-8844).

A line on a face is drawn a fixed step nearer than the face, so that the two
do not flicker. The step is a share of the depth buffer, not a length: with
the camera inside a model the range starts a thousandth of its length away,
nearly all the depth is spent on the first few of it, and the same step was a
tenth of the model. Edges showed through the faces before them. The step of
all that is drawn is made smaller with the range, so it stays about a
hundredth of what the camera looks at.

A mapper that is changed is made ready again by VTK, so the step goes in tens
and is changed only where the camera goes in or out of a model.
"""
from __future__ import annotations

import math

from vtkmodules.vtkCommonCore import reference

#: Down to this near/far of the camera the step is as it was set.
FULL_STEP_FROM = 1e-2
#: Beyond this many units a shape is not moved by a step: it is put before
#: all others on purpose (`setup_item_actor`, `layer_stacks_panel`).
_ALWAYS_BEFORE = 1000.0

_HELD = '_fullDepthStep'


def share(camera, before: float = 1.0) -> float:
    """How much of its step a shape is moved by for *camera*: 1, a tenth, ...

    *before*: what it was. It grows again a little later than it shrank."""
    near, far = camera.GetClippingRange()
    if camera.GetParallelProjection() or not 0.0 < near < far:
        return 1.0                      # depth is even there

    def of(ratio):
        return 10.0 ** min(0, math.floor(math.log10(ratio) + 1e-9))

    found = of(near / far / FULL_STEP_FROM)
    return found if found <= before else max(
        before, of(near / far / FULL_STEP_FROM / 1.5))


def _read(mapper, relative: str = 'Relative') -> tuple:
    found = []
    for kind in ('Polygon', 'Line'):
        factor, units = reference(0.0), reference(0.0)
        getattr(mapper, f'Get{relative}CoincidentTopology{kind}'
                        'OffsetParameters')(factor, units)
        found.append((factor.get(), units.get()))
    units = reference(0.0)
    getattr(mapper, f'Get{relative}CoincidentTopologyPoint'
                    'OffsetParameter')(units)
    return (*found, (units.get(),))


def _write(mapper, steps: tuple) -> None:
    for kind, (factor, units) in zip(('Polygon', 'Line'), steps):
        getattr(mapper, f'SetRelativeCoincidentTopology{kind}'
                        'OffsetParameters')(factor, units)
    mapper.SetRelativeCoincidentTopologyPointOffsetParameter(*steps[2])


def as_set(mapper) -> tuple:
    """``((factor, units) of faces, of lines, (units,) of dots)`` as the part
    was given them, whatever the camera makes of them now."""
    now = _read(mapper)
    given, put = getattr(mapper, _HELD, None) or (None, None)
    return given if put == now else now


class DepthStep:
    """Keeps the steps of the parts in a renderer to the camera's range."""

    def __init__(self):
        self._share = 1.0
        #: The mappers whose step is made smaller. Held, so that what they
        #: were given is not lost with their Python side.
        self._shorter: list = []

    def follow(self, renderer) -> None:
        self._share = share(renderer.GetActiveCamera(), self._share)
        if self._share >= 1.0:
            shorter, self._shorter = self._shorter, []
            for mapper in shorter:
                self._put(mapper, 1.0)
            return
        actors, found = renderer.GetActors(), {}
        actors.InitTraversal()
        for _ in range(actors.GetNumberOfItems()):
            actor = actors.GetNextActor()
            mapper = actor.GetMapper() if actor.GetVisibility() else None
            if mapper is not None:
                found[id(mapper)] = mapper
        for mapper in self._shorter:
            if id(mapper) not in found:             # hidden, or gone
                self._put(mapper, 1.0)
        self._shorter = list(found.values())
        for mapper in self._shorter:
            self._put(mapper, self._share)

    @staticmethod
    def _put(mapper, part: float) -> None:
        now, given = _read(mapper), as_set(mapper)
        if part >= 1.0:
            wanted = given
        else:
            # What VTK adds to it: lines are always moved.
            common = [whole[-1] - own[-1] for whole, own in zip(
                _read(mapper, ''), now)]
            wanted = tuple(
                step if abs(step[-1] + more) > _ALWAYS_BEFORE else
                (*step[:-1], step[-1] - (1.0 - part) * (step[-1] + more))
                for step, more in zip(given, common))
        if wanted != now:
            _write(mapper, wanted)
        mapper.__dict__[_HELD] = given, _read(mapper)
