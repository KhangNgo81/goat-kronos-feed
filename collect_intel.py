#!/usr/bin/env python3
"""
GOAT News & Socials Feed Collector ($0/month, pure Python stdlib).

Decoupled from `run_kronos.py` (AI Forecast Bot) so News & Socials never break
when the forecast model script or schedule changes.

Outputs:
  - social-vip.json : VIP KOLs & Whale social headlines (Google News RSS)
  - tree-wire.json  : Real-time X (Twitter) / Tree News wire mirror
"""

import argparse
import html as html_lib
import json
import re
import time
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, List

USER_AGENT = "Mozilla/5.0 (compatible; GOAT-Hub/1.0)"
TIMEOUT_SEC = 12.0


def _http_get_text(url: str, timeout: float = TIMEOUT_SEC) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _clean_xml_text(raw: str) -> str:
    s = re.sub(r"<!\[CDATA\[([\s\S]*?)\]\]>", r"\1", raw)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def collect_vip_social_rss() -> List[dict]:
    queries = [
        '("Elon Musk" OR "Donald Trump" OR "Changpeng Zhao" OR "CZ" OR "Vitalik Buterin" OR "Michael Saylor") (crypto OR bitcoin OR dogecoin OR ethereum OR bnb)',
        '("Arthur Hayes" OR "Brian Armstrong" OR "Justin Sun" OR "Anatoly Yakovenko") (crypto OR bitcoin OR solana OR tron OR coinbase)',
    ]
    seen = set()
    items: List[dict] = []
    for q in queries:
        try:
            qs = urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
            text = _http_get_text(f"https://news.google.com/rss/search?{qs}")
            for block in re.findall(r"<item[\s\S]*?</item>", text, flags=re.I)[:22]:
                tm = re.search(r"<title[^>]*>([\s\S]*?)</title>", block, flags=re.I)
                lm = re.search(r"<link[^>]*>([\s\S]*?)</link>", block, flags=re.I)
                dm = re.search(r"<pubDate[^>]*>([\s\S]*?)</pubDate>", block, flags=re.I)
                sm = re.search(r"<source[^>]*>([\s\S]*?)</source>", block, flags=re.I)
                title = _clean_xml_text(tm.group(1)) if tm else ""
                link = _clean_xml_text(lm.group(1)) if lm else ""
                source = _clean_xml_text(sm.group(1)) if sm else "X / Social"
                if not title or not link.startswith("http"):
                    continue
                dash = title.rfind(" - ")
                if dash > 25 and len(title) - dash < 42:
                    if not sm:
                        source = title[dash + 3 :].strip()
                    title = title[:dash].strip()
                key = re.sub(r"[^a-z0-9]", "", title.lower())[:40]
                if not key or key in seen:
                    continue
                seen.add(key)
                pub_ms = int(time.time() * 1000)
                if dm:
                    try:
                        pub_ms = int(parsedate_to_datetime(_clean_xml_text(dm.group(1))).timestamp() * 1000)
                    except Exception:
                        pass
                items.append(
                    {
                        "title": title,
                        "link": link,
                        "description": "",
                        "pubDateMs": pub_ms,
                        "source": source,
                    }
                )
        except Exception as exc:
            print(f"[social-vip] query error (non-fatal): {exc}", flush=True)
            continue
    items.sort(key=lambda x: x["pubDateMs"], reverse=True)
    return items[:36]


def collect_tree_wire() -> List[Any]:
    text = _http_get_text("https://news.treeofalpha.com/api/news?limit=30")
    rows = json.loads(text)
    if isinstance(rows, list):
        return rows[:30]
    return []


def _write_json_atomic(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect News & Socials VIP + Tree Wire feeds")
    parser.add_argument("--out-dir", default="data", help="Output directory for social-vip.json and tree-wire.json")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        vip_items = collect_vip_social_rss()
        _write_json_atomic(
            out_dir / "social-vip.json",
            {"items": vip_items, "updatedAt": int(time.time() * 1000)},
        )
        print(f"[social-vip] Saved {len(vip_items)} VIP headlines", flush=True)
    except Exception as exc:
        print(f"[social-vip] non-fatal: {exc}", flush=True)

    try:
        rows = collect_tree_wire()
        if len(rows) > 0:
            _write_json_atomic(out_dir / "tree-wire.json", rows)
            print(f"[tree-wire] Saved {len(rows)} live Tree News / X items", flush=True)
    except Exception as exc:
        print(f"[tree-wire] non-fatal: {exc}", flush=True)


if __name__ == "__main__":
    main()
