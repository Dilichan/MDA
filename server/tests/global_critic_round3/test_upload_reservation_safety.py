"""Global critic round 3: upload reservations must fail safely."""

from __future__ import annotations

import pytest
from app import protocol
from app.media_storage import MediaStorage, StorageError

MIB = 1024 * 1024


def test_stale_snapshots_cannot_overbook_the_global_quota(tmp_path):
    """Two rooms may finish their disk scan before either creates its reservation.

    The item locks in ``upload_start_handler`` are per room/item, so this is a
    real interleaving of two concurrent POST requests.  The synchronous
    ``reserve`` calls then run one after the other, but both currently trust
    the same pre-reservation snapshot and promise more space than exists.
    """
    storage = MediaStorage(
        tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        total_quota_bytes=10 * MIB,
        max_file_bytes=0,
        free_reserve_bytes=1,
        min_free_reserve_bytes=0,
    )
    storage.root.mkdir(parents=True)
    shared_snapshot = storage.usage_snapshot()

    storage.reserve(
        "ABC-123", "first.mp4", 6 * MIB, snapshot=shared_snapshot, rooms=2
    )

    with pytest.raises(StorageError) as refused:
        storage.reserve(
            "XYZ-999", "second.mp4", 6 * MIB, snapshot=shared_snapshot, rooms=2
        )
    assert refused.value.code == protocol.ITEM_NO_SPACE
