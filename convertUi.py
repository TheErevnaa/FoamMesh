#!/usr/bin/env python
# -*- coding: utf-8 -*-

import sys
from pathlib import Path
import subprocess
import xml.etree.ElementTree as ElementTree

FOLDERS = ['src/foammesh/view', 'src/widgets']


def resources_stale(source: Path, target: Path) -> bool:
    """Whether *target* (the compiled resources) must be rebuilt from *source*.

    DP-6794. rcc embeds the bytes of every file the .qrc lists, so the
    compiled module is stale when the .qrc **or any file it lists** is newer
    than it, or a listed file is missing. Comparing with the .qrc alone kept
    an old ``resource_rc.py`` after an icon was added or redrawn (Qt:
    "Cannot open file ':/graphicsIcons/resetField.svg'").
    """
    if not target.is_file():
        return True
    built = target.stat().st_mtime
    if source.stat().st_mtime > built:
        return True
    for node in ElementTree.parse(source).getroot().iter('file'):
        listed = source.parent / (node.text or '').strip()
        if not listed.is_file() or listed.stat().st_mtime > built:
            return True
    return False


def main() -> None:
    force_update = len(sys.argv) > 1 and sys.argv[1] == '-f'

    # Convert Translation Files
    print('>> Convert Translation Files')
    for ts in Path('src', 'resources', 'locale').glob('*.ts'):
        qm = ts.with_suffix('.qm')
        if not force_update and qm.is_file() and qm.stat().st_mtime >= ts.stat().st_mtime:
            print(f'  Skipping...   {ts} -> {qm}, Already Up-to-date')
        else:
            print(f'  Converting... {ts} -> {qm}')
            subprocess.run(['pyside6-lrelease', ts, '-qm', qm])

    # Convert QResource File
    target = Path('src', 'resource_rc.py')
    source = Path('src', 'resource.qrc')
    print('>> Convert QResource File')
    if not force_update and not resources_stale(source, target):
        print(f'  Skipping...   {source} -> {target}, Already Up-to-date')
    else:
        print(f'  Converting... {source} -> {target}')
        subprocess.run(['pyside6-rcc', source, '-o', target])

    # Convert QT Designer Files
    print('\n>> Convert QT Designer Files')
    paths = []
    for folder in FOLDERS:
        paths += list(Path(folder).glob('**/*.ui'))  # Convert to 'list' to get the length of it

    totalNum = len(paths)

    for i, source in enumerate(paths):
        target = source.parent / (source.stem + '_ui.py')
        if not force_update and target.is_file() and target.stat().st_mtime >= source.stat().st_mtime:
            print(f'  [{i+1}/{totalNum}] Skipping...   {source.name} -> {source.stem}_ui.py, Already Up-to-date')
        else:
            print(f'  [{i+1}/{totalNum}] Converting... {source.name} -> {source.stem}_ui.py')
            subprocess.run(['pyside6-uic', source, '-o', target])

    # Remove generated forms whose Designer file is gone (SG44). `*_ui.py` is
    # build output (.gitignore), so a form deleted from the tree -- Plan 43 LY13
    # D1 retired the legacy Region, Castellation and boundary-layer dialogs --
    # left its generated module behind in every existing checkout, where the
    # generated-form smoke test and anything importing it still found it.
    print('\n>> Remove Orphaned Generated Forms')
    for folder in FOLDERS:
        for generated in Path(folder).glob('**/*_ui.py'):
            source = generated.parent / (generated.name[:-len('_ui.py')] + '.ui')
            if not source.is_file():
                print(f'  Removing...   {generated} (no {source.name})')
                generated.unlink()


if __name__ == '__main__':
    main()
