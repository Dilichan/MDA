"""Desktop room state must retain all ten peers sent by the server."""

from PySide6.QtCore import QCoreApplication

from mediadl.watch import protocol
from mediadl.watch.room_client import RoomClient
from tests.unit.room_client_state import awaiting_room


def test_room_frame_keeps_tenth_member_and_caps_untrusted_extra():
    QCoreApplication.instance() or QCoreApplication([])
    assert protocol.MAX_ROOM_MEMBERS == 10
    client = RoomClient()
    awaiting_room(client)
    members = [
        {"id": f"peer{index}", "name": f"Участник {index}", "host": index == 0}
        for index in range(11)
    ]
    client._handle_room({
        "code": "ACD-34F",
        "private": False,
        "host": "peer0",
        "members": members,
        "queue": [],
    })
    assert [member["id"] for member in client.members] == [
        f"peer{index}" for index in range(10)
    ]
