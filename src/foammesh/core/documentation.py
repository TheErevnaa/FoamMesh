"""Stable local-first documentation destinations for branded shell actions."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QUrl


FALLBACK_TUTORIAL_URL = 'https://wiki.openfoam.com/Meshing'


#: Where the built user manual (static HTML) sits, under the package root
#: when frozen and under the repository root from source.
MANUAL_INDEX = Path('docs') / 'manual' / 'index.html'


def _default_roots() -> tuple[Path, ...]:
    """The packaged data folder when frozen, then the repository root."""
    return tuple(filter(None, (
        Path(getattr(sys, '_MEIPASS')) if hasattr(sys, '_MEIPASS') else None,
        Path(__file__).resolve().parents[3],
    )))


def document_path(name: str, *, roots: tuple[Path, ...] | None = None) -> Path | None:
    if Path(name).name != name:
        raise ValueError('document name must not contain a path')
    if roots is None:
        roots = _default_roots()
    for root in roots:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def document_text(name: str, *, roots: tuple[Path, ...] | None = None) -> str:
    path = document_path(name, roots=roots)
    return path.read_text(encoding='utf-8', errors='replace') if path is not None else f'{name} is unavailable.'


def tutorial_url(*, environment: dict[str, str] | None = None,
                 roots: tuple[Path, ...] | None = None) -> QUrl:
    environment = environment if environment is not None else os.environ
    configured = environment.get('FOAMMESH_TUTORIAL_URL', '').strip()
    if configured:
        return QUrl.fromUserInput(configured)
    if roots is None:
        roots = _default_roots()
    for root in roots:
        guide = root / 'docs' / 'user_manual' / 'getting_started.md'
        if guide.is_file():
            return QUrl.fromLocalFile(str(guide.resolve()))
    return QUrl(FALLBACK_TUTORIAL_URL)


def manual_path(*, roots: tuple[Path, ...] | None = None) -> Path | None:
    """The shipped user manual's ``index.html``, or None when it is not there."""
    for root in roots if roots is not None else _default_roots():
        index = root / MANUAL_INDEX
        if index.is_file():
            return index.resolve()
    return None


#: DP-9360. The page of the shipped manual that is each step's chapter.
STEP_MANUAL_PAGES = {
    'setup.geometry': 'geometry.import_file',
    'setup.preparation': 'prepare.use_as_is',
    'snappy.base_grid': 'snappy.base_grid.block',
    'snappy.domain_regions': 'snappy.regions',
    'snappy.surface_features': 'snappy.features',
    'snappy.castellation': 'snappy.castellation_settings',
    'snappy.snap': 'snappy.snap',
    'snappy.layers': 'snappy.layers_settings',
    'snappy.qa': 'quality.checks_scope',
    'gmsh.describe_geometry': 'gmsh.geometry.build',
    'gmsh.geometry': 'gmsh.geometry.build',
    'gmsh.global_sizing': 'gmsh.sizing.global',
    'gmsh.size_fields': 'gmsh.sizing.size_fields',
    'gmsh.periodic': 'gmsh.periodic.pairs',
    'gmsh.curve_controls': 'gmsh.sizing.curve_controls',
    'gmsh.volume_controls': 'gmsh.structure.volume_controls',
    'gmsh.boundary_layers': 'gmsh.layers.boundary_layers',
    'gmsh.compute': 'gmsh.generate.menu',
    'gmsh.publish': 'export.formats',
    'gmsh.qa': 'quality.checks_scope',
    'common.reference_readiness': 'quality.outputs',
    'common.fidelity': 'quality.outputs',
    'common.resolution': 'quality.outputs',
    'common.summary': 'quality.outputs',
    'common.export': 'export.formats',
    'gmsh.fidelity_native': 'quality.outputs',
    'snappy.fidelity_snap': 'quality.outputs',
}


def manual_step_url(step_id, *, roots: tuple[Path, ...] | None = None) -> QUrl:
    """The manual's chapter of *step_id*; a build without that page gives
    what Help > User manual gives."""
    index = manual_path(roots=roots)
    slug = STEP_MANUAL_PAGES.get(str(step_id or ''))
    if index is not None and slug:
        page = index.parent / 'page' / f'{slug}.html'
        if page.is_file():
            return QUrl.fromLocalFile(str(page))
    return manual_url(roots=roots)


def manual_url(*, environment: dict[str, str] | None = None,
               roots: tuple[Path, ...] | None = None) -> QUrl:
    """Help > User manual: the manual shipped in ``docs/manual``.

    It is a static site that works from ``file://``, so it opens in the
    default browser with no server. A build without it (a source checkout
    before the release installs the site) falls back to the getting-started
    guide that Help > Tutorials opens.
    """
    index = manual_path(roots=roots)
    if index is not None:
        return QUrl.fromLocalFile(str(index))
    return tutorial_url(environment=environment, roots=roots)
