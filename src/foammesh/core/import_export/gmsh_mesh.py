"""A Gmsh mesh file in the form OpenFOAM's gmshToFoam can read.

The utility reads MSH 2.2 written as text and nothing newer, while Gmsh
writes 4.1 unless it is told otherwise. It also keeps one name a number, so a
volume and a surface numbered alike end up under the same name, and it passes
over a name with a space in it. What it is given instead is a copy in the
import's own folder; the person's file is only read.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import NamedTuple

#: The element types of the volume in an MSH 2.2 file.
_CELLS = frozenset((b'4', b'5', b'6', b'7'))
_NAME = re.compile(rb'\s*(\d+)\s+(\d+)\s+"(.*)"\s*$')
#: The signs OpenFOAM takes out of a name.
_NOT_IN_A_NAME = re.compile(r'[\s"\'/;{}]+')


class MshFormat(NamedTuple):
    version: str
    binary: bool

    @property
    def readable(self) -> bool:
        """Whether gmshToFoam reads it."""
        return self.version.startswith(('1', '2')) and not self.binary

    def __str__(self) -> str:
        return f'{self.version}{" binary" if self.binary else ""}'


def msh_format(source: Path) -> MshFormat | None:
    """The format the file says it has, or ``None`` where it says none."""
    with source.open('rb') as lines:
        for line in lines:
            if line.strip() == b'$MeshFormat':
                words = next(lines, b'').split()
                if len(words) < 2:
                    return None
                return MshFormat(words[0].decode('ascii', 'replace'),
                                 words[1] != b'0')
            if line.startswith((b'$Nodes', b'$NOD', b'$Elements')):
                break
    return None


def plain_name(name: str) -> str:
    """*name* as OpenFOAM can write it."""
    return _NOT_IN_A_NAME.sub('_', name.strip()).strip('_')


def with_plain_names(source: Path, target: Path) -> dict[str, str] | None:
    """Copy an MSH 2.2 text file so that every group keeps its own name.

    Returns the names that had to change, or ``None``, and writes nothing,
    where the file names no group or holds its names another way.
    """
    with source.open('rb') as lines:
        head, names = [], None
        for line in lines:
            if line.startswith((b'$Nodes', b'$Elements', b'$NOD')):
                break
            if line.strip() == b'$PhysicalNames':
                names = [_NAME.match(next(lines, b''))
                         for _ in range(int(next(lines, b'0')))]
                next(lines, None)
            else:
                head.append(line)
        else:
            return None
        if not names or not all(names):
            return None
        kept = [(int(item[1]), int(item[2]),
                 item[3].decode('utf-8', 'replace').strip())
                for item in names if item[1] in (b'2', b'3')]
        # Every volume gets a number no surface has.
        beyond = 1 + max((tag for _dim, tag, _name in kept), default=0)
        renamed: dict[str, str] = {}
        used: set = set()
        rows = []
        for dimension, tag, name in kept:
            plain = free = plain_name(name)
            if not plain:
                continue
            count = 1
            while (dimension, free) in used:
                count += 1
                free = f'{plain}_{count}'
            used.add((dimension, free))
            if free != name:
                renamed[name] = free
            number = tag + (beyond if dimension == 3 else 0)
            rows.append(f'{dimension} {number} "{free}"\n'.encode())
        with target.open('wb') as copy:
            copy.writelines(head)
            if rows:
                copy.write(b'$PhysicalNames\n%d\n' % len(rows))
                copy.writelines(rows)
                copy.write(b'$EndPhysicalNames\n')
            copy.write(line)
            if not line.startswith(b'$Elements'):
                for line in lines:
                    copy.write(line)
                    if line.startswith(b'$Elements'):
                        break
            for line in lines:
                words = line.split(None, 4)
                if (len(words) == 5 and words[1] in _CELLS
                        and words[2] != b'0'):
                    words[3] = b'%d' % (int(words[3]) + beyond)
                    line = b' '.join(words)
                copy.write(line)
    return renamed


def no_cells_for_openfoam(source: Path) -> dict:
    """What an MSH 2.2 text file has where gmshToFoam found no cells."""
    from foammesh.core.gmsh.msh4 import DIM_PER_TYPE, NODES_PER_TYPE

    types: set = set()
    with source.open('rb') as lines:
        for line in lines:
            if line.startswith(b'$Elements'):
                break
        for line in lines:
            words = line.split(None, 2)
            if len(words) == 3 and words[1].isdigit():
                types.add(int(words[1]))
    cells = sorted(item for item in types if DIM_PER_TYPE.get(item) == 3)
    if cells:
        return {'error': 'order', 'kinds': [
            f'{NODES_PER_TYPE.get(item, "?")} nodes each' for item in cells]}
    return {'error': 'no_cells', 'surface': any(
        DIM_PER_TYPE.get(item) == 2 for item in types)}


def gmsh_profile():
    """The Gmsh that FoamMesh meshes with, or ``None``."""
    from foammesh.core.gmsh.launch_profiles import configured_profiles
    profiles = configured_profiles(os.environ)
    return profiles[0] if profiles else None


def launch(profile, source: Path, staging: Path):
    """The command that writes *source* again as ``gmsh.msh`` in *staging*."""
    from resources import resource

    job = staging / 'msh22.json'
    runner = staging / 'msh22_v1.py'
    shutil.copyfile(resource.file('gmsh/msh22_v1.py'), runner)
    job.write_text(json.dumps({
        # Only the folder is given a name OpenFOAM opens: Gmsh takes any.
        'source': f'{profile.translate_host_path(source.parent)}/'
                  f'{source.name}',
        'target': profile.translate_host_path(staging / 'gmsh.msh'),
        'answer': profile.translate_host_path(staging / 'answer.json')}),
        encoding='utf-8')
    return profile.runner_argv(runner, job, cwd=staging)


def answer(staging: Path) -> dict:
    """What the conversion said, empty where it did not get to say it."""
    try:
        return json.loads(
            (staging / 'answer.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def no_gmsh(name: str, written: MshFormat, place: str = '') -> str:
    return (f'{name} is a Gmsh file of format {written}. OpenFOAM reads '
            'format 2.2 written as text, and there is no Gmsh'
            f'{" in " + place if place else ""} to convert it with. Save the '
            'mesh in Gmsh as Version 2 ASCII and load that file.')


def refusal(name: str, written: MshFormat | None, said: dict, job,
            place: str = '') -> str:
    """Why the mesh of *name* did not come in, for the person."""
    kinds = ', '.join(said.get('kinds') or ())
    error = said.get('error')
    if error == 'no_gmsh':
        return no_gmsh(name, written, place)
    if error == 'no_cells':
        return (f'{name} has no volume cells'
                + (', only a surface mesh' if said.get('surface') else '')
                + '. Mesh the volume in Gmsh, save it and load that file.')
    if error == 'order':
        return (f'{name} has cells of higher order ({kinds}). '
                'OpenFOAM reads cells of first order only. Set the element '
                'order to 1 in Gmsh, save the mesh and load that file.')
    if error == 'kinds':
        return (f'{name} has cells that OpenFOAM cannot read ({kinds}). It '
                'reads tetrahedra, hexahedra, prisms and pyramids.')
    if error:
        why = said.get('message') or 'it gave no reason'
        return f'Gmsh could not read {name}: {why}'
    from foammesh.core.run_result import failure_cause
    why = (failure_cause(str(job.output or ''))[0]
           or (getattr(job, 'exit', None) or {}).get('reason') or job.error
           or 'it wrote no file')
    return (f'{name} is a Gmsh file of format {written}, and Gmsh could not '
            f'convert it to format 2.2, which OpenFOAM reads: {why}')
