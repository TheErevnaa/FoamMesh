"""Plan 54 T2/T3: the CAD tessellation readout and re-tessellate routes.

The descriptors only; the handlers are in
:mod:`foammesh.core.facade.cad_tessellation` and are registered by
``DomainOperations.handlers()``, because the re-tessellation runs through
the repair route's handler (its progress, cancellation and events).
"""
from __future__ import annotations

from foammesh.core.facade.cad_tessellation import OPERATIONS  # noqa: F401
