"""A71/A72 consume verified unique publication commits, including lost ACK."""

from __future__ import annotations

import pytest
from app import analytics, analytics_api, protocol

from .test_end_to_end import client as client
from .test_end_to_end import connect as connect
from .test_end_to_end import upload_headers


@pytest.mark.asyncio
async def test_owner_upload_counter_requires_hash_and_counts_lost_ack_retry_once(client, connect):
    host = await connect("Private owner publication")
    await host.create_room()
    item = await host.queue_add(protocol.ITEM_PERSONAL, title="private movie")
    body = b"valid video bytes"
    address = f"/upload?name=private-file.mp4&item={item}"
    bearer = {"Authorization": f"Bearer {host.upload_token}"}
    store = client.app[analytics_api.ANALYTICS_KEY]

    async def committed():
        result = await store.call(analytics.read_owner, store.db)
        return next((row["value"] for row in result["metrics"]
                     if row["metric"] == "uploads_committed" and row["label"] == ""), 0)

    missing = await client.post(address, data=b"", headers={**bearer,
                               protocol.UPLOAD_LENGTH_HEADER: str(len(body))})
    assert missing.status == 400 and await committed() == 0
    assert (await client.post(address, data=b"", headers=upload_headers(host, body))).status == 200
    wrong = await client.patch(address, data=b"x" * len(body),
                               headers={**bearer, protocol.UPLOAD_OFFSET_HEADER: "0"})
    assert wrong.status == 400 and (await wrong.json())["code"] == protocol.UPLOAD_DIGEST
    assert await committed() == 0, "hash mismatch advanced owner publication achievement evidence"
    assert (await client.post(address, data=b"", headers=upload_headers(host, body))).status == 200
    done = await client.patch(address, data=body, headers={**bearer, protocol.UPLOAD_OFFSET_HEADER: "0"})
    assert done.status == 200
    accepted = await done.json()
    assert accepted["size"] == len(body) and await committed() == 1
    # Ignore the successful response as if its ACK were lost. Both resume routes
    # return the same publication without another commit or counted receipt.
    retried = await client.post(address, data=b"", headers=upload_headers(host, body))
    assert retried.status == 200 and (await retried.json())["url"] == accepted["url"]
    status = await client.get(address, headers=bearer)
    assert status.status == 200 and (await status.json())["url"] == accepted["url"]
    assert await committed() == 1
    final = await store.call(analytics.read_owner, store.db)
    values = {row["metric"]: row["value"] for row in final["metrics"] if not row["label"]}
    assert values["upload_unique_bytes"] == len(body)
    assert values["upload_transport_bytes"] == 2 * len(body), "transport retries were confused with unique committed bytes"
