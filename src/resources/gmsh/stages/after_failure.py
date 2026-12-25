"""Gmsh after a mesh pass that failed (DP-8553).

Gmsh takes a lock for a pass and gives it back at its end. The API leaves a
pass at its first error, and the lock stays: every later pass answers "I'm
busy! Ask me that later..." in the log, makes nothing and reports no error.
MEASURED (4.15.2): after a volume pass that was refused, 2D and 3D said they
were done, and the half-made mesh was still there.

``General.AbortOnError`` 1, with which Gmsh ends the pass itself, is no way
out: where BAMG or a full-quad recombination failed, it ended the process
(signal 11). ``option.restoreDefaults`` gives the lock back, so the options are
read before it and set again.
"""
from __future__ import annotations

import os
import re
import tempfile

#: The options that are not as Gmsh starts, in a file of options it writes.
_LINE = re.compile(r'^([\w.]+) = (["{]?)', re.M)
VERBOSITY = 'General.Verbosity'


def prepare(gmsh) -> None:
    """Let a session go on after a pass that failed."""
    gmsh.model.mesh.generate = _releasing(gmsh, gmsh.model.mesh.generate)


def _releasing(gmsh, call):
    def made(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except Exception as error:
            try:
                release(gmsh)
                if 'non-manifold quad boundaries' in str(error):
                    # Nodes are of two volumes then, and deleting the mesh
                    # ended the process (signal 11).
                    gmsh.model.mesh.reclassifyNodes()
            except Exception:                                # noqa: BLE001
                pass            # why the pass failed matters more
            raise
    return made


def _option(gmsh, kind):
    option = gmsh.option
    return {'"': (option.getString, option.setString),
            '{': (option.getColor, lambda name, colour:
                  option.setColor(name, *colour))}.get(
                      kind, (option.getNumber, option.setNumber))


def release(gmsh) -> None:
    """Give Gmsh's lock back; every option stays as it is."""
    said = gmsh.option.getNumber(VERBOSITY)
    gmsh.option.setNumber(VERBOSITY, 1)         # nothing of this in the log
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'held.opt')
            gmsh.write(path)
            with open(path, encoding='utf-8', errors='replace') as file:
                names = _LINE.findall(file.read())
            held = []
            for name, kind in names:
                try:
                    held.append((name, kind, _option(gmsh, kind)[0](name)))
                except Exception:                            # noqa: BLE001
                    continue
            gmsh.option.restoreDefaults()
            for name, kind, value in held:
                get, put = _option(gmsh, kind)
                try:
                    if get(name) != value:
                        put(name, value)
                except Exception:                            # noqa: BLE001
                    continue    # one that can only be read
            # The size of the model is among what went; MEASURED: without it
            # the next surface pass made four times the triangles. Gmsh takes
            # it anew after every file it reads.
            path = os.path.join(folder, 'size.geo')
            with open(path, 'w', encoding='utf-8') as file:
                file.write('// nothing\n')
            gmsh.merge(path)
    finally:
        gmsh.option.setNumber(VERBOSITY, said)
