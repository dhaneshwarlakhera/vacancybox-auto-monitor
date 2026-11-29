#!/usr/bin/env python3
"""
Vacancy Box Agent 5: SEO, Sitemap & Uptime Health Monitor (seo_indexer.py)
"""

from __future__ import annotations

import html
import os
import time
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

WP_URL = os.getenv("WP_URL", "https://vacancybox.in").rstrip("/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()
FORCE_REPORT = os.getenv("GITHUB_EVENT_NAME", "") == "workflow_dispatch"

HEADERS = {"User-Agent": "VacancyBox-SEOAgent/1.0"}


def send_telegram_admin(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_CHAT_ID:
        print(text)
        return False
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            api_url,
            json={
                "chat_id": TELEGRAM_ADMIN_CHAT_ID,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        return resp.status_code == 200 and bool(resp.json().get("ok"))
    except Exception as exc:
        print(f"[WARN] Telegram send failed: {type(exc).__name__}")
        return False


def check_page(url: str) -> tuple[int, float, bool, bool]:
    t0 = time.monotonic()
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        elapsed = round(time.monotonic() - t0, 2)
        if resp.status_code != 200:
            return resp.status_code, elapsed, False, False
        soup = BeautifulSoup(resp.text, "html.parser")
        has_og = bool(soup.find("meta", attrs={"property": "og:image", "content": True}))
        has_faq = "FAQPage" in resp.text
        return resp.status_code, elapsed, has_og, has_faq
    except Exception:
        return 0, round(time.monotonic() - t0, 2), False, False


def main() -> int:
    issues: list[str] = []
    sitemap_summary: list[str] = []

    sm_url = f"{WP_URL}/sitemap_index.xml"
    try:
        r = requests.get(sm_url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            issues.append(f"• Sitemap index HTTP {r.status_code}")
        else:
            root = ET.fromstring(r.content)
            locs = [el.text.strip() for el in root.iter() if el.tag.endswith("loc") and el.text]
            sitemap_summary.append(f"Sitemap Index: OK ({len(locs)} child sitemaps)")
            for child in locs[:6]:
                cr = requests.get(child, headers=HEADERS, timeout=15)
                if cr.status_code != 200:
                    issues.append(f"• Child sitemap HTTP {cr.status_code}: {child}")
                else:
                    croot = ET.fromstring(cr.content)
                    url_count = sum(1 for el in croot.iter() if el.tag.endswith("url"))
                    name = child.rstrip("/").split("/")[-1]
                    sitemap_summary.append(f"  - {name}: {url_count} URLs")
    except Exception as exc:
        issues.append(f"• Sitemap check failed: {type(exc).__name__}")

    key_urls = [
        ("Homepage", f"{WP_URL}/"),
        ("SSC Category", f"{WP_URL}/category/ssc/"),
        ("Rajasthan State", f"{WP_URL}/state/rajasthan/"),
    ]
    page_summary: list[str] = []
    for label, url in key_urls:
        code, elapsed, has_og, _ = check_page(url)
        page_summary.append(f"• {label}: HTTP {code} ({elapsed}s)")
        if code != 200:
            issues.append(f"• {label} returned HTTP {code}")
        elif elapsed > 5.0:
            issues.append(f"• {label} slow response ({elapsed}s)")

    try:
        pr = requests.get(f"{WP_URL}/wp-json/wp/v2/posts", params={"per_page": 3, "status": "publish"}, headers=HEADERS, timeout=15)
        if pr.status_code == 200 and isinstance(pr.json(), list):
            for post in pr.json():
                plink = post.get("link", "")
                if not plink:
                    continue
                code, elapsed, has_og, has_faq = check_page(plink)
                slug = plink.rstrip("/").split("/")[-1][:35]
                page_summary.append(f"• /{slug}/: HTTP {code} ({elapsed}s | OG:{'Y' if has_og else 'N'} | FAQ:{'Y' if has_faq else 'N'})")
                if code != 200:
                    issues.append(f"• Post /{slug}/ HTTP {code}")
    except Exception as exc:
        issues.append(f"• Latest posts check failed: {type(exc).__name__}")

    print("[INFO] SEO & Uptime summary:")
    for line in sitemap_summary + page_summary:
        print(" ", line)
    print(f"[INFO] Issues detected: {len(issues)}")

    if issues or FORCE_REPORT:
        header = "🚨 <b>Vacancy Box SEO &amp; Uptime Alert</b>" if issues else "✅ <b>Vacancy Box SEO &amp; Sitemap Health: All Green</b>"
        msg_lines = [header, ""]
        if issues:
            msg_lines.append("<b>Issues Found:</b>")
            msg_lines.extend(html.escape(i) for i in issues)
            msg_lines.append("")
        msg_lines.append("<b>Sitemaps:</b>")
        msg_lines.extend(html.escape(s) for s in sitemap_summary)
        msg_lines.append("")
        msg_lines.append("<b>Live Checks:</b>")
        msg_lines.extend(html.escape(p) for p in page_summary)
        send_telegram_admin("\n".join(msg_lines))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
