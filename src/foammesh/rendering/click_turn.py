"""Who takes the clicks in a 3-D view: one tool at a time (DP-8732).

Measure, the ruler, the rotation centre, a pick of entities or cells, Inspect
element and point placement each give a click in the view a meaning of its own.
Each calls :func:`take` where it is switched on, whoever switched it on, with
the method that switches it off as its own button does. The tool that had the
clicks before is switched off then, so what is lit is what a click does.

The handles drawn in the view (a section's plane, a seed, a zone's box) are not
such tools: they stay, and take only the press that lands on them. So the plain
presses of a tool are heard behind the handles (:func:`hear_press`).
"""
from __future__ import annotations

import weakref

_HELD = '_clickTurnHeld'
_ON_A_MESH = '_clickTurnOnAMesh'
#: Behind the handles (1.0) and VTK's own widgets (0.5), ahead of the camera.
BEHIND_HANDLES = 0.4


def take(view, stop, on_a_mesh=None) -> None:
    """The clicks in *view* are for the tool that the bound method *stop*
    switches off; *stop* does nothing while its tool is off. *on_a_mesh*, a
    bound method too, is for a tool of the model or of the mesh shown: it is
    called when another mesh is drawn (:func:`mesh_drawn`)."""
    if view is None:
        return
    setattr(view, _ON_A_MESH,
            None if on_a_mesh is None else weakref.WeakMethod(on_a_mesh))
    held = getattr(view, _HELD, None)
    before = held() if isinstance(held, weakref.WeakMethod) else None
    if before == stop:
        return
    # First, so that what the one before does on its way out finds it done.
    setattr(view, _HELD, weakref.WeakMethod(stop))
    if before is not None:
        try:
            before()
        except RuntimeError:                # its panel was deleted
            pass


def mesh_drawn(view) -> None:
    """DP-8757. Another mesh is in the picture, in place of the model: what
    was being picked in that, or in the mesh before, ends as by Cancel."""
    held = getattr(view, _ON_A_MESH, None)
    end = held() if isinstance(held, weakref.WeakMethod) else None
    if end is not None:
        try:
            end()
        except RuntimeError:                # its panel was deleted
            pass


def hear_press(interactor, callback, ahead: float,
               behind: float = BEHIND_HANDLES) -> list:
    """Observe the left press; the observers' tags.

    A plain press comes after the handles, so one drawn under the pointer can
    be pulled while the tool is on. With Ctrl it comes at *ahead*: Ctrl+click
    and Ctrl+drag belong to the tool, not to a locked plane."""
    def ctrl(caller) -> bool:
        reader = getattr(caller, 'GetControlKey', None)
        return bool(reader()) if callable(reader) else False

    def with_ctrl(caller, event):
        if ctrl(caller):
            callback(caller, event)

    def plain(caller, event):
        if not ctrl(caller):
            callback(caller, event)

    return [interactor.AddObserver('LeftButtonPressEvent', with_ctrl, ahead),
            interactor.AddObserver('LeftButtonPressEvent', plain, behind)]
