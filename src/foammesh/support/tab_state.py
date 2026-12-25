"""DP-7397. The files of an Erevnaa.AI tab: its ``state.json``
(``view/host_state.py``) and the answers to the files it is sent
(``view/host_open.py``)."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from foammesh.support.utils import replace_retrying


def make_folder(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)


def write_whole(target: Path, temporary: Path, content: dict) -> None:
    """*target* appears with all of *content*, or not at all."""
    temporary.write_text(json.dumps(content, ensure_ascii=False),
                         encoding='utf-8')
    replace_retrying(temporary, target)


def take_away(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class StateWriter:
    """Writes the newest state on a thread of its own; older ones are dropped."""

    def __init__(self, folder: Path):
        self._folder = folder
        self._ready = threading.Condition()
        self._next = None
        self._stopped = False
        #: Cleared by a write that did not land: the state is asked for again.
        self.landed = True
        self._thread = threading.Thread(
            target=self._work, name='tab-state', daemon=True)
        self._thread.start()

    def put(self, state: dict) -> None:
        with self._ready:
            self._next = state
            self._ready.notify()

    def stop(self) -> None:
        """Ends once the newest state is written; never waits long for it."""
        with self._ready:
            self._stopped = True
            self._ready.notify()
        self._thread.join(0.5)

    def _work(self) -> None:
        while True:
            with self._ready:
                while self._next is None and not self._stopped:
                    self._ready.wait()
                state, self._next = self._next, None
            if state is None:
                return
            self.landed = self._write(state)

    def _write(self, state: dict) -> bool:
        target = self._folder / 'state.json'
        temporary = self._folder / 'state.json.tmp'
        text = json.dumps(state, ensure_ascii=False)
        for _attempt in range(5):
            try:
                temporary.write_text(text, encoding='utf-8')
                os.replace(temporary, target)
                return True
            except FileNotFoundError:             # the tab folder is gone
                return False
            except OSError:                       # it is being read just now
                time.sleep(0.05)
        return False
