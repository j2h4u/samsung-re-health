"""Shared resource limits for bounded measurement projections."""

import time
from collections.abc import Callable

from .exceptions import SamsungHealthCloudError

MAX_DOCUMENTS = 50_000
MAX_BYTES = 128 * 1024 * 1024
MAX_ROWS = 350_000
DEADLINE_SECONDS = 10


def document_budget(
    *, deadline: float, max_documents: int, max_bytes: int
) -> Callable[[int], None]:
    count = size = 0

    def check_document(length: int) -> None:
        nonlocal count, size
        if time.monotonic() >= deadline:
            raise SamsungHealthCloudError("SQL projection deadline exceeded")
        count += 1
        size += length
        if count > max_documents or size > max_bytes:
            raise SamsungHealthCloudError("SQL projection input budget exceeded")

    return check_document
