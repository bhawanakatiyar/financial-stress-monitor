"""Render reels.json into the Content section of index.html.

Fills <!--SNAP:content-->...<!--/SNAP--> with one card per reel (so search engines see them without JavaScript)
and <!--SNAP:content-ld-->...<!--/SNAP--> (in <head>) with a schema.org ItemList of the reels.
"""
import html
import json
import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "index.html"


def nice(d):
    return date.fromisoformat(d).strftime("%b %-d, %Y")


def card(r, topics):
    e = html.escape
    return (f'<li class="reel" data-topic="{e(r["topic"])}"><a href="{e(r["url"])}" target="_blank" rel="noopener" data-loc="content">'
            f'<p class="rm"><time datetime="{e(r["date"])}">{nice(r["date"])}</time> · {e(topics[r["topic"]])}</p>'
            f'<h3>{e(r["title"])}</h3><p class="rd">{e(r["description"])}</p>'
            f'<span class="rw">Watch on Instagram <span aria-hidden="true">↗</span></span></a></li>')


def main():
    data = json.loads((ROOT / "reels.json").read_text())
    topics, reels = data["topics"], sorted(data["reels"], key=lambda r: r["date"], reverse=True)
    for r in reels:
        assert r["topic"] in topics, f'Unknown topic {r["topic"]!r} for {r["url"]}'
    cards = "".join(card(r, topics) for r in reels)
    ld = {"@context": "https://schema.org", "@type": "ItemList", "name": "Theta Vega Works reels",
          "itemListElement": [{"@type": "ListItem", "position": i + 1, "item": {
              "@type": "CreativeWork", "name": r["title"], "description": r["description"], "url": r["url"],
              "datePublished": r["date"], "author": {"@type": "Person", "name": "Theta Vega Works",
                                                  "url": "https://www.instagram.com/theta_vega_works/"}}}
              for i, r in enumerate(reels)]}
    page = PAGE.read_text()
    for key, val in (("content", cards), ("content-ld", '<script type="application/ld+json">\n' + json.dumps(ld, ensure_ascii=False, indent=1) + "\n</script>")):
        page, n = re.subn(rf"<!--SNAP:{key}-->.*?<!--/SNAP-->", lambda m: f"<!--SNAP:{key}-->{val}<!--/SNAP-->", page, flags=re.S)
        assert n == 1, f"marker {key} found {n} times"
    PAGE.write_text(page)
    print(f"Content: {len(reels)} reels")


if __name__ == "__main__":
    main()
