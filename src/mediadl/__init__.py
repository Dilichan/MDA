"""MDA — настольное приложение для скачивания видео и аудио."""

# До первого потока Qt в любом процессе MDA: приложении, службе, плеере,
# проверках. Объект чужого потока в threading иначе живёт вечно.
from mediadl.utils import threads as _threads  # noqa: F401

__version__ = "1.36.0"
APP_NAME = "MDA"
APP_DISPLAY_NAME = "MDA"
ORG_NAME = "MDA"

# Номер сборки подставляется скриптом build.ps1 в файл _build.py.
# При запуске из исходников файла нет — показываем «dev», чтобы сразу было
# видно, что это не собранная версия.
try:
    from mediadl._build import BUILD_DATE, BUILD_NUMBER
except ImportError:  # запуск из исходников
    BUILD_NUMBER = "dev"
    BUILD_DATE = ""

# Собственная версия Linux-сборки (linux/version.properties): по ней AppImage
# сравнивает себя с выпуском. Её пишет в _build.py только Linux-сборщик.
try:
    # У Windows-сборки этих имён в _build.py нет — это и есть ImportError ниже.
    from mediadl._build import LINUX_BUILD, LINUX_VERSION  # type: ignore[attr-defined]
except ImportError:  # Windows-сборка и запуск из исходников
    LINUX_VERSION = ""
    LINUX_BUILD = ""


def full_version() -> str:
    """Версия с номером сборки: ``1.0.0 (сборка 7)``.

    Нужна, чтобы по скриншоту или сообщению пользователя понять, какая
    именно сборка у него стоит.
    """
    if BUILD_NUMBER == "dev":
        return f"{__version__} (из исходников)"
    return f"{__version__} (сборка {BUILD_NUMBER})"
