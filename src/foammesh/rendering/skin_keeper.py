"""The skins a section fills, made beside the window and kept (DP-8674).

Putting the faces of the bodies together takes seconds for a million
triangles, and it was done on the window's thread at every show and hide. The
net of the surfaces does not depend on what is shown, so it is made once and
kept; only the choice of its pieces follows what is shown. What is large is
made on a thread, and the fill follows when it is ready.
"""
from __future__ import annotations

import asyncio

from foammesh.support.being_drawn import drawing
from foammesh.support.tasks import spawn

__all__ = ['AT_ONCE_CELLS', 'SkinKeeper']

#: Up to this many faces the skins are made at once: it takes no longer than
#: a frame or two.
AT_ONCE_CELLS = 10_000


class SkinKeeper:
    """One net with the last choice made of it.

    *then* is called when an answer is ready; it asks again, so what was made
    for a picture that has changed meanwhile is not used.
    """

    def __init__(self, makeNet, then):
        self._makeNet, self._then = makeNet, then
        self._task = None
        self.forget()

    def forget(self):
        """The case closed. What is still being made for it is dropped."""
        self._net = self._netOf = None
        self._answer = self._answerOf = None
        self._task = None

    def busy(self) -> bool:
        return self._task is not None

    def take(self, datas, choice, choose, otherwise):
        """``choose(net)`` of the net of *datas*, for the *choice* it makes.

        While that is being made: what was chosen last of the same surfaces,
        else ``None``. *otherwise* is the answer when it cannot be made."""
        netOf = [(data, data.GetMTime()) for data in datas]
        if self._netOf != netOf:
            self._net = self._answer = self._answerOf = None
            self._netOf = netOf
        elif self._answerOf == choice:
            return self._answer
        if self._task is not None:
            return self._answer
        net, makeNet = self._net, self._makeNet

        def make():
            whole = net if net is not None else makeNet(datas)
            return whole, choose(whole)

        loop = None
        if sum(data.GetNumberOfCells() for data in datas) > AT_ONCE_CELLS:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass                    # a test, a shutdown: answer here
        if loop is None:
            self._net, self._answer = make()
            self._answerOf = choice
            return self._answer

        def done(task):
            if task is not self._task:
                return                  # of a case that is closed
            self._task = None
            if self._netOf == netOf:
                if not task.cancelled() and task.exception() is None:
                    self._net, self._answer = task.result()
                else:
                    self._answer = otherwise
                self._answerOf = choice
            self._then()

        self._task = spawn(asyncio.to_thread(make), what='Filling the cut')
        self._task.add_done_callback(done)
        drawing(self._task)
        return self._answer
