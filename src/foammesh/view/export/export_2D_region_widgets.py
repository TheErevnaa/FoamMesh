#!/usr/bin/env python
# -*- coding: utf-8 -*-

from PySide6.QtWidgets import QWidget, QGroupBox, QFormLayout, QLineEdit, QLabel, QHBoxLayout, QPushButton
from PySide6.QtCore import QCoreApplication, Signal

from widgets.selector_dialog import SelectorItem

from foammesh.app import app
from foammesh.core.import_export.export_regions import (
    display_name, export_regions, section_sides)
from foammesh.core.mesh.extrusion_options import wedge_sides_problem
from foammesh.db.configurations_schema import CFDType


class BoundaryWidget(QWidget):
    selectButtonClicked = Signal()
    
    def __init__(self):
        super().__init__()
        
        self._boundary = QLineEdit(self)
        self._boundary.setEnabled(False)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        layout.addWidget(self._boundary)

        button = QPushButton(self.tr('Select'), self)
        button.clicked.connect(self.selectButtonClicked)
        layout.addWidget(button)
        
    def setText(self, boundary):
        self._boundary.setText(boundary)
        
    def text(self):
        return self._boundary.text()
    

def _offer(box, name, known) -> None:
    if not box.text() or known and box.text() not in known:
        box.setText(name)


def extruded_regions(db) -> tuple:
    """The parts of the mesh a 2D export is given a side for: the regions
    the export writes, by the names a person gave them (DP-7745).

    DP-7844. A Gmsh case of one region has no region of its own, neither a
    row nor a typed solid. Its whole mesh is extruded, from one side.
    """
    return tuple(map(display_name, (export_regions(db) or {}).values())) or (
        QCoreApplication.translate('Export2DRegion', 'Mesh'),)


def extruded_sides(db) -> tuple:
    """``(the boundaries Select offers, the front, the back)`` of a 2D
    export. DP-7875: those of the mesh of a Gmsh section, whose front and
    back are known; the surfaces of the geometry of any other case, where
    only the person knows the side."""
    found = section_sides(db, getattr(getattr(app, 'project', None), 'path',
                                      None))
    if found is not None:
        return ([SelectorItem(name, name, name) for name in found['names']],
                found['front'], found['back'])
    return ([SelectorItem(geometry.value('name'), geometry.value('name'), gId)
             for gId, geometry in db.getElements(
                 'geometry',
                 lambda i, e: e['cfdType'] == CFDType.BOUNDARY.value).items()],
            '', '')


class Export2DPlaneRegionWidget(QGroupBox):
    boundarySelectClicked = Signal(BoundaryWidget)

    def __init__(self, rname):
        super().__init__()

        self._rname = rname
        self._boundary = BoundaryWidget()

        self.setTitle(rname)
                
        layout = QFormLayout(self)
        layout.addRow(QLabel(self.tr('Boundary')), self._boundary)
        
        self._connectSignalsSlots()
        
    def rname(self):
        return self._rname
    
    def boundary(self):
        return self._boundary.text()

    def offerSides(self, front, back, known=()):
        """Fill in the side of the mesh; one chosen is kept while it is one
        of the *known* boundaries."""
        _offer(self._boundary, front, known)
        
    def _connectSignalsSlots(self):
        self._boundary.selectButtonClicked.connect(lambda: self.boundarySelectClicked.emit(self._boundary))
    

class Export2DWedgeRegionWidget(QGroupBox):
    p1SelectClicked = Signal(BoundaryWidget)
    p2SelectClicked = Signal(BoundaryWidget)

    def __init__(self, rname):
        super().__init__()

        self._rname = rname
        self._p1 = BoundaryWidget()
        self._p2 = BoundaryWidget()
    
        self.setTitle(rname)
                
        layout = QFormLayout(self)
        # DP-8027. Beside its label a box did not fit the settings column of a
        # small window; there the label stands above it.
        layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        layout.addRow(QLabel(self.tr('Source boundary, P1')), self._p1)
        layout.addRow(QLabel(self.tr('Exposed boundary, P2')), self._p2)
        
        self._connectSignalsSlots()
        
    def rname(self):
        return self._rname
    
    def p1(self):
        return self._p1.text()
    
    def p2(self):
        return self._p2.text()

    def sidesProblem(self) -> str:
        """DP-8000. Why no wedge can be made from these two sides, or ''."""
        return wedge_sides_problem(self.p1(), self.p2(), self._rname)

    def offerSides(self, front, back, known=()):
        """Fill in the two sides of the mesh, as the plane's row does."""
        _offer(self._p1, front, known)
        _offer(self._p2, back, known)
        
    def _connectSignalsSlots(self):
        self._p1.selectButtonClicked.connect(lambda: self.p1SelectClicked.emit(self._p1))
        self._p2.selectButtonClicked.connect(lambda: self.p2SelectClicked.emit(self._p2))
        