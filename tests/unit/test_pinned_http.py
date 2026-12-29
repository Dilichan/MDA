"""Личное видео забирается с сервера комнаты по отпечатку — фрагментами.

Это тот случай, где заглушка проверяла не то. Раньше сертификат своего
сервера передавался yt-dlp параметром `ca_certfile`, тест убеждался, что
параметр передан, — и всё было зелёным. yt-dlp такого параметра не знает
вовсе: он молча его игнорирует и проверяет сертификат по своей связке
certifi. На живом сервере это кончалось одинаково всегда:
`CERTIFICATE_VERIFY_FAILED`, а человек видел «нет соединения с сервером».

Поэтому здесь поднимается настоящий TLS-сервер с настоящим самоподписанным
сертификатом, и ролик забирается через настоящие соединения тем же путём,
что и в приложении: пробный байт с ETag, строгие диапазоны, сборка файла.
"""

from __future__ import annotations

import datetime as dt
import http.server
import logging
import ssl
import threading
from pathlib import Path
from urllib.parse import unquote

import pytest

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.watch import fragmented, pinned_http, servers

# Ролик: каждый байт на своём месте, склейку не спутать.
CONTENT = bytes(range(256)) * 400
ETAG = '"v1"'


def test_plain_room_server_is_supported_only_without_a_tls_pin(monkeypatch):
    connected: list[tuple[str, int]] = []

    class PlainConnection:
        def __init__(self, host: str, port: int, **_kwargs) -> None:
            connected.append((host, port))

        def connect(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(pinned_http.http.client, "HTTPConnection", PlainConnection)

    connection = pinned_http._connect("http://127.0.0.1:8123/media/video.mp4", "")

    assert isinstance(connection, PlainConnection)
    assert connected == [("127.0.0.1", 8123)]
    with pytest.raises(DownloadError) as failure:
        pinned_http._connect(
            "http://127.0.0.1:8123/media/video.mp4", "sha256:" + "11" * 32
        )
    assert failure.value.code is ErrorCode.SERVER_CERTIFICATE


def test_plain_http_is_warned_about_once_per_server(monkeypatch, caplog):
    """Ключевое требование: предупреждение о незашифрованном сервере — одно.

    Каждый фрагмент — своё соединение. Строка на каждое засыпала бы журнал:
    для фильма в два гигабайта — пятьсот одинаковых предупреждений.
    """

    class PlainConnection:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def connect(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(pinned_http.http.client, "HTTPConnection", PlainConnection)
    monkeypatch.setattr(pinned_http, "_PLAIN_WARNED", set())
    caplog.set_level(logging.WARNING, logger=pinned_http.__name__)

    for _ in range(5):
        pinned_http._connect("http://192.0.2.7:8123/media/video.mp4", "")
    pinned_http._connect("http://192.0.2.8:8123/media/video.mp4", "")

    warned = [record for record in caplog.records if "незашифрованному" in record.getMessage()]
    assert len(warned) == 2, [record.getMessage() for record in warned]


@pytest.fixture(scope="module")
def certificate(tmp_path_factory) -> tuple[Path, Path, str]:
    """Самоподписанный сертификат — такой же, как выписывает установщик."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    folder = tmp_path_factory.mktemp("сертификат")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.UTC)
    built = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .sign(key, hashes.SHA256())
    )

    certificate_file = folder / "cert.pem"
    key_file = folder / "key.pem"
    certificate_file.write_bytes(built.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    fingerprint = servers.certificate_fingerprint(
        built.public_bytes(serialization.Encoding.DER)
    )
    return certificate_file, key_file, fingerprint


class _Handler(http.server.BaseHTTPRequestHandler):
    """Отдаёт ролик диапазонами, как aiohttp: ETag, If-Match, Content-Range.

    `/обрыв` обещает весь диапазон и замолкает на половине;
    `/без-диапазонов` отвечает на Range целым файлом. Остальные пути — как
    отвечает машина, на которой сервера комнат уже нет: `/нет` — 404 от
    nginx после снятия скриптом, `/упал` — 502, когда include остался, а
    службы нет, `/чужой` и `/список` — машина занята чем-то другим.
    """

    def _body(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bare(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _ranged(self, *, cut: bool) -> None:
        wanted = self.headers.get("If-Match")
        if wanted and wanted != ETAG:
            self._bare(412)
            return
        asked = (self.headers.get("Range") or "").removeprefix("bytes=")
        first, _dash, last = asked.partition("-")
        start = int(first)
        end = min(int(last) if last else len(CONTENT) - 1, len(CONTENT) - 1)
        body = CONTENT[start : end + 1]
        self.send_response(206)
        self.send_header("ETag", ETAG)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(CONTENT)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body[: len(body) // 2] if cut else body)
        if cut:
            self.wfile.flush()
            self.close_connection = True

    def do_GET(self) -> None:
        # Путь приходит закодированным: кириллица в строке запроса
        # недопустима, и клиент кодирует её сам.
        path = unquote(self.path)
        if path.startswith("/нет"):
            self._bare(404)
            return
        if path.startswith("/упал"):
            self._bare(502)
            return
        if path.startswith("/здоров"):
            self._body(200, b'{"peers": 2, "rooms": 1, "room_limit_bytes": 0}')
            return
        if path.startswith("/чужой"):
            self._body(200, "<html>другой сайт</html>".encode())
            return
        if path.startswith("/список"):
            self._body(200, b"[1, 2, 3]")
            return
        if path.startswith("/без-диапазонов") or not self.headers.get("Range"):
            self.send_response(200)
            self.send_header("ETag", ETAG)
            self.send_header("Content-Length", str(len(CONTENT)))
            self.end_headers()
            self.wfile.write(CONTENT)
            return
        self._ranged(cut=path.startswith("/обрыв"))

    def log_message(self, *_args) -> None:
        """Тишина: обычный вывод сервера засоряет отчёт о тестах."""


@pytest.fixture(scope="module")
def server(certificate):
    """Настоящий HTTPS на localhost — такой же, как сервер комнат."""
    certificate_file, key_file, fingerprint = certificate
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate_file, key_file)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"https://localhost:{httpd.server_address[1]}", fingerprint
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


class TestTakingTheFile:
    def test_the_clip_arrives_whole_in_fragments(self, server, tmp_path):
        """Ключевое требование: ролик со своего сервера собирается целиком.

        Самоподписанный сертификат чужим корневым центрам неизвестен —
        обычной проверке верить нечему. Верим отпечатку, и каждый фрагмент
        идёт по соединению, сверенному с ним.
        """
        address, fingerprint = server
        media = fragmented.FragmentedMedia(
            f"{address}/media/фильм.mp4", tmp_path / "фрагменты", fingerprint,
            stopped=lambda: False,
        )
        try:
            media.start()
            media.wait_complete()
            placed = media.publish(tmp_path / "копия" / "фильм.mp4")
        finally:
            media.close()

        assert placed.read_bytes() == CONTENT

    def test_the_probe_learns_the_identity_of_the_clip(self, server):
        address, fingerprint = server

        remote = pinned_http.probe_file(f"{address}/media/фильм.mp4", fingerprint)

        assert (remote.size, remote.etag) == (len(CONTENT), ETAG)

    def test_a_stopped_range_is_not_a_failure(self, server):
        """От ролика отказались — это не ошибка и не повод для сообщения."""
        address, fingerprint = server

        with pytest.raises(pinned_http.Stopped):
            pinned_http.read_range(
                f"{address}/media/фильм.mp4", fingerprint, 0, len(CONTENT) - 1,
                expected_size=len(CONTENT), expected_etag=ETAG, stopped=lambda: True,
            )


class TestWhenSomethingIsWrong:
    def test_a_strange_certificate_stops_everything(self, server):
        """Ключевое требование: не тот отпечаток — ни байта ролика.

        Так выглядит и подмена сервера по дороге, и его переустановка.
        Разбираться, что именно случилось, приложению нечем, поэтому ответ
        один — отказ.
        """
        address, _fingerprint = server
        stranger = "sha256:" + "ab" * 32

        with pytest.raises(DownloadError) as failure:
            pinned_http.probe_file(f"{address}/media/фильм.mp4", stranger)

        assert failure.value.code is ErrorCode.SERVER_CERTIFICATE

    def test_every_fragment_checks_the_certificate_too(self, server):
        """Сверка не только у пробного байта: каждый диапазон — своё соединение."""
        address, _fingerprint = server

        with pytest.raises(DownloadError) as failure:
            pinned_http.read_range(
                f"{address}/media/фильм.mp4", "sha256:" + "ab" * 32, 0, 15,
                expected_size=len(CONTENT), expected_etag=ETAG,
            )

        assert failure.value.code is ErrorCode.SERVER_CERTIFICATE

    def test_an_empty_fingerprint_means_the_usual_check(self, server):
        """Пусто — «сертификат обычный», и проверяет его система.

        Так отвечает сервер за чужим nginx. Наш самоподписанный такую
        проверку не проходит — и правильно: отпечатка к нему не дали.
        """
        address, _fingerprint = server

        with pytest.raises(DownloadError) as failure:
            pinned_http.probe_file(f"{address}/media/фильм.mp4", "")

        assert failure.value.code is ErrorCode.SERVER_CERTIFICATE

    def test_a_missing_clip_is_told_in_words(self, server):
        address, fingerprint = server

        with pytest.raises(DownloadError) as failure:
            pinned_http.probe_file(f"{address}/нет/файла.mp4", fingerprint)

        assert failure.value.code is ErrorCode.ROOM_CLIP_GONE

    def test_half_a_fragment_is_not_a_fragment(self, server):
        """Оборванная передача выглядит как удачная: ответ кончился без ошибки."""
        address, fingerprint = server

        with pytest.raises(DownloadError) as failure:
            pinned_http.read_range(
                f"{address}/обрыв/фильм.mp4", fingerprint, 0, 4095,
                expected_size=len(CONTENT), expected_etag=ETAG,
            )

        assert failure.value.code is ErrorCode.NETWORK_ERROR

    def test_a_server_without_ranges_is_refused(self, server):
        """Без диапазонов фрагменты не склеить — и выдавать целое за кусок нельзя."""
        address, fingerprint = server

        with pytest.raises(DownloadError):
            pinned_http.probe_file(f"{address}/без-диапазонов/фильм.mp4", fingerprint)

    def test_another_file_under_the_same_address_is_refused(self, server):
        """Чужой ETag — это другой файл: 412, а не склейка разных версий."""
        address, fingerprint = server

        with pytest.raises(DownloadError) as failure:
            pinned_http.read_range(
                f"{address}/media/фильм.mp4", fingerprint, 0, 15,
                expected_size=len(CONTENT), expected_etag='"v0"',
            )

        assert failure.value.code is ErrorCode.ROOM_CLIP_GONE

    def test_plain_http_is_refused_with_a_pin(self):
        """Незашифрованный адрес не проверить отпечатком — значит, нет."""
        with pytest.raises(DownloadError) as failure:
            pinned_http.probe_file("http://localhost/фильм.mp4", "sha256:" + "ab" * 32)

        assert failure.value.code is ErrorCode.SERVER_CERTIFICATE


class TestAskingWhetherTheServerIsStillThere:
    """Сервер сняли с машины мимо приложения — это надо уметь различать.

    Сервер комнат стоит на чужом VPS, и приложение не единственный, кто до
    него дотягивается: службу сносят руками, машину отдают под другое, VPS
    не продлевают. Пока оба отказа звались «ошибка сети», человеку
    советовали проверить интернет — целый и ни при чём, — а сделать нужно
    было ровно обратное: поставить сервер заново.

    Различать есть по чему, и гадать не нужно: **машина отвечает сама за
    себя**. Не поднялось соединение — связи нет. Ответила не нашим
    сервером — сервера на ней нет.
    """

    def test_a_live_server_answers_with_numbers(self, server):
        address, fingerprint = server

        health = pinned_http.read_json(f"{address}/здоров", fingerprint)

        assert health["peers"] == 2

    @pytest.mark.parametrize(
        "path, why",
        [
            ("/нет", "сняли скриптом — nginx отвечает 404"),
            ("/упал", "службы нет, include остался — 502"),
            ("/чужой", "машина занята другим сайтом"),
            ("/список", "JSON есть, но это не сервер комнат"),
        ],
    )
    def test_an_answer_that_is_not_ours_means_the_server_is_gone(
        self, server, path: str, why: str
    ):
        """Ключевое требование: ответ машины — это не «ошибка сети».

        Ожидание тут не поможет никогда: помогает установка заново, и
        сказать об этом должно приложение, а не человек сам догадаться.
        """
        address, fingerprint = server

        with pytest.raises(DownloadError) as failure:
            pinned_http.read_json(f"{address}{path}", fingerprint)

        assert failure.value.code is ErrorCode.SERVER_GONE, why

    def test_a_silent_machine_is_still_a_network_problem(self, tmp_path):
        """Обратная половина: выключенную машину «снятой» звать нельзя.

        Порт занят, но никого не слушает — соединение отвергается сразу.
        Держим его занятым всё время проверки: освободив порт, мы отдали
        бы его первому желающему, а в наборе тестов рядом поднимается
        настоящий сервер на случайном порту — он и мог бы ответить.
        """
        import socket

        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            port = taken.getsockname()[1]

            with pytest.raises(DownloadError) as failure:
                pinned_http.read_json(f"https://127.0.0.1:{port}/здоров", timeout=5.0)

        assert failure.value.code is ErrorCode.NETWORK_ERROR

    def test_the_new_reason_is_explained_to_the_person(self):
        """Без записи в каталоге человек увидит «Не удалось выполнить операцию»."""
        from mediadl.downloader.exceptions import _CATALOG

        info = _CATALOG[ErrorCode.SERVER_GONE]

        assert "нет" in info.title.lower()
        assert "заново" in info.hint or "списка" in info.hint


class TestTheName:
    @pytest.mark.parametrize(
        "url, expected",
        [
            ("https://s/media/комната/Фильм.mp4", "Фильм.mp4"),
            ("https://s/media/%D0%A4%D0%B8%D0%BB%D1%8C%D0%BC.mkv", "Фильм.mkv"),
            ("https://s/media/", pinned_http.DEFAULT_NAME),
        ],
    )
    def test_the_name_comes_from_the_address(self, url: str, expected: str):
        assert pinned_http.file_name_from(url) == expected

    def test_a_name_cannot_climb_out_of_the_folder(self, tmp_path):
        """Имя приходит с чужого сервера — значит, это чужой ввод.

        Разделителей в нём остаться не должно: с ними файл лёг бы куда
        угодно, а не в каталог копии.
        """
        name = pinned_http.file_name_from("https://s/media/..%2F..%2Fwindows%2Fsystem")

        assert "/" not in name and "\\" not in name
        assert (tmp_path / name).resolve().parent == tmp_path.resolve()
