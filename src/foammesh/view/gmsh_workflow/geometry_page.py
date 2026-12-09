"""Gmsh task page: gmsh.geometry, shown on `1. Geometry` (Plan 54 W2).

Plan 41 GN18 made this the first Gmsh row: build entities and primitives,
transform, extrude and combine them, merge a file Gmsh alone reads, pick
entities and name physical groups. Every one of those is an operation on the
resident session and is picked in the viewport.

Plan 54 W2 merged the row away. The task stays (it is named by saved task
state and by ``depends_on``) and this page still builds its tools, because
they need its session and they register the local-API objects of the panels.
They are shown elsewhere (``geometry_sections``):

* picking, physical groups and the Gmsh geometry options on `1. Geometry`;
* the Gmsh session builder in Build solid…;
* Open or merge a file in Import file….

The 16 import and healing values are asked on Preparation
(``GeometryRepairPage``). The task asks nothing it stores besides the
options, and Preparation's press settles it.
"""
from __future__ import annotations

from PySide6.QtWidgets import QVBoxLayout, QWidget

from foammesh.view.gmsh_run_readout import resync_body_spacer

from . import geometry_sections as sections
from .base import GmshTaskPage
from .session_tiers import SessionTiers


class GmshGeometryPage(SessionTiers, GmshTaskPage):
    task_id_default = 'gmsh.geometry'

    #: The object name of each section, by the place that shows it.
    SECTION_NAMES = {sections.GEOMETRY: 'gmshGeometrySection',
                     sections.BUILD: 'gmshBuildSection',
                     sections.IMPORT: 'gmshImportSection'}

    def __init__(self, facade_client, parent=None):
        super().__init__(facade_client, parent)
        # The options tier is mounted after the sections are built.
        self._moveOptionsTier()
        resync_body_spacer(self)
        for key, box in self._sections.items():
            sections.offer(key, box, self)

    def _section(self, key: str, layout) -> QWidget:
        box = QWidget(self)
        box.setObjectName(self.SECTION_NAMES[key])
        inner = QVBoxLayout(box)
        inner.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(box)
        self._sections[key] = box
        return box

    def build_sections(self, layout) -> None:
        self._sections = {}
        for key in (sections.GEOMETRY, sections.BUILD, sections.IMPORT):
            self._section(key, layout)
        self.mountEntityTier(self._sections[sections.GEOMETRY].layout())

    def section(self, key: str):
        """The section this page built for the place *key*."""
        return self._sections.get(key)

    def _moveOptionsTier(self) -> None:
        """The Gmsh geometry options go with the picking section."""
        header = getattr(self, '_optionsHeader', None)
        panel = getattr(self, '_options', None)
        if header is None or panel is None:
            return
        from PySide6.QtCore import Qt

        inner = self._sections[sections.GEOMETRY].layout()
        inner.addWidget(header, 0, Qt.AlignmentFlag.AlignLeft)
        inner.addWidget(panel)

    # The build and import tiers each go to their own section.

    def mountBuildTier(self, layout) -> None:
        super().mountBuildTier(self._sections[sections.BUILD].layout())

    def mountImportTier(self, layout) -> None:
        super().mountImportTier(self._sections[sections.IMPORT].layout())
