"""What may run in a case that is open read-only (DP-7284).

A case another window holds is opened read-only. Each operation used to refuse
such a case by itself, and dozens did not, so they wrote into a case someone
else was working on. The refusal is made here instead, once, before any of an
operation's own code runs, from what its descriptor says: an operation that is
not a plain read writes the case. The exceptions are named below, so a new
operation is refused until somebody says that it leaves the case alone.
"""
from __future__ import annotations

from pathlib import Path

from .operations import OperationKind

#: Not plain reads, and still nothing in the case changes: a file written
#: where the caller says, a setting of the program or of the runtime, what the
#: window shows, or a stop.
KEEPS_THE_CASE = frozenset({
    # a copy, an export or a report, in a file or folder the caller names
    'case.archive', 'case.copy',
    'case.export.authored', 'case.export.cgns', 'case.export.gmsh',
    'case.export.med', 'case.export.native', 'case.export.su2',
    'case.export.unv', 'case.export.vtk',
    'gmsh.cvt.export', 'gmsh.export.save_options', 'gmsh.export.write',
    'gmsh.image.save', 'gmsh.movie.record', 'gmsh.options.opt.write',
    'gmsh.script.save', 'gmsh.statistics.save', 'gmsh.visibility.save',
    'quality.canonical.failed_set.export', 'quality.mesh_report',
    'quality.report.export',
    # declared a read; the artifact is the answer itself
    'geometry.readiness', 'workflow.effective_dictionaries',
    # the program's and the runtime's own settings
    'gmsh.build.disable', 'gmsh.build.setup', 'gmsh.options.defaults.save',
    'gmsh.time_limits.set', 'sizing.tool.setup', 'window.runtime',
    # what the window shows
    'gmsh.display.pose', 'gmsh.display.set', 'gmsh.display.visibility',
    'gmsh.tools.console', 'gmsh.tools.partition', 'gmsh.watch.stop',
})

#: Declared a read, and the case is written all the same.
READS_THAT_WRITE = frozenset({
    'quality.su2_readiness', 'window.save', 'window.save_case',
})

#: Writes its file inside the case when it is given no destination and the
#: case has no project file (DP-7969: else beside that file).
DEFAULTS_INTO_THE_CASE = frozenset({'quality.mesh_report'})


def _inside(case_path, target) -> bool:
    try:
        Path(str(target)).expanduser().resolve().relative_to(
            Path(case_path).resolve())
    except (OSError, ValueError):
        return False
    return True


def writes_the_case(operation: str, kind: OperationKind, parameters,
                    case_path) -> bool:
    """Whether *operation*, asked with *parameters*, writes into the case."""
    if operation in READS_THAT_WRITE:
        return True
    parameters = parameters or {}
    target = parameters.get('destination') or parameters.get('path')
    if operation in KEEPS_THE_CASE:
        if not target:
            from foammesh.core.case import project as projects
            return (operation in DEFAULTS_INTO_THE_CASE
                    and projects.exports_folder(case_path) is None)
        return _inside(case_path, target)
    return kind is not OperationKind.QUERY


def refuse_write(session, command, kind_of) -> None:
    """Raise ``read_only_session`` when *command* would write a case that is
    open read-only. ``kind_of(operation)`` is asked only for such a case."""
    if getattr(session, 'read_only', False) and writes_the_case(
            command.operation, kind_of(command.operation),
            command.parameters, session.case_path):
        session.require_writable()
