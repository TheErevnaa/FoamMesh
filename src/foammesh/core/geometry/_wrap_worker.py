#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""DP-7065. The wrap child: one :func:`.wrap.wrap` in a process of its own.

Started by :func:`.wrap_process.wrap_apart` as ``python -m
foammesh.core.geometry._wrap_worker FOLDER`` (``FoamMesh.exe --wrap-worker
FOLDER`` in the packaged build). The folder holds the surface and the
arguments; the child writes the stage it has reached, then the wrapped
surface and the report, or what went wrong. It stops at its next stage when
the parent leaves a ``cancel`` file, and ends at once when its parent does
(its stdin is closed).
"""
from __future__ import annotations

import os
import pickle
import sys
import threading
from pathlib import Path

from foammesh.support.utils import replace_retrying


def _end_with_parent() -> None:
    """The parent holds our stdin open and never writes to it; end of file
    means the parent is gone, and a wrap nobody will read is not finished."""
    stream = sys.stdin
    if stream is None:
        return

    def watch():
        try:
            stream.buffer.read() if hasattr(stream, 'buffer') else stream.read()
        except (OSError, ValueError):
            pass
        os._exit(3)

    threading.Thread(target=watch, name='wrap-parent-watch',
                     daemon=True).start()


def main(argv=None) -> int:
    from foammesh.core.geometry import wrap_process as names

    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print('usage: _wrap_worker FOLDER', file=sys.stderr)
        return 2
    folder = Path(argv[0])
    _end_with_parent()

    def reached(stage):
        (folder / names.STAGE).write_text(stage, encoding='utf-8')

    def cancelled():
        return (folder / names.CANCEL).exists()

    def fail(failure):
        with open(folder / names.FAILURE, 'wb') as stream:
            pickle.dump(failure, stream)

    from foammesh.core.geometry.wrap import WrapError, wrap

    try:
        from vtkmodules.vtkIOXML import (vtkXMLPolyDataReader,
                                         vtkXMLPolyDataWriter)

        with open(folder / names.ARGUMENTS, 'rb') as stream:
            parameters = pickle.load(stream)
        reader = vtkXMLPolyDataReader()
        reader.SetFileName(str(folder / names.INPUT))
        reader.Update()
        output, report = wrap(reader.GetOutput(), cancelled=cancelled,
                              reached=reached, **parameters)
        writer = vtkXMLPolyDataWriter()
        writer.SetFileName(str(folder / names.OUTPUT))
        writer.SetInputData(output)
        writer.SetDataModeToBinary()
        if not writer.Write():
            raise OSError('could not write the wrapped surface')
        # The report last: the parent reads an answer only once both exist.
        partial = folder / (names.REPORT + '.part')
        with open(partial, 'wb') as stream:
            pickle.dump(report, stream)
        replace_retrying(partial, folder / names.REPORT)
    except WrapError as error:
        fail({'kind': 'wrap_error', 'code': error.code,
              'message': getattr(error, 'message', str(error)),
              'details': error.details})
        return 1
    except Exception as error:                              # noqa: BLE001
        fail({'kind': 'exception', 'type': type(error).__name__,
              'message': str(error)})
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
