"""Observe complete host document reads for native release agents.

This module also runs in the separate Hermes interpreter. Keep it stdlib-only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast


@dataclass
class DocumentDelivery:
    """Track authenticated catalog and document-page delivery over the host tools."""

    tool_calls: int = 0
    catalog_parts: list[str] = field(default_factory=list[str])
    catalog_next_offset: int = 0
    catalog_paths: tuple[str, ...] = ()
    document_next_offsets: dict[str, int] = field(default_factory=dict[str, int])
    completed_paths: set[str] = field(default_factory=set[str])

    @property
    def complete(self) -> bool:
        """Return whether every catalogued document reached its final page."""

        return (
            bool(self.catalog_paths) and set(self.catalog_paths) <= self.completed_paths
        )

    def observe(
        self,
        *,
        path: str | None,
        offset: int,
        output: Mapping[str, object],
    ) -> None:
        """Validate ordered pages and record only public-safe delivery facts."""

        text = output.get("text")
        next_offset = output.get("next_offset")
        complete = output.get("complete")
        if (
            not isinstance(text, str)
            or type(next_offset) is not int
            or next_offset <= offset
            or type(complete) is not bool
        ):
            raise ValueError("Release document page response was invalid")
        self.tool_calls += 1
        if path is None:
            if offset != self.catalog_next_offset:
                raise ValueError("Release document catalog offset mismatch")
            self.catalog_parts.append(text)
            self.catalog_next_offset = next_offset
            if complete:
                try:
                    decoded: object = json.loads("".join(self.catalog_parts))
                except (TypeError, ValueError) as exc:
                    raise ValueError("Release document catalog was invalid") from exc
                decoded_items = (
                    cast(list[object], decoded) if isinstance(decoded, list) else None
                )
                if (
                    decoded_items is None
                    or not decoded_items
                    or any(
                        not isinstance(item, str)
                        or not item.startswith("documents/")
                        or item in {"documents", "documents/"}
                        for item in decoded_items
                    )
                ):
                    raise ValueError("Release document catalog was invalid")
                self.catalog_paths = tuple(cast(list[str], decoded_items))
            return
        expected_offset = self.document_next_offsets.get(path, 0)
        if offset != expected_offset or path not in self.catalog_paths:
            raise ValueError("Release document page path or offset mismatch")
        self.document_next_offsets[path] = next_offset
        if complete:
            self.completed_paths.add(path)
