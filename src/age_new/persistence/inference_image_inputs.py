"""Authorized conversion of Artifact Store image references into inference inputs."""
from __future__ import annotations

import sqlite3

from age_new.artifacts import ArtifactIntegrityError, ArtifactTooLargeError
from age_new.domain.ids import ArtifactReferenceId
from age_new.model_registry import ImageInput
from age_new.persistence.artifact_access import ArtifactAccessDenied, ArtifactReadService
from age_new.domain.graph import ScopeRef


class UnsupportedImageMediaType(ValueError):
    """The referenced artifact is not a supported raster image."""


class ArtifactImageInputResolver:
    """Resolve only exact-scope, integrity-verified image artifact references.

    The caller supplies a trusted principal scope and an explicit per-image byte
    limit. The resolver never accepts filesystem paths or remote URLs.
    """

    def __init__(self, reader: ArtifactReadService, *, max_image_bytes: int) -> None:
        if not isinstance(reader, ArtifactReadService):
            raise TypeError("reader must be ArtifactReadService")
        if (
            not isinstance(max_image_bytes, int)
            or isinstance(max_image_bytes, bool)
            or max_image_bytes < 1
        ):
            raise ValueError("max_image_bytes must be a positive integer")
        self.reader = reader
        self.max_image_bytes = max_image_bytes

    def resolve(
        self,
        connection: sqlite3.Connection,
        reference_id: ArtifactReferenceId,
        *,
        principal_scope: ScopeRef,
        detail: str = "auto",
    ) -> ImageInput:
        if not isinstance(reference_id, ArtifactReferenceId):
            raise TypeError("reference_id must be ArtifactReferenceId")
        if not isinstance(principal_scope, ScopeRef):
            raise TypeError("principal_scope must be a trusted ScopeRef")

        # Authorization and full object digest verification happen before bytes
        # or catalog metadata are returned to the inference caller.
        with self.reader.open_verified(
            connection, reference_id, principal_scope=principal_scope,
            max_bytes=self.max_image_bytes,
        ) as stream:
            reference = self.reader.catalog.get_reference(connection, reference_id)
            if reference is None:
                raise ArtifactAccessDenied("artifact reference is not accessible")
            artifact = self.reader.catalog.get_object(connection, reference.artifact.sha256)
            if artifact is None:
                raise ArtifactAccessDenied("artifact reference is not accessible")
            media_type = artifact.media_type.split(";", 1)[0].strip().lower()
            if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                raise UnsupportedImageMediaType("artifact media type is not a supported raster image")
            if artifact.byte_size > self.max_image_bytes:
                raise ArtifactTooLargeError("image artifact exceeds configured inference input limit")
            data = stream.read(self.max_image_bytes + 1)

        if len(data) > self.max_image_bytes:
            raise ArtifactTooLargeError("image artifact exceeds configured inference input limit")
        if len(data) != artifact.byte_size:
            raise ArtifactIntegrityError("verified image byte count does not match catalog metadata")
        return ImageInput.from_verified_artifact(
            reference_id, reference.artifact.uri, media_type, data, detail=detail,
        )
