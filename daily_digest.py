#!/usr/bin/env python3
"""
Vacancy Box Agent 4: Daily Morning Job Digest & Social Pack (daily_digest.py)
"""

from __future__ import annotations

import html
import os
import re
from datetime import date, datetime, timedelta, timezone
import textwrap
from pathlib import Path

import requests
from bs4 import BeautifulSoup
try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None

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

def send_telegram_photo(image_path: str | Path, caption: str = "") -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_CHAT_ID:
        print(f"[WARN] Telegram credentials missing; skipping photo {image_path}")
        return False
    path = Path(image_path)
    if not path.is_file():
        print(f"[WARN] Image not found: {image_path}")
        return False
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    try:
        with path.open("rb") as fh:
            resp = requests.post(
                api_url,
                data={
                    "chat_id": TELEGRAM_ADMIN_CHAT_ID,
                    "caption": caption[:1024],
                    "parse_mode": "HTML",
                },
                files={"photo": (path.name, fh, "image/png")},
                timeout=30,
            )
        return resp.status_code == 200 and bool(resp.json().get("ok"))
    except Exception as exc:
        print(f"[WARN] Telegram photo send failed: {type(exc).__name__}")
        return False

def generate_instagram_story_card(
    active_jobs: list[tuple[date, str, str, str]],
    date_label: str,
    out_path: str = "/tmp/vb_daily_story.png",
) -> str | None:
    if Image is None:
        print("[WARN] Pillow not installed; skipping Instagram Story card.")
        return None

    W, H = 1080, 1920
    img = Image.new("RGB", (W, H), (16, 25, 41))
    draw = ImageDraw.Draw(img)

    for y in range(H):
        r = int(16 + (9 - 16) * (y / H))
        g = int(25 + (15 - 25) * (y / H))
        b = int(41 + (28 - 41) * (y / H))
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    teal = (20, 184, 166)
    draw.rectangle([0, 0, W, 14], fill=teal)
    draw.rectangle([0, H - 14, W, H], fill=teal)

    def _font(size: int, bold: bool = False):
        p = (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        )
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            return ImageFont.load_default()

    f_pill = _font(28, bold=True)
    f_h1 = _font(64, bold=True)
    f_sub = _font(26, bold=False)
    f_num = _font(30, bold=True)
    f_title = _font(30, bold=True)
    f_badge = _font(22, bold=True)
    f_cta = _font(34, bold=True)
    f_cta_sub = _font(24, bold=False)

    brand_txt = "VACANCY BOX"
    bb = draw.textbbox((0, 0), brand_txt, font=f_pill)
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    draw.rounded_rectangle([64, 108, 64 + bw + 48, 108 + bh + 28], radius=28, fill=teal)
    draw.text((88, 120), brand_txt, font=f_pill, fill=(9, 15, 28))

    date_txt = date_label.upper()
    db = draw.textbbox((0, 0), date_txt, font=f_pill)
    dw, dh = db[2] - db[0], db[3] - db[1]
    dx1 = W - 64 - (dw + 48)
    draw.rounded_rectangle([dx1, 108, W - 64, 108 + dh + 28], radius=28, fill=(19, 32, 54), outline=(30, 58, 95), width=2)
    draw.text((dx1 + 24, 120), date_txt, font=f_pill, fill=(94, 234, 212))

    draw.text((64, 198), "TODAY'S TOP", font=f_h1, fill=(248, 250, 252))
    draw.text((64, 272), "GOVT JOB ALERTS", font=f_h1, fill=teal)
    draw.text((64, 360), "Verified Official Notifications  •  Apply Before Last Date", font=f_sub, fill=(148, 163, 184))

    today = datetime.now(IST).date()
    y_start = 436
    card_h = 194
    gap = 18

    for idx, (last_dt, title, total, _link) in enumerate(active_jobs[:6], start=1):
        cy = y_start + (idx - 1) * (card_h + gap)
        draw.rounded_rectangle([64, cy, W - 64, cy + card_h], radius=22, fill=(19, 32, 54), outline=(30, 58, 95), width=2)
        draw.rounded_rectangle([88, cy + 28, 144, cy + 84], radius=14, fill=teal)
        nb = draw.textbbox((0, 0), str(idx), font=f_num)
        draw.text((116 - (nb[2] - nb[0]) // 2, cy + 38), str(idx), font=f_num, fill=(9, 15, 28))

        wrapped = textwrap.wrap(title, width=38)[:2]
        for li, line in enumerate(wrapped):
            draw.text((168, cy + 26 + li * 40), line, font=f_title, fill=(241, 245, 249))

        by = cy + 128
        days_left = (last_dt - today).days
        if days_left <= 3:
            b_txt = f"LAST {days_left} DAYS" if days_left > 0 else "LAST DAY"
            b_fill, b_fg = (220, 38, 38), (255, 255, 255)
        else:
            b_txt = f"LAST DATE: {last_dt.strftime('%d/%m/%Y')}"
            b_fill, b_fg = (30, 41, 59), (203, 213, 225)

        tb = draw.textbbox((0, 0), b_txt, font=f_badge)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        draw.rounded_rectangle([168, by, 168 + tw + 28, by + th + 18], radius=12, fill=b_fill)
        draw.text((182, by + 7), b_txt, font=f_badge, fill=b_fg)

        if total:
            p_txt = f"{total} Posts"
            pb = draw.textbbox((0, 0), p_txt, font=f_badge)
            pw, ph = pb[2] - pb[0], pb[3] - pb[1]
            px = 168 + tw + 44
            draw.rounded_rectangle([px, by, px + pw + 28, by + ph + 18], radius=12, fill=(6, 95, 70), outline=(16, 185, 129), width=1)
            draw.text((px + 14, by + 7), p_txt, font=f_badge, fill=(167, 243, 208))

    draw.rounded_rectangle([64, 1720, W - 64, 1864], radius=24, fill=teal)
    cta1 = "APPLY ONLINE AT VACANCYBOX.IN"
    c1b = draw.textbbox((0, 0), cta1, font=f_cta)
    draw.text(((W - (c1b[2] - c1b[0])) // 2, 1744), cta1, font=f_cta, fill=(9, 15, 28))
    cta2 = "Follow @vacancybox_in  •  Link in Bio / Search on Google"
    c2b = draw.textbbox((0, 0), cta2, font=f_cta_sub)
    draw.text(((W - (c2b[2] - c2b[0])) // 2, 1802), cta2, font=f_cta_sub, fill=(15, 23, 42))

    img.save(out_path, "PNG")
    return out_path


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
    date_label = today.strftime("%d %b %Y")
    story_path = generate_instagram_story_card(active_jobs, date_label)
    if story_path:
        story_caption = (
            f"<b>Today's Top Govt Job Alerts ({date_label})</b>\n"
            f"Apply online at vacancybox.in\n\n"
            f"#SarkariNaukri #GovtJobs2026 #VacancyBox #SarkariResult #LatestJobs"
        )
        if send_telegram_photo(story_path, story_caption):
            print(f"[OK] Sent Instagram Story card ({story_path})")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
