"""Errors raised by managed-environment activation and lifecycle operations."""

from __future__ import annotations


class EnvironmentLifecycleError(RuntimeError):
    """Base error for environment activation and lifecycle management."""


class InvalidBindingError(EnvironmentLifecycleError, ValueError):
    """A binding declaration or revision payload is malformed."""


class RevisionConflictError(EnvironmentLifecycleError):
    """A compare-and-swap precondition did not match the active state."""

    def __init__(
        self,
        message: str,
        *,
        expected_revision: int | None = None,
        current_revision: int | None = None,
        expected_generation: str | None = None,
        current_generation: str | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        self.expected_generation = expected_generation
        self.current_generation = current_generation


class EnvironmentNotFoundError(EnvironmentLifecycleError):
    """The named environment has no managed lifecycle record."""


class GenerationNotFoundError(EnvironmentLifecycleError):
    """The named environment generation is unknown."""


class RevisionNotFoundError(EnvironmentLifecycleError):
    """The named committed revision does not exist."""


class GenerationStateError(EnvironmentLifecycleError):
    """A generation cannot perform the requested lifecycle transition."""


class AdmissionStoppedError(EnvironmentLifecycleError):
    """New calls cannot be admitted to an environment generation."""


class GenerationNotActiveError(AdmissionStoppedError):
    """The requested generation is not the active generation."""

    def __init__(
        self,
        message: str,
        *,
        expected_generation: str | None = None,
        active_generation: str | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_generation = expected_generation
        self.active_generation = active_generation


class BindingNotFoundError(AdmissionStoppedError):
    """No active binding owns the requested tool identifier."""


class GenerationQuarantinedError(AdmissionStoppedError):
    """The generation is quarantined because its state is uncertain."""

    def __init__(
        self,
        message: str,
        *,
        environment_id: str,
        generation_id: str,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.environment_id = environment_id
        self.generation_id = generation_id
        self.reason = reason


class LifecycleStateError(EnvironmentLifecycleError):
    """The durable lifecycle state is corrupt or unreadable."""


class StateOwnershipError(EnvironmentLifecycleError):
    """Another live process owns the lifecycle state root."""

    def __init__(self, message: str, *, owner_pid: int | None = None) -> None:
        super().__init__(message)
        self.owner_pid = owner_pid


class LifecycleAdapterError(EnvironmentLifecycleError):
    """The binding adapter failed to synchronise a committed transition.

    The durable transaction has already committed when this error is raised;
    ``revision_id`` names the committed revision and ``committed`` is always
    ``True``.
    """

    def __init__(
        self,
        message: str,
        *,
        revision_id: int | None = None,
        reason: str = "",
    ) -> None:
        super().__init__(message)
        self.revision_id = revision_id
        self.reason = reason
        self.committed = True
