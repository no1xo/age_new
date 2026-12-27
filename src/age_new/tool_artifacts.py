"""Typed provider output for binary artifacts persisted by the shared ToolExecutor."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True, slots=True)
class ToolArtifactOutput:
    """Untrusted provider bytes plus bounded metadata; storage identity is assigned by ToolExecutor."""

    data: bytes = field(repr=False)
    media_type: str
    file_name: str

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes) or not self.data:
            raise TypeError("artifact data must be non-empty immutable bytes")
        if not isinstance(self.media_type, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}",
            self.media_type,
        ):
            raise ValueError("artifact media_type must be a canonical lowercase type/subtype")
        if not isinstance(self.file_name, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", self.file_name,
        ):
            raise ValueError("artifact file_name must be a bounded basename without path separators")


@dataclass(frozen=True, slots=True)
class ToolResultWithArtifacts:
    """JSON result accompanied by binary artifacts that ToolExecutor must catalog and scope."""

    result: Mapping[str, object]
    artifacts: tuple[ToolArtifactOutput, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.result, Mapping) or any(not isinstance(key, str) for key in self.result):
            raise TypeError("artifact-bearing tool result must be a string-keyed mapping")
        if "artifacts" in self.result:
            raise ValueError("provider result cannot prepopulate the reserved artifacts field")
        artifacts = tuple(self.artifacts)
        if not artifacts or any(not isinstance(item, ToolArtifactOutput) for item in artifacts):
            raise ValueError("artifact-bearing result requires one or more typed artifacts")
        object.__setattr__(self, "result", MappingProxyType(dict(self.result)))
        object.__setattr__(self, "artifacts", artifacts)
