from unittest.mock import MagicMock

from headway.services.ingest import Ingestor


def test_corrupt_body_is_skipped_not_fatal():
    conn = MagicMock()
    ing = Ingestor(conn, {"U8"}, {})
    assert ing.handle_body(b"\xff\x00not-protobuf\x12") == 0
    conn.transaction.assert_not_called()
