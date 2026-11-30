#!/usr/bin/env python3
"""
Vacancy Box Agent 4: Daily Morning Job Digest & Social Pack (daily_digest.py)
"""

from __future__ import annotations

import html
import os
import re
from datetime import date, datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

WP_URL = os.getenv("WP_URL", "https://vacancybox.in").rstrip("/")
_digest_bot_token = os.environ.get("TELEGRAM_DIGEST_BOT_TOKEN", "").strip()
_fallback_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
if _digest_bot_token:
    TELEGRAM_BOT_TOKEN = _digest_bot_token
    print("[INFO] Using dedicated TELEGRAM_DIGEST_BOT_TOKEN")
elif _fallback_bot_token:
    TELEGRAM_BOT_TOKEN = _fallback_bot_token
    print("[INFO] TELEGRAM_DIGEST_BOT_TOKEN not set; using fallback TELEGRAM_BOT_TOKEN")
else:
    TELEGRAM_BOT_TOKEN = ""
    print("[WARN] Neither TELEGRAM_DIGEST_BOT_TOKEN nor TELEGRAM_BOT_TOKEN is set")
TELEGRAM_ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()

IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {"User-Agent": "VacancyBox-DailyDigest/1.0"}


def parse_ddmmyyyy(raw: str) -> date | None:
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b", raw or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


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


def main() -> int:
    today = datetime.now(IST).date()
    resp = requests.get(
        f"{WP_URL}/wp-json/wp/v2/posts",
        params={"per_page": 100, "status": "publish"},
        headers=HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    posts = resp.json() if isinstance(resp.json(), list) else []

    active_jobs: list[tuple[date, str, str, str]] = []
    for item in posts:
        meta = item.get("meta", {}) if isinstance(item.get("meta"), dict) else {}
        last_dt = parse_ddmmyyyy(str(meta.get("vb_last_date", "")))
        if not last_dt or last_dt < today:
            continue
        title = html.unescape(BeautifulSoup(item.get("title", {}).get("rendered", ""), "html.parser").get_text(" ", strip=True))
        short_title = re.sub(r"\s*[–—-]\s*Apply Online.*$", "", title, flags=re.I).strip()
        total = str(meta.get("vb_total_posts", "")).strip()
        link = item.get("link", "")
        active_jobs.append((last_dt, short_title, total, link))

    active_jobs.sort(key=lambda x: x[0])
    print(f"[INFO] Found {len(active_jobs)} active job forms on {today.strftime('%d/%m/%Y')}.")

    if not active_jobs:
        send_telegram_admin(f"☀️ <b>Vacancy Box Morning Digest ({today.strftime('%d %b %Y')})</b>\nNo active job forms with upcoming last dates found today.")
        return 0

    lines = [
        f"☀️ <b>Sarkari Naukri Daily Digest — {today.strftime('%d %b %Y')}</b>",
        "🔥 <b>Active Online Forms (Apply Before Last Date):</b>",
        "",
    ]
    for idx, (last_dt, title, total, link) in enumerate(active_jobs[:10], start=1):
        days_left = (last_dt - today).days
        badge = "⚡ LAST FEW DAYS" if days_left <= 3 else f"Last Date: {last_dt.strftime('%d/%m/%Y')}"
        posts_txt = f" ({total} Posts)" if total else ""
        lines.append(f"{idx}. <b>{html.escape(title)}</b>{html.escape(posts_txt)}")
        lines.append(f"   📅 {badge} | 🔗 {link}")

    lines.extend([
        "",
        "📢 <b>Follow Vacancy Box for Verified Govt Job Alerts:</b>",
        "🌐 Website: https://vacancybox.in",
        "📲 Telegram: https://t.me/vacancybox_in",
        "💬 WhatsApp: https://whatsapp.com/channel/0029VbEuAC9BKfhwn6tvE213",
        "📸 Instagram: https://www.instagram.com/vacancybox_in",
    ])

    send_telegram_admin("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
