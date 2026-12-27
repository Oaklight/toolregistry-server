"""Integration seam between environment lifecycle state and tool routing.

The server owns the durable binding configuration (environment generations,
tool bindings, revisions).  Core worker/discovery integration lands separately;
it plugs in by supplying an object implementing :class:`EnvironmentBindingAdapter`.
The lifecycle calls :meth:`EnvironmentBindingAdapter.apply_revision` after each
durable transition, and on restart with the rebuilt committed revision, so the
adapter can reconcile live registry bindings without sharing files with the
lifecycle module.

An adapter may additionally implement ``on_generation_state`` to observe
draining/retired/quarantined transitions.  Both hooks run outside the durable
state lock after the transaction has committed.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import Revision

#: Adapter sync reasons passed to ``apply_revision``.
ADAPTER_REASON_COMMIT = "commit"
ADAPTER_REASON_ROLLBACK = "rollback"
ADAPTER_REASON_UNINSTALL = "uninstall"
ADAPTER_REASON_RESTART = "restart"


@runtime_checkable
class EnvironmentBindingAdapter(Protocol):
    """Apply committed environment revisions to live tool routing."""

    def apply_revision(
        self,
        revision: Revision | None,
        previous: Revision | None,
        *,
        reason: str,
    ) -> None:
        """Reconcile live bindings to match *revision*.

        ``revision`` is the newly committed snapshot (or ``None`` when no
        revision has ever been committed).  ``previous`` is the revision that
        was active before the transaction, or ``None`` on the first commit and
        on restart.  ``reason`` is one of the ``ADAPTER_REASON_*`` constants.
        Implementations must be idempotent: a restart replays the committed
        revision with ``reason="restart"`` and ``previous=None``.

        Args:
            revision: Newly active durable revision snapshot.
            previous: Previously active revision snapshot, when known.
            reason: Transition kind (commit, rollback, uninstall, restart).
        """


class NullEnvironmentBindingAdapter:
    """No-op adapter used when no live routing integration is installed."""

    def apply_revision(
        self,
        revision: Revision | None,
        previous: Revision | None,
        *,
        reason: str,
    ) -> None:
        """Accept a committed revision without side effects."""


__all__ = [
    "ADAPTER_REASON_COMMIT",
    "ADAPTER_REASON_RESTART",
    "ADAPTER_REASON_ROLLBACK",
    "ADAPTER_REASON_UNINSTALL",
    "EnvironmentBindingAdapter",
    "NullEnvironmentBindingAdapter",
]
