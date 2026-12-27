#!/usr/bin/env python
# -*- coding: utf-8 -*-

from vtkmodules.util.misc import calldata_type
from vtkmodules.vtkCommonCore import vtkCommand, VTK_INT
from vtkmodules.vtkInteractionWidgets import vtkDistanceWidget, vtkDistanceRepresentation
from vtkmodules.vtkRenderingCore import vtkPropPicker, vtkRenderer
from foammesh.core import display_unit
from foammesh.rendering.pick_alone import model_in_reach, pick_prop
from foammesh.view.theming.vtk_theme import rgb


#: The ruler's letters, in pixels.
LABEL_PX = 14


class RulerWidget:
    def __init__(self, interactor, renderer: vtkRenderer):
        self._widget = vtkDistanceWidget()
        self._renderer = renderer

        self._position1 = None
        self._position2 = None

        self._widget.SetInteractor(interactor)
        self._widget.CreateDefaultRepresentation()
        self._widget.AddObserver(vtkCommand.PlacePointEvent, self._pointCreated)
        self._widget.AddObserver(vtkCommand.InteractionEvent, self._pointMoved)
        self._widget.AddObserver(vtkCommand.EndInteractionEvent, self._pointMoved)

        self._representation: vtkDistanceRepresentation = self._widget.GetRepresentation()
        self._plainLabel()
        self._sayUnit()
        display_unit.subscribe(self._unitChanged)

    def _plainLabel(self):
        """DP-9101. The value in letters of the size of the other labels:
        VTK drew it bold, italic and scaled with the window."""
        axis = getattr(self._representation, 'GetAxis', lambda: None)()
        if axis is None or not hasattr(axis, 'GetTitleTextProperty'):
            return
        axis.SetUseFontSizeFromProperty(True)
        text = axis.GetTitleTextProperty()
        text.SetFontSize(LABEL_PX)
        text.BoldOff()
        text.ItalicOff()

    def _sayUnit(self):
        """The label in the project's unit, and named (DP-8101): it was a
        bare number of metres."""
        self._representation.SetScale(1.0 / display_unit.metres_per_unit())
        self._representation.SetLabelFormat(f'%.6g {display_unit.current()}')

    def _unitChanged(self):
        self._sayUnit()
        if self._widget.GetEnabled():
            self._widget.GetInteractor().Render()

    def applyTheme(self, tokens):
        foreground = rgb(tokens.value('foreground.primary'))
        accent = rgb(tokens.value('accent.default'))
        if hasattr(self._representation, 'GetAxisProperty'):
            self._representation.GetAxisProperty().SetColor(*accent)
        if hasattr(self._representation, 'GetLabelProperty'):
            self._representation.GetLabelProperty().SetColor(*foreground)
        axis = getattr(self._representation, 'GetAxis', lambda: None)()
        if axis is not None and hasattr(axis, 'GetTitleTextProperty'):
            axis.GetTitleTextProperty().SetColor(*foreground)
        for method in ('GetPoint1Representation', 'GetPoint2Representation'):
            handle = getattr(self._representation, method, lambda: None)()
            if handle is not None and hasattr(handle, 'GetProperty'):
                handle.GetProperty().SetColor(*accent)
            if handle is not None and hasattr(handle, 'GetSelectedProperty'):
                handle.GetSelectedProperty().SetColor(*foreground)

    def on(self):
        self._widget.On()

    def off(self):
        self._widget.Off()

    @calldata_type(VTK_INT)
    def _pointCreated(self, obj, event, handleID):
        if handleID == 0:
            self._adjustPoint1()
        elif handleID == 1:
            self._adjustPoint2()

    def _pointMoved(self, obj, event):
        if self._position1 != self._representation.GetPoint1WorldPosition():  # point1 handle has moved
            self._adjustPoint1()

        if self._position2 != self._representation.GetPoint2WorldPosition():  # point2 handle has moved
            self._adjustPoint2()

    def _adjustPoint1(self):
        p = [0, 0, 0]  # position buffer
        self._representation.GetPoint1DisplayPosition(p)

        pos = self._pickActorPoint(p[0], p[1])
        if pos is not None:  # snap to actor
            self._representation.SetPoint1WorldPosition(pos)
            self._position1 = pos
        else:
            self._representation.GetPoint1WorldPosition(p)
            self._position1 = p

    def _adjustPoint2(self):
        p = [0, 0, 0]  # position buffer
        self._representation.GetPoint2DisplayPosition(p)

        pos = self._pickActorPoint(p[0], p[1])
        if pos is not None:  # snap to actor
            self._representation.SetPoint2WorldPosition(pos)
            self._position2 = pos
        else:
            self._representation.GetPoint2WorldPosition(p)
            self._position2 = p

    def _pickActorPoint(self, dpx, dpy):
        picker = vtkPropPicker()
        with model_in_reach(self._renderer):
            rv = pick_prop(picker, dpx, dpy, self._renderer,
                           self._renderer.GetActors())
        if rv == 0:  # No Prop picker
            return None

        return picker.GetPickPosition()
