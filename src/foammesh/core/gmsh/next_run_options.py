"""What the next Gmsh run gives each option, and which place sets it.

DP-9478. The Options list showed Gmsh's own default wherever the project held
no row, although a page control or the saved defaults decided the value. The
order here is the one of the run: the page controls first, the start-up
defaults over them, the project's own rows last.
"""
from __future__ import annotations

from . import option_catalogue as catalogue

LIST, DEFAULTS, PAGE, GMSH = 'list', 'defaults', 'page', 'gmsh'
#: In the order in which one wins over the next.
SET_BY = (LIST, DEFAULTS, PAGE, GMSH)

#: The sections of the ``gmsh`` configuration whose controls are options.
_SECTIONS = ('dimensionality', 'farfield', 'globalSizing', 'algorithms',
             'optimization', 'structuring', 'parallel', 'output',
             'pointSizes')


def of_intent(intent: dict, *, automatic: bool = False) -> dict:
    """``{option: value}`` of the page controls of one job intent."""
    from .execution import page_option_rows

    values = {}
    for row in page_option_rows(intent):
        if row.name and row.value is not None and not row.readback:
            values[catalogue.canonical_name(row.name)] = row.value
    if any(row.get('enabled', True) for row in intent.get('pointSizes') or ()):
        values['Mesh.MeshSizeFromPoints'] = 1
    if automatic:
        from .session_generate import HELD_BY_THE_FIELD
        values.update(dict.fromkeys(HELD_BY_THE_FIELD, 0))
    return values


def of_session(case_session) -> dict:
    """The page controls of an open project as options (not yet a run)."""
    from foammesh.core.geometry import PreparedGeometryStore
    from foammesh.core.sizing import background

    from .execution import derive_page_intent

    prepared = PreparedGeometryStore(case_session.case_path).current()
    bbox = None
    if prepared is not None:
        from foammesh.core.facade.domain_operations import _prepared_bbox
        bbox = _prepared_bbox(prepared)
    db = case_session.state.db
    intent = derive_page_intent(
        db, bbox, case_session.case_path,
        prepared_geometry=getattr(prepared, 'reference', None) or prepared,
        only=_SECTIONS).to_dict()
    return of_intent(intent, automatic=background.is_on(db))


def read(case_session) -> tuple:
    """``(page values, why they could not be read)`` of an open project."""
    try:
        return of_session(case_session), ''
    except Exception as error:                               # noqa: BLE001
        return {}, str(error) or type(error).__name__


def value_of(option, rows, startup, page) -> tuple:
    """``(value, set by)`` of *option* in the next run."""
    for source, values in ((LIST, rows), (DEFAULTS, startup), (PAGE, page)):
        if option.name in values:
            return values[option.name], source
    return option.default, GMSH


def needs_no_row(option, value, startup, page) -> bool:
    """Whether the run uses *value* with no row of the project.

    A page's value that is not Gmsh's own keeps its row: what the list says
    then holds when the page is changed later.
    """
    if option.name in startup:
        return _same(option, value, startup[option.name])
    return (_same(option, value, option.default)
            and _same(option, value, page.get(option.name, option.default)))


def _same(option, left, right) -> bool:
    try:
        return catalogue.same_value(option, left, right)
    except (TypeError, ValueError):
        return False
