#!/usr/bin/env python3
"""
Vacancy Box Agent 3: Site Health, Expiry & Broken-Link Auditor (site_auditor.py)
"""

from __future__ import annotations

import html
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

WP_URL = os.getenv("WP_URL", "https://vacancybox.in").rstrip("/")
WP_USERNAME = os.getenv("WP_USERNAME", "").strip()
WP_APP_PASSWORD = os.getenv("WP_APP_PASSWORD", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()

REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "12"))
IST = timezone(timedelta(hours=5, minutes=30))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}


def parse_ddmmyyyy(raw: str) -> date | None:
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b", raw or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def safe_url_encode(url: str) -> str:
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme, parts.netloc, quote(parts.path, safe="/:%"), parts.query, parts.fragment))


def check_url_status(url: str) -> int | None:
    if not url or not url.startswith("http"):
        return None
    target = safe_url_encode(url)
    try:
        resp = requests.head(target, headers=HEADERS, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        if resp.status_code in (403, 405, 501):
            resp = requests.get(target, headers=HEADERS, timeout=REQUEST_TIMEOUT, stream=True, allow_redirects=True)
            resp.close()
        return resp.status_code
    except Exception:
        return 0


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


def fetch_published_posts() -> list[dict[str, Any]]:
    auth = (WP_USERNAME, WP_APP_PASSWORD) if (WP_USERNAME and WP_APP_PASSWORD) else None
    resp = requests.get(
        f"{WP_URL}/wp-json/wp/v2/posts",
        params={"per_page": 100, "status": "publish"},
        headers=HEADERS,
        auth=auth,
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


def main() -> int:
    today = datetime.now(IST).date()
    posts = fetch_published_posts()
    print(f"[INFO] Auditing {len(posts)} live WordPress posts (Date: {today.strftime('%d/%m/%Y')})...")

    expiring_soon: list[str] = []
    expired_posts: list[str] = []
    broken_links: list[str] = []
    seo_issues: list[str] = []

    for item in posts:
        pid = item.get("id")
        title = html.unescape(BeautifulSoup(item.get("title", {}).get("rendered", ""), "html.parser").get_text(" ", strip=True))
        short_title = title[:55] + ("..." if len(title) > 55 else "")
        edit_url = f"{WP_URL}/wp-admin/post.php?post={pid}&action=edit"
        meta = item.get("meta", {}) if isinstance(item.get("meta"), dict) else {}

        last_dt = parse_ddmmyyyy(str(meta.get("vb_last_date", "")))
        if last_dt:
            days_left = (last_dt - today).days
            if days_left < 0:
                expired_posts.append(f'• <a href="{edit_url}">{html.escape(short_title)}</a> (Closed: {last_dt.strftime("%d/%m/%Y")})')
            elif days_left <= 3:
                expiring_soon.append(f'• <a href="{edit_url}">{html.escape(short_title)}</a> ({days_left}d left — {last_dt.strftime("%d/%m/%Y")})')

        for field_label, key in (("Apply", "vb_apply_url"), ("PDF", "vb_pdf_url"), ("Admit", "vb_admit_url"), ("Result", "vb_result_url")):
            url_val = str(meta.get(key, "")).strip()
            if url_val.startswith("http"):
                code = check_url_status(url_val)
                if code is not None and (code == 404 or code >= 500):
                    broken_links.append(f'• <a href="{edit_url}">{html.escape(short_title)}</a> — {field_label} HTTP {code}')

        missing: list[str] = []
        if not item.get("featured_media"):
            missing.append("No Banner")
        if not str(meta.get("_yoast_wpseo_focuskw", "")).strip():
            missing.append("No FocusKW")
        if not str(meta.get("_yoast_wpseo_metadesc", "")).strip():
            missing.append("No MetaDesc")
        body_text = BeautifulSoup(item.get("content", {}).get("rendered", ""), "html.parser").get_text(" ", strip=True)
        if not str(meta.get("vb_short_info", "")).strip() and len(body_text) > 100:
            missing.append("Legacy Body")
        if missing:
            seo_issues.append(f'• <a href="{edit_url}">{html.escape(short_title)}</a> ({", ".join(missing)})')

    lines = [
        f"🩺 <b>Vacancy Box Daily Site Audit ({today.strftime('%d/%m/%Y')})</b>",
        f"📊 <b>Live Posts Audited:</b> {len(posts)}",
        "",
    ]
    if expiring_soon:
        lines.append(f"⏳ <b>Closing Soon (≤3 Days): {len(expiring_soon)}</b>")
        lines.extend(expiring_soon[:8])
        lines.append("")
    if expired_posts:
        lines.append(f"🔴 <b>Expired Last Date: {len(expired_posts)}</b>")
        lines.extend(expired_posts[:8])
        lines.append("")
    if broken_links:
        lines.append(f"💥 <b>Broken Links (404/5xx): {len(broken_links)}</b>")
        lines.extend(broken_links[:8])
        lines.append("")
    if seo_issues:
        lines.append(f"🛠️ <b>SEO / Banner Cleanup Needed: {len(seo_issues)}</b>")
        lines.extend(seo_issues[:8])
        lines.append("")
    if not (expiring_soon or expired_posts or broken_links or seo_issues):
        lines.append("✅ All live posts passed expiry, link, banner, and SEO checks!")

    report = "\n".join(lines).strip()
    print(f"[INFO] Audit complete -> Expiring: {len(expiring_soon)} | Expired: {len(expired_posts)} | Broken: {len(broken_links)} | SEO Issues: {len(seo_issues)}")
    send_telegram_admin(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
