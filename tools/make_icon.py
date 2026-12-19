#!/usr/bin/env python3
"""生成应用图标（256 / 64）：Playwright 渲染 SVG → PNG。"""
import os
from PIL import Image
from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT_DIR = os.path.join(ROOT, "src", "ui", "images")
APP_DIR = os.path.join(ROOT, "src")

HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;padding:0;background:transparent;width:256px;height:256px;overflow:hidden}
svg{display:block}
</style></head><body>
<svg width="256" height="256" viewBox="0 0 256 256" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#2b66ff"/>
      <stop offset="0.5" stop-color="#5373ff"/>
      <stop offset="1" stop-color="#7a55ff"/>
    </linearGradient>
    <radialGradient id="hi" cx="0.22" cy="0.12" r="0.85">
      <stop offset="0" stop-color="#ffffff" stop-opacity="0.34"/>
      <stop offset="0.55" stop-color="#ffffff" stop-opacity="0.05"/>
      <stop offset="1" stop-color="#ffffff" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="arrow" x1="0" y1="1" x2="0" y2="0">
      <stop offset="0" stop-color="#2a5cf0"/>
      <stop offset="1" stop-color="#6b53ff"/>
    </linearGradient>
    <filter id="soft" x="-20%" y="-20%" width="140%" height="150%">
      <feDropShadow dx="0" dy="6" stdDeviation="8" flood-color="#10245e" flood-opacity="0.22"/>
    </filter>
    <clipPath id="rc"><rect x="8" y="8" width="240" height="240" rx="56"/></clipPath>
  </defs>
  <g clip-path="url(#rc)">
    <rect x="8" y="8" width="240" height="240" fill="url(#bg)"/>
    <rect x="8" y="8" width="240" height="240" fill="url(#hi)"/>
    <path d="M8 176 C72 214 184 222 248 178 L248 248 L8 248 Z" fill="#1d3fd6" opacity="0.16"/>
  </g>
  <rect x="8.6" y="8.6" width="238.8" height="238.8" rx="55.4" fill="none" stroke="#ffffff" stroke-opacity="0.22" stroke-width="1.2"/>
  <!-- 云 -->
  <g filter="url(#soft)" fill="#ffffff">
    <circle cx="92" cy="143" r="34"/>
    <circle cx="131" cy="113" r="45"/>
    <circle cx="172" cy="137" r="36"/>
    <rect x="84" y="128" width="120" height="52" rx="26"/>
  </g>
  <!-- 上传箭头 -->
  <g fill="none" stroke="url(#arrow)" stroke-width="13" stroke-linecap="round" stroke-linejoin="round">
    <path d="M128 170 V 104"/>
    <path d="M99 130 L128 101 L157 130"/>
  </g>
</svg></body></html>"""


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp512 = os.path.join(OUT_DIR, "_icon_512.png")
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        pg = b.new_page(viewport={"width": 256, "height": 256}, device_scale_factor=2)
        pg.set_content(HTML)
        pg.wait_for_timeout(200)
        pg.screenshot(path=tmp512, omit_background=True)
        b.close()
    im = Image.open(tmp512).convert("RGBA")
    im256 = im.resize((256, 256), Image.LANCZOS)
    im64 = im.resize((64, 64), Image.LANCZOS)
    im256.save(os.path.join(OUT_DIR, "icon_256.png"))
    im64.save(os.path.join(OUT_DIR, "icon_64.png"))
    im256.save(os.path.join(APP_DIR, "ICON_256.PNG"))
    im256.save(os.path.join(APP_DIR, "ICON.PNG"))
    os.remove(tmp512)
    print("icons ok:", os.path.getsize(os.path.join(OUT_DIR, "icon_256.png")), "bytes")


if __name__ == "__main__":
    main()
