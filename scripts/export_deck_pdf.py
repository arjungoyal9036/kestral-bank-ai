"""Render the presentation slides (docs/presentation/deck) to a 16:9 PDF with headless Chrome.

Usage: python scripts/export_deck_pdf.py <output.pdf>
Slide images are referenced in the deck by uploaded-asset ids; they map to the local copies below.
"""
import json, pathlib, re, sys
from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parents[1]
DECK = ROOT / "docs" / "presentation" / "deck" / "project"
SCREENS = ROOT / "docs" / "presentation" / "screens"
OUT = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "Deliverable Output" / "Presentation.pdf"
IMAGES = {
    "304d9332743ff33fba1bb5e1e4c5f37a": "final-ingest.png",
    "e7b80576432543126b2573c6c7ea62e0": "final-chat.png",
    "495c302d59315c2b63ce9d4597ace3fe": "final-governance.png",
    "5e064c30ab8acec0b322fcef50b46070": "final-system.png",
}
# Line icons (24px grid) standing in for the deck tool's built-in icon set.
ICONS = {
    "Book": '<path d="M4 4.5A2.5 2.5 0 0 1 6.5 2H20v17H6.5A2.5 2.5 0 0 0 4 21.5z"/><path d="M4 21.5A2.5 2.5 0 0 1 6.5 19H20v3H6.5"/>',
    "Search": '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>',
    "Trust": '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
    "Chart": '<path d="M3 3v18h18"/><path d="M7 15l4-4 3 3 5-6"/>',
    "Lock": '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    "Settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
}

deck = json.loads((DECK / "deck.json").read_text(encoding="utf-8"))
fonts = "".join(f'<link rel="stylesheet" href="{f["href"]}">' for f in deck["faces"].values())
css = (DECK / "deck.css").read_text(encoding="utf-8")
slides = []
for sid in deck["order"]:
    html = (DECK / "slides" / f"{sid}.html").read_text(encoding="utf-8")
    html = re.sub(r"<aside>.*?</aside>", "", html, flags=re.S)  # speaker notes are not printed
    for blob, name in IMAGES.items():
        html = html.replace(f"/_blob/{blob}", (SCREENS / name).as_uri())
    html = re.sub(r'<x-icon name="(\w+)"></x-icon>',
                  lambda m: f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
                            f'stroke-linecap="round" stroke-linejoin="round">{ICONS[m.group(1)]}</svg>', html)
    html = re.sub(r'<x-shape kind="([\w-]+)"(?: class="([^"]*)")?></x-shape>',
                  lambda m: f'<div class="xshape {m.group(1)} {m.group(2) or ""}"></div>', html)
    assert "/_blob/" not in html and "<x-icon" not in html and "<x-" not in html, sid
    slides.append(html)

# Base rules the deck tool applies before the deck's own CSS (see the tool's format reference):
# no default margins, its default type sizes, table hairlines and cell padding.
BASE = """
h1, h2, h3, p { margin: 0; }
h1 { font-size: 96px; font-weight: 600; } h2 { font-size: 64px; font-weight: 600; }
h3 { font-size: 44px; font-weight: 600; } p { font-size: 32px; font-weight: 400; }
table { border-collapse: collapse; }
th, td { padding: .35em .6em; text-align: left; vertical-align: top; border-bottom: 1px solid rgba(15,23,42,.14); }
th { font-weight: 600; border-bottom: 2px solid rgba(15,23,42,.28); }
section.dark th, section.dark td { border-color: rgba(255,255,255,.22); }
.xshape { display: block; flex: none; }
.xshape.arrow-right { clip-path: polygon(0 32%, 60% 32%, 60% 0, 100% 50%, 60% 100%, 60% 68%, 0 68%); }
.xshape.arrow-left { clip-path: polygon(100% 32%, 40% 32%, 40% 0, 0 50%, 40% 100%, 40% 68%, 100% 68%); }
.xshape.arrow-down { clip-path: polygon(32% 0, 68% 0, 68% 60%, 100% 60%, 50% 100%, 0 60%, 32% 60%); }
.xshape.arrow-up { clip-path: polygon(32% 100%, 68% 100%, 68% 40%, 100% 40%, 50% 0, 0 40%, 32% 40%); }
.xshape.ellipse { border-radius: 50%; }
"""
page = f"""<!doctype html><html><head><meta charset="utf-8">{fonts}<style>{BASE}{css}
@page {{ size: 1920px 1080px; margin: 0; }}
html, body {{ margin: 0; padding: 0; }}
section {{ width: 1920px; height: 1080px; position: relative; overflow: hidden; break-after: page; }}
.ico-box svg {{ width: 34px; height: 34px; color: var(--teal); }}
section.dark .ico-box svg {{ color: var(--teal-lt); }}
.rise, .fade {{ animation: none !important; opacity: 1 !important; transform: none !important; }}
</style></head><body>{''.join(slides)}</body></html>"""
tmp = ROOT / "Deliverable Output" / ".deck-render.html"
tmp.write_text(page, encoding="utf-8")
with sync_playwright() as p:
    b = p.chromium.launch(channel="chrome")
    pg = b.new_page(viewport={"width": 1920, "height": 1080})
    pg.goto(tmp.as_uri()); pg.wait_for_load_state("networkidle"); pg.evaluate("document.fonts.ready"); pg.wait_for_timeout(800)
    over = pg.evaluate("""[...document.querySelectorAll('section')].map((s,i)=>[i+1, s.scrollHeight>1080||s.scrollWidth>1920])
                          .filter(x=>x[1]).map(x=>x[0])""")
    pg.pdf(path=str(OUT), width="1920px", height="1080px", print_background=True)
    for i in (1, 13, 15):  # preview a few pages for checking
        pg.evaluate(f"document.querySelectorAll('section')[{i-1}].scrollIntoView()")
        pg.screenshot(path=str(ROOT / "Deliverable Output" / f".preview-{i:02d}.png"))
    b.close()
tmp.unlink()
print("pages:", len(slides), "overflowing:", over or "none", "->", OUT)
