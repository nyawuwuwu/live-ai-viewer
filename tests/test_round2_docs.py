"""Keep the public setup guides aligned with the model picker's cache and proxy rules."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("guide", ["README.md", "README.en.md", "docs/quickstart-windows.md"])
def test_guides_explain_catalog_cache_and_proxy_scope(guide):
    text = (ROOT / guide).read_text(encoding="utf-8").casefold()
    # Keep each qualification with its feature, without pinning sentence order or punctuation.
    # The visible clear action deletes the saved key; it is not a per-query skip switch.
    assert not re.search(r"仅本次不使用已存密钥|omit the saved key for just this lookup", text)
    sections = re.split(r"\n\s*\n|\n(?=- )", text)
    assert any(
        re.search("未保存|unsaved", section)
        and re.search("内存|memory", section)
        and re.search(r"不(?:写入)?缓存|(?:not|isn['’]t|never) cached", section)
        for section in sections
    ), "Distinguish a draft-key lookup from a reusable cached catalog."
    assert any(
        "fake-ip" in section
        and re.search(r"默认关闭|off by default|disabled by default", section)
        and re.search(r"https\s*(?:域名|domains?)", section)
        for section in sections
    ), "Describe Fake-IP as an opt-in for HTTPS domain lookups only."


def test_windows_guide_shows_a_usable_agy_path():
    guide = (ROOT / "docs/quickstart-windows.md").read_text(encoding="utf-8")
    note = next(line for line in guide.splitlines() if "`agy`" in line and "路径" in line)
    forbidden = set("*?[](){}")
    assert forbidden.issubset(note)
    examples = re.findall(r"`([A-Za-z]:\\[^`\n]+)`", note)
    assert any(path.isprintable() and forbidden.isdisjoint(path) for path in examples)
