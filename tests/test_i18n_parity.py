"""i18n: наборы ключей и {плейсхолдеры} должны совпадать во всех языках."""
import re
import tomllib
from pathlib import Path

_LANGS = ("ru", "en", "uk")
_DIR = Path(__file__).resolve().parent.parent / "languages"


def _load(lang: str) -> dict:
    with open(_DIR / f"{lang}.toml", "rb") as f:
        return tomllib.load(f)


def _placeholders(s: str) -> list[str]:
    return sorted(re.findall(r"\{[^}]*\}", s))


def test_key_sets_identical() -> None:
    data = {l: set(_load(l)) for l in _LANGS}
    assert data["ru"] == data["en"], data["ru"] ^ data["en"]
    assert data["ru"] == data["uk"], data["ru"] ^ data["uk"]


def test_placeholders_match_across_languages() -> None:
    data = {l: _load(l) for l in _LANGS}
    base = data["ru"]
    for key, val in base.items():
        ref = _placeholders(val)
        for lang in ("en", "uk"):
            assert _placeholders(data[lang][key]) == ref, f"{lang}:{key}"
