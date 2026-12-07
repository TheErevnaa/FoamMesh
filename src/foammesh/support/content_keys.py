"""The content keys of FoamMesh's encrypted hand-over files.

A ``.foammesh`` file is FoamMesh's export for the Erevnaa solver
applications (FoamFlow for an OpenFOAM mesh, SU2Flow for an SU2 mesh). It is
one AES-256-GCM encrypted file, not a folder, so an ordinary program cannot
open, read or change it, and a changed file is refused.

The limit, stated plainly: FoamMesh is open source and the key has to be in
it, so a programmer who studies this file can recover the key. The user
accepted that limit on 2026-12-04. The key keeps ordinary users and other
programs out and detects any change; it does not keep the content secret
from someone who reads this code.

Rotating a key works like the signed local API's: add the new key under a
new id, ship every application that reads the file, then make the new id the
one that is written. Old ids stay here so old files still open.

A ``.foamcad`` file is FoamCAD's document, encrypted the same way with its
own key. FoamMesh opens it to read the ``FoamMesh/`` section FoamCAD saves
inside, so FoamCAD's key table is repeated here under the kind ``foamcad``.
FoamMesh never writes a ``.foamcad``.

The key is never written into a case, a log or evidence.
"""
from __future__ import annotations

import base64

#: File kind -> key id (the uint32 in the file's header) -> 256-bit key, base64.
CONTENT_KEYS = {
    # A FoamCAD model (.foamcad). FoamCAD writes it and FoamMesh only reads
    # it, so this table is a copy of FoamCAD's own
    # (foamcad/publish/foammesh_content_keys.py); the two are kept equal.
    'foamcad': {
        1: '+NTUvxfEHKXOs7SbeEnOYAUEpNALxBl2uBlHttBI2Zc=',
    },
    'foammesh': {
        1: 'dHatBl9rsNtB8VIbQDb/szYcQvDLl8bmeTVgqtShr/E=',
    },
}

#: The key id a newly written file of each kind uses.
WRITE_KEY_ID = {'foammesh': 1}


def content_keys(kind: str) -> dict[int, bytes]:
    """``{key id: raw 32-byte key}`` for files of *kind*."""
    return {key_id: base64.b64decode(text)
            for key_id, text in CONTENT_KEYS.get(kind, {}).items()}


def write_key_id(kind: str) -> int:
    return WRITE_KEY_ID[kind]
