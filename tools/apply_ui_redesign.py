#!/usr/bin/env python3
"""Adds the compact-UI stylesheet/script includes to static/index.html (safe to run repeatedly, replaces older versions)."""
import re
from pathlib import Path

p = Path(__file__).resolve().parent.parent / "static" / "index.html"
html = p.read_text(encoding="utf-8")
html = re.sub(r'<link[^>]*ui-compact\.css[^>]*>\s*', "", html)
html = re.sub(r'<script[^>]*ui-compact\.js[^>]*></script>\s*', "", html)
html = html.replace("</head>", '<link rel="stylesheet" href="/static/ui-compact.css?v=3">\n</head>', 1)
html = html.replace("</body>", '<script src="/static/ui-compact.js?v=3"></script>\n</body>', 1)
p.write_text(html, encoding="utf-8")
print("Done:", p)
