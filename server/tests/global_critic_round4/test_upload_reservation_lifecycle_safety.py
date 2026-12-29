"""Global critic round 4: stale scans must include completed uploads."""

from __future__ import annotations

import pytest
from app import protocol
from app.media_storage import MediaStorage, StorageError

MIB = 1024 * 1024


def test_stale_snapshot_cannot_forget_a_reservation_that_committed(tmp_path):
    """An upload may start and commit while another room is still scanning disk."""
    storage = MediaStorage(
        tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        total_quota_bytes=10 * MIB,
        max_file_bytes=0,
        free_reserve_bytes=1,
        min_free_reserve_bytes=0,
    )
    storage.root.mkdir(parents=True)
    stale_snapshot = storage.usage_snapshot()

    first = storage.reserve("ABC-123", "first.mp4", 6 * MIB, rooms=2)
    with first.part_path.open("wb") as part:
        part.truncate(6 * MIB)
    storage.commit(first)

    with pytest.raises(StorageError) as refused:
        storage.reserve(
            "XYZ-999", "second.mp4", 6 * MIB,
            snapshot=stale_snapshot, rooms=2,
        )
    assert refused.value.code == protocol.ITEM_NO_SPACE
