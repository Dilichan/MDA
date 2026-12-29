"""Просмотр: по одному месту на пределы окна, порог перемотки, сверку сертификата."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.config import defaults
from mediadl.config.settings import WatchSettings
from mediadl.watch import overlay, player_ipc, sync

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl"
CHECKS = Path(__file__).resolve().parents[2] / "checks"


def text(rel: str) -> str:
    return (SOURCE / rel).read_text(encoding="utf-8")


class TestWindowLimits:
    def test_the_three_sides_share_one_minimum(self):
        """Ключевое требование: процесс, приложение и настройки режут одинаково."""
        assert overlay.MIN_WIDTH == player_ipc.MIN_WINDOW_WIDTH == defaults.OVERLAY_MIN_WIDTH
        assert overlay.MIN_HEIGHT == player_ipc.MIN_WINDOW_HEIGHT == defaults.OVERLAY_MIN_HEIGHT
        assert WatchSettings(overlay_width=1, overlay_height=1).overlay_width == defaults.OVERLAY_MIN_WIDTH
        assert WatchSettings(overlay_width=10**6).overlay_width == defaults.OVERLAY_MAX_WIDTH

    def test_no_literal_minimum_is_left(self):
        assert "max(240" not in text("config/settings.py")
        assert "MIN_WIDTH = 240" not in text("watch/overlay.py")
        assert "MIN_WINDOW_WIDTH = 240" not in text("watch/player_ipc.py")


class TestSeekThreshold:
    def test_catch_up_speed_is_capped_by_the_sign_of_drift(self):
        assert sync.catch_up_speed(0.5) == 1.0 + sync.MAX_SPEED_ADJUST
        assert sync.catch_up_speed(-0.5) == 1.0 - sync.MAX_SPEED_ADJUST

    def test_the_session_reads_the_threshold_from_sync(self):
        """Ключевое требование: порог, подобранный живой проверкой, один на все три места."""
        session = text("watch/session.py")
        assert "> 1.0" not in session
        assert "1.0 + MAX_SPEED_ADJUST" not in session
        assert session.count("SEEK_THRESHOLD") >= 3
        assert session.count("catch_up_speed(") >= 2


class TestCertificateTrust:
    def test_qt_sides_ask_one_helper(self):
        for rel in ("watch/room_client.py", "watch/personal_video.py"):
            source = text(rel)
            assert "qt_pinning.peer_trusted(" in source, rel
            assert "toDer()" not in source, rel

    def test_stands_borrow_the_context_and_the_fingerprint(self):
        for name in ("vps.py", "media.py"):
            source = (CHECKS / name).read_text(encoding="utf-8")
            assert "CERT_NONE" not in source, name
        assert "certificate_fingerprint(" in (CHECKS / "vps.py").read_text(encoding="utf-8")
        assert "unverified_context()" in text("watch/pinned_http.py")

    def test_a_wrong_certificate_fails_the_upload_instead_of_retrying(self):
        """Ключевое требование: чужой сертификат — отказ, а не повтор каждые 15 секунд."""
        from mediadl.watch.personal_video import PersonalVideoPublisher

        QCoreApplication.instance() or QCoreApplication([])
        publisher = PersonalVideoPublisher(None, None)
        refusals: list[str] = []
        publisher.failed.connect(refusals.append)

        class Reply:
            deleted = False

            def deleteLater(self) -> None:
                self.deleted = True

        reply = Reply()
        publisher._certificate_rejected = True

        assert publisher._wrong_server(reply)  # type: ignore[arg-type]
        assert reply.deleted
        assert refusals and "сертификат" in refusals[0].lower()
        assert not publisher._wrong_server(reply)  # type: ignore[arg-type]


class TestSpeedIsSentOnlyWhenItChanges:
    def test_same_speed_is_not_repeated(self, monkeypatch):
        """Ключевое требование: полсекунды согласия не стоят команды по проводу."""
        from mediadl.watch.player_proxy import PlayerProcess

        QCoreApplication.instance() or QCoreApplication([])
        process = PlayerProcess()
        sent: list[tuple[str, dict]] = []
        monkeypatch.setattr(process, "_send", lambda kind, **fields: sent.append((kind, fields)))

        process.set_speed(1.0)
        process.set_speed(1.05)
        process.set_speed(1.05)
        process.set_speed(1.0)

        assert [fields["speed"] for _kind, fields in sent] == [1.05, 1.0]


class TestNoCrutchesForStubsThatDoNotExist:
    def test_attributes_of_the_contract_are_read_directly(self):
        assert 'getattr(self._player, "seekable"' not in text("watch/session.py")
        assert 'getattr(self._room, "peer_id"' not in text("watch/session.py")
        assert 'getattr(publisher, "trust"' not in text("watch/upload_queue.py")
        assert 'getattr(connection, "close"' not in text("services/vps_install.py")
        # Потолок теперь часть настоящего договора загрузки: 1440p по
        # настройке комнаты. Он читается прямо, без подстройки под заглушку.
        assert 'getattr(self, "_height"' not in text("watch/local_copy.py")
        assert 'getattr(self, "height_of"' not in text("watch/local_copy.py")
