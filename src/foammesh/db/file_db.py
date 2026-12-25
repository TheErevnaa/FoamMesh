#!/usr/bin/env python
# -*- coding: utf-8 -*-

import json
import threading
from enum import Enum

CONFIGURATIONS_KEY = 'configurations'

POLYDATA_PREFIX = 'polyData'

#: Plan 35 CR9. The ``seq`` of the last change set this file's content
#: includes. Recovery replays only the autosave records after it.
SAVED_SEQ_ATTRIBUTE = 'foammesh_saved_seq'

#: DP-8139. Whose the settings in this file are: the record the case keeps
#: beside them, as it stood when they were saved.
BESIDE_KEY = 'beside'


def _h5py():
    """Plan 45 start-up: h5py is imported on the first read or write of a
    case file, not by importing the application, where it held every launch
    before the window could be built (as did vtkIOXML, imported below where
    it is used)."""
    import h5py
    return h5py


class FileGroup(Enum):
    GEOMETRY_POLY_DATA = 'geometry'


def newFiles():
    return {
        FileGroup.GEOMETRY_POLY_DATA.value: {}
    }


#: DP-7973. The text of the surfaces written or read last, by
#: :func:`_shapeKey`. A surface in the store is replaced and never changed
#: (DP-7234), so its text stays true; writing it again on each save held the
#: window for 7.7 s with two million triangles. DP-8505: of every surface, for
#: a part has hundreds of small ones: 907 of them held it for 2.8 s.
_texts: dict = {}
_textsLock = threading.Lock()
#: Points and surfaces up to which the text is written where it is asked for.
_FEW_POINTS, _FEW_SHAPES = 20_000, 50


def _shapeKey(polyData):
    # VTK counts every change in the program with one counter.
    return (polyData.GetMTime(), polyData.GetNumberOfPoints(),
            polyData.GetNumberOfCells())


def shapeText(polyData):
    """What the case file holds for this surface."""
    with _textsLock:
        text = _texts.get(_shapeKey(polyData))
    if text is not None:
        return text
    from vtkmodules.vtkIOXML import vtkXMLPolyDataWriter

    writer = vtkXMLPolyDataWriter()
    writer.SetInputData(polyData)
    writer.WriteToOutputStringOn()
    writer.Update()
    text = writer.GetOutputString()
    keepShapeText(polyData, text)
    return text


def keepShapeText(polyData, text):
    """Say what :func:`shapeText` is to answer for a surface that was written
    or read already."""
    with _textsLock:
        _texts[_shapeKey(polyData)] = text


def shapesToWrite(surfaces) -> list:
    """Those of *surfaces* whose text is not there yet, when they are more
    than the window can wait for (DP-8505)."""
    with _textsLock:
        new = [item for item in surfaces
               if item and _shapeKey(item) not in _texts]
    if (len(new) <= _FEW_SHAPES
            and sum(item.GetNumberOfPoints() for item in new) <= _FEW_POINTS):
        return []
    return new


def _forgetOtherShapes(polyData):
    held = {_shapeKey(item) for item in polyData if item}
    with _textsLock:
        for key in [key for key in _texts if key not in held]:
            del _texts[key]


def forgetGoneShapes(surfaces):
    """DP-8505. The texts of surfaces that are not among *surfaces* go, as
    they do at a save: a case may be worked on for hours without one."""
    surfaces = [item for item in surfaces if item]
    if len(_texts) > len(surfaces):
        _forgetOtherShapes(surfaces)


def writeConfigurations(path, configurations, files, savedSeq=None,
                        beside=None):
    with _h5py().File(path, 'w') as f:
        f[CONFIGURATIONS_KEY] = configurations
        if savedSeq:
            f.attrs[SAVED_SEQ_ATTRIBUTE] = int(savedSeq)
        if beside is not None:
            f[BESIDE_KEY] = json.dumps(beside)

        geometryPolyData = f.create_group(FileGroup.GEOMETRY_POLY_DATA.value)
        polyData = files[FileGroup.GEOMETRY_POLY_DATA.value]
        for key in polyData:
            if polyData[key]:
                geometryPolyData[key] = shapeText(polyData[key])
        _forgetOtherShapes(polyData.values())


def readSavedSeq(path):
    """The ``saved_seq`` a configuration file carries; 0 when it has none."""
    try:
        with _h5py().File(path, 'r') as f:
            return int(f.attrs.get(SAVED_SEQ_ATTRIBUTE, 0))
    except (OSError, ValueError, TypeError):
        return 0


def readBeside(path):
    """What was kept beside the settings of this file (DP-8139); None when
    the file does not say."""
    try:
        with _h5py().File(path, 'r') as f:
            return json.loads(f[BESIDE_KEY][()]) if BESIDE_KEY in f else None
    except (OSError, ValueError, TypeError):
        return None


def readDocument(path):
    """The settings document alone, without the stored shapes (DP-7259)."""
    with _h5py().File(path, 'r') as f:
        return f[CONFIGURATIONS_KEY][()]


def readConfigurations(path):
    with _h5py().File(path, 'r') as f:
        configurations = f[CONFIGURATIONS_KEY][()]

        files = {}
        maxIds = {}

        geometryPolyData = f[FileGroup.GEOMETRY_POLY_DATA.value]
        polyData = {}
        maxIndex = 0
        prefixLen = len(POLYDATA_PREFIX)
        from vtkmodules.vtkIOXML import vtkXMLPolyDataReader
        for key in geometryPolyData.keys():
            reader = vtkXMLPolyDataReader()
            reader.ReadFromInputStringOn()
            text = geometryPolyData[key][()]
            reader.SetInputString(text)
            reader.Update()
            polyData[key] = reader.GetOutput()
            keepShapeText(polyData[key], text if isinstance(text, str)
                          else text.decode('latin-1'))

            index = int(key[prefixLen:])
            if index > maxIndex:
                maxIndex = index

        files[FileGroup.GEOMETRY_POLY_DATA.value] = polyData
        maxIds[FileGroup.GEOMETRY_POLY_DATA.value] = maxIndex

        return configurations, files, maxIds
