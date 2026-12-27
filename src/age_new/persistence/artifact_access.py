"""Scope-gated, integrity-verified artifact reads.

The principal scope passed to this service must come from trusted server-side
authentication/authorization context, never directly from request parameters.
This minimal policy permits exact non-global scope matches only; it does not
implement workspace inheritance, roles, or the broader Policy Runtime.
"""
from __future__ import annotations

from contextlib import contextmanager
import sqlite3
from typing import BinaryIO, Iterator

from age_new.artifacts import ArtifactStorage, ArtifactTooLargeError
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ArtifactReferenceId

from .artifact_catalog import ArtifactCatalog, ArtifactObjectState


class ArtifactAccessDenied(PermissionError):
    """The reference is missing, revoked, out of scope, or not currently readable."""


class ArtifactReadService:
    """Authorizes a catalog reference before asking storage to verify and expose bytes."""

    def __init__(self, catalog: ArtifactCatalog, storage: ArtifactStorage) -> None:
        if not isinstance(catalog, ArtifactCatalog):
            raise TypeError("catalog must be ArtifactCatalog")
        if not callable(getattr(storage, "open_verified", None)):
            raise TypeError("storage must implement ArtifactStorage.open_verified")
        self.catalog = catalog
        self.storage = storage

    @contextmanager
    def open_verified(
        self,
        connection: sqlite3.Connection,
        reference_id: ArtifactReferenceId,
        *,
        principal_scope: ScopeRef,
        max_bytes: int | None = None,
    ) -> Iterator[BinaryIO]:
        """Yield bytes only after exact-scope authorization and complete hash verification.

        Missing, revoked, and out-of-scope references intentionally share one denial
        result so callers cannot use this API as a cross-scope reference-existence oracle.
        Global references remain denied until a trusted system-principal policy exists.
        An optional byte ceiling is checked after authorization but before storage I/O.
        """
        if max_bytes is not None and (
            isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1
        ):
            raise ValueError("max_bytes must be a positive integer when supplied")
        if not isinstance(principal_scope, ScopeRef):
            raise TypeError("principal_scope must be a trusted ScopeRef")
        reference = self.catalog.get_reference(connection, reference_id)
        if (
            reference is None
            or reference.revoked_at is not None
            or reference.scope.scope_type is ScopeType.GLOBAL
            or reference.scope != principal_scope
        ):
            raise ArtifactAccessDenied("artifact reference is not accessible")

        artifact = self.catalog.get_object(connection, reference.artifact.sha256)
        if (
            artifact is None
            or artifact.state is not ArtifactObjectState.AVAILABLE
            or artifact.byte_size != reference.artifact.byte_size
        ):
            raise ArtifactAccessDenied("artifact reference is not accessible")

        if max_bytes is not None and artifact.byte_size > max_bytes:
            raise ArtifactTooLargeError("artifact exceeds the authorized read byte limit")
        with self.storage.open_verified(artifact.reference) as stream:
            yield stream
