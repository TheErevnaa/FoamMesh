"""What stands on the Gmsh model and is not meshed by Generate & Proceed.

DP-8428. A run meshes the prepared geometry and the steps of Build solid. A
box a script had made was left out of its mesh, after the old mesh had been
deleted, and nothing said so. A script is not run again by a run: what it does
to the model there, and which patch its faces are, nobody can say beforehand.
So the person is told, before anything is deleted and before the run starts,
and the run says it once more at its end.
"""
from __future__ import annotations

from pathlib import PurePosixPath

#: Said where a script is about to be run on a step that has a mesh.
BEFORE_A_SCRIPT = (
    'Generate & Proceed does not mesh what a script makes on the model or a '
    'file opened here. To have a body in the mesh of the case, make it with '
    'Build solid or import it.')


def left_out_of_a_run(case_path) -> str:
    """What the model of the case holds that a run leaves out, as in "what a
    script made"; empty when a run meshes it all."""
    from .geometry_build import SCRIPT_TITLES
    from .session import read_op_log

    if not case_path:
        return ''
    scripts, files = False, []
    for entry in read_op_log(case_path):
        operation, arguments = entry['op'], entry.get('args') or []
        options = entry.get('kwargs') or {}
        if operation in ('clear', 'session.clear_model'):
            scripts, files = False, []
        elif operation in SCRIPT_TITLES:
            # DP-8503. One that only meshes makes no body.
            scripts = scripts or (options.get('shaped', True)
                                  and options.get('changed', True))
        elif operation in ('session.open', 'session.read_file',
                           'session.onelab_run'):
            path = str(options.get('path') or (arguments or [''])[0])
            mode = options.get('mode') or (
                arguments[1] if operation != 'session.onelab_run'
                and len(arguments) > 1 else 'open')
            if mode == 'open':
                scripts, files = False, []
            name = PurePosixPath(path.replace('\\', '/'))
            # The mesh of a run is opened to be looked at.
            if '/foammesh/runs/' not in name.as_posix():
                files.append(name.name)
    return ' and '.join(
        ['what a script made'] * bool(scripts)
        + (['the opened file ' + ', '.join(dict.fromkeys(files))]
           if files else []))


def said_of_a_run(case_path) -> str:
    """The sentence for the end of a run; empty when it left nothing out."""
    what = left_out_of_a_run(case_path)
    return '' if not what else (
        f'Not in the mesh: {what}. A run meshes the prepared geometry and '
        'the steps of Build solid. Make the body with Build solid, or import '
        'it, and mesh again.')


def said_of_the_model(case_path, replaced: bool = False) -> str:
    """DP-8659. The same as soon as a file or a script is on the model; empty
    when a run meshes it all. *replaced*: a file was just opened in place of
    the model, with the steps of Build solid that were on it."""
    from .execution import geometry_build_steps

    what = left_out_of_a_run(case_path)
    if not what:
        return ''
    said = (f'Only on the Gmsh model: {what}. A run meshes the prepared '
            'geometry and the steps of Build solid.')
    steps = len(geometry_build_steps(case_path)) if replaced else 0
    if steps:
        said += (f' The case keeps its {steps} steps of Build solid, which '
                 'are not on this model.' if steps > 1 else
                 ' The case keeps its step of Build solid, which is not on '
                 'this model.')
    return said


def said_in_the_list(case_path) -> str:
    """DP-8781. For the list of the geometry, which does not name it."""
    what = left_out_of_a_run(case_path)
    return '' if not what else (
        f'Only on the Gmsh model: {what}. To have it in the mesh, import it '
        'or make it with Build solid.')


def asked_before_a_run(case_path) -> str:
    """The question before a run; empty when it leaves nothing out."""
    what = left_out_of_a_run(case_path)
    return '' if not what else (
        f'The Gmsh model holds {what}, and this run will not mesh it. It '
        'meshes the prepared geometry and the steps of Build solid.\n\n'
        'To have the body in the mesh of the case, cancel, and make it with '
        'Build solid or import it.\n\nMesh without it?')
