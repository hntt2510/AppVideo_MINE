"""Export full Video Studio UI from app_ui.py into web/ for Vercel static deployment."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
WEB_DIR = ROOT_DIR / "web"
APP_UI_PATH = ROOT_DIR / "app_ui.py"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from market_intelligence.crawl_strategy import get_crawl_config_payload


def extract_html_template(app_ui_text: str) -> str:
    m = re.search(r'^HTML_TEMPLATE\s*=\s*"""\r?\n([\s\S]*?)\r?\n"""\s*$', app_ui_text, flags=re.MULTILINE)
    if not m:
        raise RuntimeError("Could not locate HTML_TEMPLATE triple-quoted literal in app_ui.py")
    return m.group(1)


def build_vercel_web_bundle() -> Path:
    WEB_DIR.mkdir(parents=True, exist_ok=True)

    asset_copies = [
        (ROOT_DIR / "static" / "css" / "dashboard_theme.css", WEB_DIR / "dashboard_theme.css"),
        (ROOT_DIR / "static" / "js" / "autopub_mixin.js", WEB_DIR / "autopub_mixin.js"),
        (ROOT_DIR / "static" / "js" / "insights_mixin.js", WEB_DIR / "insights_mixin.js"),
        (ROOT_DIR / "static" / "js" / "studio_motion.js", WEB_DIR / "studio_motion.js"),
    ]
    for opt_name in ("gsap.min.js", "ScrollTrigger.min.js"):
        opt_src = ROOT_DIR / "static" / "js" / opt_name
        if opt_src.exists():
            asset_copies.append((opt_src, WEB_DIR / opt_name))
    for src, dst in asset_copies:
        if not src.exists():
            raise FileNotFoundError(f"Missing required frontend asset: {src}")
        shutil.copyfile(src, dst)

    app_ui_text = APP_UI_PATH.read_text(encoding="utf-8")
    html = extract_html_template(app_ui_text)

    # Rewrite Flask /static/... paths to Vercel root paths & CDN Vue 3 (no 404 on static Vercel)
    html = html.replace('href="/static/css/dashboard_theme.css"', 'href="/dashboard_theme.css"')
    html = html.replace('src="/static/js/studio_motion.js"', 'src="/studio_motion.js"')
    html = html.replace('src="/static/js/gsap.min.js"', 'src="/gsap.min.js"')
    html = html.replace('src="/static/js/ScrollTrigger.min.js"', 'src="/ScrollTrigger.min.js"')
    html = html.replace(
        '<script src="/static/js/vue.global.js"></script>\n'
        '  <script>\n'
        '    if (typeof Vue === \'undefined\') {\n'
        '      document.write(\'<script src="https://cdnjs.cloudflare.com/ajax/libs/vue/3.4.21/vue.global.prod.js"><\\\\/script>\');\n'
        '    }\n'
        '  </script>',
        '<script src="https://cdnjs.cloudflare.com/ajax/libs/vue/3.4.21/vue.global.prod.js"></script>\n'
        '  <script>\n'
        '    if (typeof Vue === \'undefined\') {\n'
        '      document.write(\'<script src="https://unpkg.com/vue@3/dist/vue.global.prod.js"><\\\\/script>\');\n'
        '    }\n'
        '  </script>',
    )
    html = html.replace('src="/static/js/vue.global.js"', 'src="https://cdnjs.cloudflare.com/ajax/libs/vue/3.4.21/vue.global.prod.js"')
    html = html.replace('src="/static/js/autopub_mixin.js"', 'src="/autopub_mixin.js"')
    html = html.replace('src="/static/js/insights_mixin.js"', 'src="/insights_mixin.js"')

    # Inject Vercel config.js, studio_bridge.js, and initial Threads crawl config before </head>
    crawl_cfg_json = json.dumps(get_crawl_config_payload(), ensure_ascii=False)
    head_inject = (
        '  <script src="/config.js"></script>\n'
        '  <script src="/studio_bridge.js"></script>\n'
        f'  <script>window.__THREADS_CRAWL_CONFIG__ = {crawl_cfg_json};</script>\n'
        '</head>'
    )
    if "</head>" not in html:
        raise RuntimeError("HTML_TEMPLATE missing </head>")
    html = html.replace("</head>", head_inject, 1)

    out_index = WEB_DIR / "index.html"
    out_index.write_text(html, encoding="utf-8", newline="\n")
    return out_index


if __name__ == "__main__":
    out = build_vercel_web_bundle()
    print(f"Exported full Vercel Studio UI to: {out} ({out.stat().st_size} bytes)")
