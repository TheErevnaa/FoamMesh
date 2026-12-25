"""DP-8343. An imported part made ready where it is worked on.

Gmsh works on the prepared geometry, and only Proceed prepared an import. That
locks the page, and Build solid with it, and Unlock throws the preparation
away: a fillet, a defeature or a Boolean could not be made on an imported part
by hand. So Build solid and the pick prepare the import themselves when a step
needs it, as the case's own operation: off the window's thread, with its
Cancel. The page stays open; Proceed takes the geometry as always.
"""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication


def _tr(text: str) -> str:
    return QCoreApplication.translate('PrepareFirst', text)


def when_prepared(controller, client, *, say, then, refused) -> bool:
    """Prepare the import if there is one waiting, then call *then*.

    ``False``: nothing had to be prepared, and nothing was called. *refused*
    takes the reason when it could not be done, and whether it was cancelled.
    """
    waits = getattr(controller, 'import_waits', None)
    if client is None or not callable(waits):
        return False
    try:
        if not waits():
            return False
    except Exception:                                        # noqa: BLE001
        return False                # the step itself says what is wrong
    from foammesh.core.facade.errors import was_cancelled
    from foammesh.view.facade_client import submit

    def failed(error):
        if was_cancelled(error):
            refused(_tr('Preparing the geometry was cancelled. Nothing was '
                        'changed.'), True)
            return
        detail = (getattr(error, 'details', None) or {}).get('error')
        refused(_tr('The imported geometry could not be prepared: %s')
                % (detail or error), False)

    def done(result):
        if (getattr(result, 'payload', None) or {}).get('cancelled_too_late'):
            # DP-8484. It was ready by then; the step asked for is not made.
            refused(_tr('Cancelled. The imported geometry is prepared, and '
                        'nothing else was done.'), True)
            return
        then()

    say(_tr('Preparing the imported geometry…'))
    submit(client, 'geometry.prepared.create',
           {'preparation': {'decision': 'as_is'}},
           then=done, on_error=failed)
    return True
