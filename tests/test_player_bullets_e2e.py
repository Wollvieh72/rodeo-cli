"""The player in a real browser: a track's oversized picture bullet is drawn the size of a letter."""
from __future__ import annotations

import os
import struct
import threading
import zlib
from pathlib import Path

import pytest

from rodeo.player.server import Player, PlayerConfig, make_server

REQUIRED = bool(os.environ.get("RB_E2E_REQUIRED"))
if REQUIRED:
    from playwright import sync_api
else:
    sync_api = pytest.importorskip("playwright.sync_api")


def _png(width: int, height: int) -> bytes:
    """A plain green PNG of the given size."""
    row = b"\x00" + b"\x30\xba\x78" * width

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))


CHAPTER = """---
slug: bullets
title: Bullets
tabs:
- title: Terminal
  type: terminal
  hostname: kvm-host
---
<style>
  ul.big { list-style-image: url('../assets/big.png') }
  ul.small { list-style-image: url('../assets/small.png') }
</style>

<ul class="big"><li>one</li><li>two</li><li>three</li></ul>

<ul class="small"><li>four</li><li>five</li></ul>
"""


@pytest.fixture()
def base(tmp_path: Path):
    track = tmp_path / "track"
    (track / "01-bullets").mkdir(parents=True)
    (track / "01-bullets" / "assignment.md").write_text(CHAPTER)
    (track / "assets").mkdir()
    (track / "assets" / "big.png").write_bytes(_png(271, 145))  # the SMLM workshop's chameleon
    (track / "assets" / "small.png").write_bytes(_png(12, 12))
    cfg = PlayerConfig(track_dir=str(track), state_dir=str(tmp_path / "state"), port=0,
                       home=str(tmp_path), kubeconfig=str(tmp_path / "kc"))
    server = make_server(Player(cfg))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture()
def page(base, monkeypatch):
    if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        import pwd

        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(real_home / ".cache" / "ms-playwright"))
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - any launch failure means no usable browser here
            if REQUIRED:
                raise
            pytest.skip("no Chromium for Playwright: {}".format(exc))
        pg = browser.new_page(viewport={"width": 1300, "height": 900})
        errors: list[str] = []
        pg.on("pageerror", lambda exc: errors.append(str(exc)))
        pg.goto(base + "/")
        yield pg
        browser.close()
        assert errors == [], errors


def test_an_oversized_picture_bullet_is_drawn_the_size_of_a_letter(page):
    page.wait_for_selector("#guideBody ul.big.pic-bullets", state="attached")
    big = page.evaluate("""() => {
      const ul = document.querySelector('#guideBody ul.big'), li = ul.firstElementChild;
      const mark = getComputedStyle(li, '::before');
      return {list: getComputedStyle(ul).listStyleImage, mark: mark.backgroundImage,
              h: parseFloat(mark.height), font: parseFloat(getComputedStyle(li).fontSize)};
    }""")
    assert big["list"] == "none"
    assert big["mark"].endswith('/assets/big.png")')
    assert big["h"] <= 1.2 * big["font"]
    # A picture already the size of the text stays a real list bullet.
    page.wait_for_timeout(300)
    small = page.evaluate("""() => {
      const ul = document.querySelector('#guideBody ul.small');
      return {fitted: ul.classList.contains('pic-bullets'), list: getComputedStyle(ul).listStyleImage};
    }""")
    assert small["fitted"] is False
    assert small["list"].endswith('/assets/small.png")')
