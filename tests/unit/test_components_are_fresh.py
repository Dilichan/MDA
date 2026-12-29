"""Установщик несёт свежие компоненты и несёт их целиком.

Человек может ставить приложение офлайн — значит, доскачивать ему нечего:
FFmpeg, проигрыватель, Deno и yt-dlp приходят установщиком. При этом они
должны быть свежими: сборка на прошлогоднем FFmpeg отдаёт человеку
прошлогодние ошибки.

Отсюда правило: версии закреплены в манифесте, но сборка спрашивает у
источников, не вышло ли свежее. Новая версия принимается только вместе с
SHA-256 издателя. Закрепление остаётся — собранное лежит в git и повторяемо.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "packaging" / "components.json"
FETCHER = ROOT / "scripts" / "fetch_components.ps1"
BUILDER = ROOT / "scripts" / "build.ps1"


def manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


class TestTheManifestStaysReadable:
    def test_it_is_plain_utf8_without_a_mark(self):
        """Ключевое требование: JSON без BOM.

        `Set-Content -Encoding UTF8` в Windows PowerShell 5.1 ставит BOM
        всегда, и файл после первого же обновления версий переставал
        читаться всеми, кто открывает его как обычный utf-8.
        """
        assert not MANIFEST.read_bytes().startswith(b"\xef\xbb\xbf")

    def test_every_component_is_pinned(self):
        """Версия и сумма закреплены: сборка обязана быть повторяемой."""
        for item in manifest()["components"]:
            assert item["version"], item["name"]
            assert len(item["sha256"]) == 64, item["name"]
            assert item["url"].startswith("https://"), item["name"]


class TestTheBuildAsksForFreshOnes:
    @pytest.mark.parametrize("cache_matches", [False, True])
    def test_cache_with_the_same_filename_belongs_to_its_digest(
        self, tmp_path, cache_matches
    ):
        """Новый release Deno не берётся из старого deno.zip с прежней суммой."""
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if shell is None:
            pytest.skip("проверка сборщика требует PowerShell")
        script_path = str(FETCHER).replace("'", "''")
        cache_path = str(tmp_path).replace("'", "''")
        expected_text = "old archive" if cache_matches else "new archive"
        script = f"""
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Utility/Microsoft.PowerShell.Utility.psd1') -Force
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{script_path}', [ref]$null, [ref]$null)
$definition = $ast.Find({{param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-Archive'}}, $true)
Invoke-Expression $definition.Extent.Text
function Write-Info($text) {{}}
function Write-Ok($text) {{}}
function Write-Warn($text) {{}}
$cache = '{cache_path}'
$Force = $false
$Update = $false
$script:downloaded = $false
$archive = Join-Path $cache 'deno.zip'
[System.IO.File]::WriteAllText($archive, 'old archive')
[System.IO.File]::WriteAllText((Join-Path $cache 'expected'), '{expected_text}')
$component = [pscustomobject]@{{
    url='https://example.test/new/deno.zip'
    sha256=(Get-FileHash (Join-Path $cache 'expected')).Hash
}}
function Invoke-WebRequest($Uri, $OutFile, $TimeoutSec) {{
    $script:downloaded = $true
    [System.IO.File]::WriteAllText($OutFile, 'new archive')
}}
$result = Get-Archive $component
if ($script:downloaded -eq ${str(cache_matches).lower()}) {{ throw 'wrong cache decision' }}
if ((Get-FileHash $result).Hash.ToLower() -ne $component.sha256.ToLower()) {{ throw 'wrong digest' }}
"""
        check_script = tmp_path / "check_archive.ps1"
        check_script.write_text(script, encoding="utf-8-sig")
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", str(check_script)],
            capture_output=True, text=True, timeout=30, **processes.quiet_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        expected = "old archive" if cache_matches else "new archive"
        assert (tmp_path / "deno.zip").read_text() == expected

    def test_each_component_knows_where_to_look(self):
        """Ключевое требование: свежую версию есть где спросить.

        Без этого поля компонент застывает на той версии, которую однажды
        вписали руками, — а человек получает прошлогодний FFmpeg. Застыть
        можно только нарочно: поле «закреплён» с причиной.
        """
        blind = [
            item["name"] for item in manifest()["components"]
            if not item.get("свежее") and not str(item.get("закреплён") or "").strip()
        ]

        assert blind == [], f"неоткуда узнать о свежей версии: {blind}"

    def test_the_builder_asks_by_default(self):
        source = BUILDER.read_text(encoding="utf-8")

        assert "fetch_components.ps1\") -Fresh" in source, "сборка не спрашивает"
        assert "$KeepComponents" in source, "нет способа собрать без сети"

    def test_the_fetcher_requires_the_publishers_digest_for_a_new_version(self):
        """Новая версия без SHA-256 не превращается в исполняемый файл."""
        source = FETCHER.read_text(encoding="utf-8")

        assert "$asset.digest" in source
        assert "$component.sha256 = $found.sha256" in source
        assert "$script:accepting" not in source


class TestNothingIsLeftForTheUserToDownload:
    def test_the_installer_carries_every_component(self):
        """Ключевое требование: офлайн-установка полная.

        Каждый компонент манифеста должен попадать в сборку. Забытый
        означает приложение, которое при первом запуске просит интернет.
        """
        spec = (ROOT / "packaging" / "mda.spec").read_text(encoding="utf-8")

        # Сборка читает список из манифеста целиком: каждому файлу — своё
        # место назначения, а имя ни одного файла в spec не набрано руками.
        assert 'json.loads((ROOT / "packaging" / "components.json")' in spec
        assert 'for entry in component["files"]' in spec
        assert '(VENDOR / entry["target"], component["destination"])' in spec
        for item in manifest()["components"]:
            assert item.get("destination"), f"{item['name']}: не сказано, куда класть"
            for file in item["files"]:
                assert file["target"].split("/")[0] in (item["destination"], item["name"])

    def test_the_build_refuses_without_them(self):
        """Нет компонента — сборка останавливается, а не выпускает половину."""
        spec = (ROOT / "packaging" / "mda.spec").read_text(encoding="utf-8")

        assert "Не найден компонент" in spec
        assert "fetch_components.ps1" in spec
