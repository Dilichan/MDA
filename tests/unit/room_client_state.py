"""Explicit membership/transport fixtures for tests below the real wire layer."""

from PySide6.QtNetwork import QAbstractSocket

from mediadl.watch import protocol
from mediadl.watch.room_client import _MembershipPhase, _RoomRequest


def transport_ready(client):
    client._want_connection = True
    client._greeted = True
    client._socket.state = lambda: QAbstractSocket.ConnectedState


def awaiting_room(client, code="ACD-34F"):
    client._membership.phase = _MembershipPhase.ENTERING
    client._membership.request = _RoomRequest(protocol.JOIN_ROOM, code)


def joined_room(client, code="ACD-34F"):
    client._membership.phase = _MembershipPhase.JOINED
    client._membership.request = None
    client._room_code = code


class CurrentSocket:
    """Network harness follows replacements; every socket remains a distinct QObject."""

    def __init__(self, client, sockets):
        object.__setattr__(self, "client", client)
        object.__setattr__(self, "sockets", sockets)

    def __getattr__(self, name):
        if name in {"links", "opened", "frames"}:
            return [value for socket in self.sockets for value in getattr(socket, name)]
        if name in {"aborts", "closed"}:
            return sum(getattr(socket, name) for socket in self.sockets)
        if name == "sent":
            return lambda server, kind: [frame for address, frame in self.frames
                                        if address == server and frame["t"] == kind]
        return getattr(self.client._socket, name)

    def __setattr__(self, name, value):
        setattr(self.client._socket, name, value)
