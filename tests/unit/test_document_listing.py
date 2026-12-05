import json
import uuid
from datetime import UTC, datetime

import pytest

from rag_lab.documents import (
    InvalidDocumentCursor,
    decode_document_cursor,
    encode_document_cursor,
)


def test_document_cursor_round_trips_ordering_values() -> None:
    created_at = datetime(2026, 12, 4, 12, 30, tzinfo=UTC)
    document_id = uuid.uuid4()

    cursor = encode_document_cursor(created_at=created_at, document_id=document_id)

    assert decode_document_cursor(cursor).created_at == created_at
    assert decode_document_cursor(cursor).document_id == document_id
    assert "{" not in cursor


@pytest.mark.parametrize("cursor", ["not-a-cursor", "", "!!!!"])
def test_malformed_document_cursor_is_rejected(cursor: str) -> None:
    with pytest.raises(InvalidDocumentCursor):
        decode_document_cursor(cursor)


def test_document_cursor_rejects_wrong_version_and_naive_timestamp() -> None:
    def encoded(payload: dict[str, object]) -> str:
        import base64

        return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    with pytest.raises(InvalidDocumentCursor):
        decode_document_cursor(
            encoded(
                {
                    "created_at": "2026-12-04T12:30:00+00:00",
                    "document_id": str(uuid.uuid4()),
                    "version": 99,
                }
            )
        )
    with pytest.raises(InvalidDocumentCursor):
        decode_document_cursor(
            encoded(
                {
                    "created_at": "2026-12-04T12:30:00",
                    "document_id": str(uuid.uuid4()),
                    "version": 1,
                }
            )
        )
