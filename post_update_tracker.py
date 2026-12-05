#!/usr/bin/env python3
"""
Agent 6 — Vacancy Box Live Post Update Tracker (post_update_tracker.py)

Tracks ONLY published posts on vacancybox.in and checks their official source portals
for updates (Corrigendum, Date Extension, Exam Date, Admit Card, Answer Key, Result).
Sends alerts via a dedicated 2nd Telegram Bot (TELEGRAM_UPDATE_BOT_TOKEN) so live-post
updates never mix with new job drafts from Agent 1 (monitor.py).
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

WP_URL = os.environ.get("WP_URL", "https://vacancybox.in").rstrip("/")
WP_USERNAME = os.environ.get("WP_USERNAME", "").strip()
WP_APP_PASSWORD = os.environ.get("WP_APP_PASSWORD", "").strip()

TELEGRAM_UPDATE_BOT_TOKEN = os.environ.get("TELEGRAM_UPDATE_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()

TRACKING_MAX_AGE_DAYS = int(os.environ.get("TRACKING_MAX_AGE_DAYS", "270"))
MAX_WORKERS = int(os.environ.get("TRACKER_MAX_WORKERS", "10"))
REQUEST_TIMEOUT = int(os.environ.get("TRACKER_REQUEST_TIMEOUT", "20"))
MAX_ALERTS_PER_RUN = int(os.environ.get("TRACKER_MAX_ALERTS_PER_RUN", "15"))

ROOT_DIR = Path(__file__).resolve().parent
PORTALS_FILE = ROOT_DIR / "portals.json"
STATE_FILE = ROOT_DIR / "post_updates_state.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

STOPWORDS = {
    "recruitment", "vacancy", "vacancies", "notification", "apply", "online",
    "offline", "posts", "post", "govt", "government", "india", "indian",
    "limited", "ltd", "board", "commission", "department", "ministry",
    "national", "state", "central", "institute", "university", "college",
    "office", "directorate", "corporation", "authority", "services", "service",
    "contractual", "regular", "direct", "walk", "walk-in", "2024", "2025",
    "2026", "2027", "2028", "for", "and", "the", "of", "in", "to", "at",
    "by", "from", "with", "under", "on", "new", "latest", "job", "jobs",
    "form", "details", "check", "eligibility", "salary", "date", "dates",
    "exam", "syllabus", "pattern", "advt", "advertisement", "no",
}

UPDATE_CATEGORIES: list[tuple[str, str, list[str]]] = [
    (
        "RESULT / MERIT LIST",
        "🏆",
        [
            "final result", "result", "merit list", "shortlisted", "selected candidates",
            "selection list", "provisional list", "cut off", "cutoff", "scorecard",
            "score card", "marks", "panel", "waitlist", "wait list",
        ],
    ),
    (
        "ANSWER KEY",
        "🔑",
        [
            "answer key", "provisional key", "final key", "response sheet",
            "objection tracker", "challenge answer",
        ],
    ),
    (
        "ADMIT CARD / EXAM DATE",
        "🎫",
        [
            "admit card", "call letter", "hall ticket", "e-admit", "exam date",
            "exam schedule", "examination schedule", "test schedule", "city intimation",
            "exam city", "interview schedule", "interview date", "dv schedule",
            "document verification", "skill test", "trade test", "pet/pst",
            "walk-in", "personal assessment",
        ],
    ),
    (
        "DATE EXTENDED",
        "📅",
        [
            "last date extended", "date extended", "extension of last date",
            "extended upto", "extended till", "re-open", "reopen", "rescheduled",
            "postponed", "revised date",
        ],
    ),
    (
        "CORRIGENDUM / NOTICE",
        "📝",
        [
            "corrigendum", "addendum", "amendment", "clarification", "revised",
            "modification", "cancellation", "cancelled", "important notice",
            "notice regarding", "errata", "vacancy revised",
        ],
    ),
]


def normalize_domain(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower().strip()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def normalize_url(url: str) -> str:
    return unquote((url or "").strip()).rstrip("/").lower()


def clean_advt_no(raw: str) -> str:
    if not raw:
        return ""
    s = html.unescape(raw).strip()
    s = re.sub(r"\(\s*dated[^)]*\)", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"^(advt\.?\s*no\.?\s*[:\-]?\s*)", "", s, flags=re.IGNORECASE).strip()
    return s


def advt_canonical(raw: str) -> str:
    cleaned = clean_advt_no(raw).lower()
    return re.sub(r"[^a-z0-9]+", "", cleaned)


def extract_keywords(text: str) -> set[str]:
    clean = html.unescape(text or "").lower()
    tokens = re.findall(r"[a-z0-9]{3,}", clean)
    return {t for t in tokens if t not in STOPWORDS and not t.isdigit()}


def parse_ddmmyyyy(date_str: str) -> datetime | None:
    if not date_str:
        return None
    m = re.search(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})", date_str.strip())
    if not m:
        return None
    try:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


def classify_update_type(text: str, url: str) -> tuple[str, str] | None:
    haystack = f"{text} {unquote(url)}".lower()
    for label, emoji, keywords in UPDATE_CATEGORIES:
        for kw in keywords:
            if kw in haystack:
                return label, emoji
    return None


def link_fingerprint(url: str, text: str) -> str:
    key = f"{normalize_url(url)}|{' '.join((text or '').lower().split())[:120]}"
    return hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:16]


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("tracked_posts", {})
                return data
        except Exception as exc:
            print(f"[WARN] Failed to read {STATE_FILE.name}: {exc}")
    return {"tracked_posts": {}, "last_run_utc": ""}


def save_state(state: dict[str, Any]) -> None:
    state["last_run_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    STATE_FILE.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def load_portals_by_domain() -> dict[str, list[str]]:
    by_domain: dict[str, list[str]] = {}
    if not PORTALS_FILE.exists():
        return by_domain
    try:
        raw = json.loads(PORTALS_FILE.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else raw.get("portals", [])
        for item in items:
            if not isinstance(item, dict):
                continue
            url = (item.get("url") or "").strip()
            if not url.startswith("http"):
                continue
            dom = normalize_domain(url)
            if dom:
                by_domain.setdefault(dom, [])
                if url not in by_domain[dom]:
                    by_domain[dom].append(url)
    except Exception as exc:
        print(f"[WARN] Could not load {PORTALS_FILE.name}: {exc}")
    return by_domain


def fetch_published_posts() -> list[dict[str, Any]]:
    auth = (WP_USERNAME, WP_APP_PASSWORD) if (WP_USERNAME and WP_APP_PASSWORD) else None
    posts: list[dict[str, Any]] = []
    page = 1
    while True:
        try:
            resp = requests.get(
                f"{WP_URL}/wp-json/wp/v2/posts",
                params={"per_page": 100, "page": page, "status": "publish"},
                headers=HEADERS,
                auth=auth,
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code == 400:
                break
            resp.raise_for_status()
            batch = resp.json()
            if not isinstance(batch, list) or not batch:
                break
            posts.extend(batch)
            total_pages = int(resp.headers.get("X-WP-TotalPages", "1"))
            if page >= total_pages:
                break
            page += 1
        except Exception as exc:
            print(f"[ERROR] WordPress fetch failed (page {page}): {exc}")
            break
    return posts


def build_tracked_post_targets(
    raw_posts: list[dict[str, Any]],
    portals_by_domain: dict[str, list[str]],
) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=TRACKING_MAX_AGE_DAYS)
    targets: list[dict[str, Any]] = []

    for item in raw_posts:
        post_id = item.get("id")
        if not post_id:
            continue

        date_gmt = item.get("date_gmt") or item.get("date") or ""
        try:
            pub_dt = datetime.fromisoformat(date_gmt.replace("Z", "+00:00"))
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            if pub_dt < cutoff:
                continue
        except Exception:
            pass

        meta = item.get("meta", {}) if isinstance(item.get("meta"), dict) else {}
        title = html.unescape((item.get("title") or {}).get("rendered", "")).strip()
        post_link = (item.get("link") or "").strip()

        advt_raw = str(meta.get("vb_advt_no", "") or "").strip()
        org_name = str(meta.get("vb_org_name") or meta.get("vb_org") or "").strip()
        last_date_str = str(meta.get("vb_last_date", "") or "").strip()
        official_url = str(meta.get("vb_official_url", "") or "").strip()
        apply_url = str(meta.get("vb_apply_url", "") or "").strip()
        pdf_url = str(meta.get("vb_pdf_url", "") or "").strip()
        result_url = str(meta.get("vb_result_url", "") or "").strip()

        last_dt = parse_ddmmyyyy(last_date_str)
        if result_url and last_dt and last_dt < (now - timedelta(days=45)):
            continue

        known_urls = {
            normalize_url(u) for u in (official_url, apply_url, pdf_url, result_url) if u
        }

        domains: set[str] = set()
        scan_urls: list[str] = []

        for u in (official_url, apply_url, pdf_url):
            if not u.startswith("http"):
                continue
            dom = normalize_domain(u)
            if dom and dom not in {"forms.gle", "docs.google.com", "drive.google.com"}:
                domains.add(dom)
            lower_u = u.lower()
            if not lower_u.endswith(".pdf") and "download-advertisement-document" not in lower_u:
                if dom not in {"forms.gle", "docs.google.com", "drive.google.com"}:
                    if u not in scan_urls:
                        scan_urls.append(u)

        for dom in list(domains):
            for p_url in portals_by_domain.get(dom, [])[:4]:
                if p_url not in scan_urls:
                    scan_urls.append(p_url)

        if not scan_urls:
            continue

        advt_clean = clean_advt_no(advt_raw)
        advt_canon = advt_canonical(advt_raw)
        keywords = extract_keywords(f"{title} {org_name}")

        targets.append(
            {
                "post_id": int(post_id),
                "title": title,
                "link": post_link,
                "edit_url": f"{WP_URL}/wp-admin/post.php?post={post_id}&action=edit",
                "advt_raw": advt_raw,
                "advt_clean": advt_clean,
                "advt_canon": advt_canon if len(advt_canon) >= 5 else "",
                "org_name": org_name,
                "last_date": last_date_str,
                "domains": domains,
                "known_urls": known_urls,
                "scan_urls": scan_urls[:6],
                "keywords": keywords,
            }
        )

    return targets


def scrape_page_links(url: str) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    try:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        except requests.exceptions.SSLError:
            resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT, verify=False)
        if resp.status_code >= 400:
            return links
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "pdf" in ctype or "octet-stream" in ctype:
            return links

        soup = BeautifulSoup(resp.text, "html.parser")
        seen_local: set[str] = set()
        for a in soup.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            abs_url = urljoin(url, href)
            if not abs_url.startswith("http"):
                continue

            text = " ".join(a.get_text(" ", strip=True).split())
            if len(text) < 12 or text.lower() in {"click here", "download", "view", "pdf", "link", "notice"}:
                parent = a.find_parent(["tr", "li", "div", "p"])
                if parent:
                    ctx = " ".join(parent.get_text(" ", strip=True).split())
                    if ctx and len(ctx) <= 260:
                        text = ctx
                    elif ctx:
                        text = ctx[:260]

            if not text:
                continue

            fp = link_fingerprint(abs_url, text)
            if fp in seen_local:
                continue
            seen_local.add(fp)
            links.append({"url": abs_url, "text": text, "fp": fp, "source_page": url})
    except Exception as exc:
        print(f"[WARN] Scrape failed for {url}: {exc}")
    return links


def match_link_to_post(link: dict[str, str], post: dict[str, Any]) -> dict[str, Any] | None:
    norm_u = normalize_url(link["url"])
    if norm_u in post["known_urls"]:
        return None

    text = link["text"]
    url = link["url"]
    haystack_canon = re.sub(r"[^a-z0-9]+", "", f"{text} {unquote(url)}".lower())

    update_info = classify_update_type(text, url)
    advt_canon = post["advt_canon"]

    if advt_canon and advt_canon in haystack_canon:
        label, emoji = update_info if update_info else ("LIVE POST UPDATE", "🔄")
        return {
            "match_reason": f"Matched Advt. No. ({post['advt_clean']})",
            "update_type": label,
            "emoji": emoji,
            "link": link,
        }

    if update_info:
        link_dom = normalize_domain(url) or normalize_domain(link["source_page"])
        if link_dom in post["domains"] or normalize_domain(link["source_page"]) in post["domains"]:
            link_kws = extract_keywords(f"{text} {unquote(url)}")
            overlap = link_kws & post["keywords"]
            if len(overlap) >= 2:
                label, emoji = update_info
                return {
                    "match_reason": f"Update keyword + matched terms ({', '.join(sorted(list(overlap))[:4])})",
                    "update_type": label,
                    "emoji": emoji,
                    "link": link,
                }

    return None


def send_update_telegram(post: dict[str, Any], match: dict[str, Any]) -> bool:
    if not TELEGRAM_UPDATE_BOT_TOKEN or not TELEGRAM_ADMIN_CHAT_ID:
        print(
            "[INFO] TELEGRAM_UPDATE_BOT_TOKEN or TELEGRAM_ADMIN_CHAT_ID not set — "
            f"skipping Telegram send for Post #{post['post_id']} ({match['update_type']})."
        )
        return False

    link = match["link"]
    advt_line = f"<b>Advt. No.:</b> <code>{html.escape(post['advt_clean'])}</code>\n" if post["advt_clean"] else ""
    last_date_line = ""
    old_date = parse_ddmmyyyy(post.get("last_date", ""))
    date_match = re.search(
        r"(?:last|closing) date[^.;\n]{0,50}?(?:extended|revised)\s+(?:to|till|until|up\s*to)\s*[:–-]?\s*(\d{1,2}[/.-]\d{1,2}[/.-]\d{4})\b",
        link["text"], re.IGNORECASE,
    )
    new_date = parse_ddmmyyyy(date_match.group(1)) if date_match else None
    if old_date and new_date and old_date != new_date:
        last_date_line = f"📅 साइट पर दर्ज → नोटिस में नई तारीख: {old_date:%d/%m/%Y} → {new_date:%d/%m/%Y}\n"
    elif new_date:
        last_date_line = f"📅 नोटिस में अंतिम तारीख: {new_date:%d/%m/%Y}\n"
    elif old_date:
        last_date_line = f"📅 साइट पर दर्ज अंतिम तारीख: {old_date:%d/%m/%Y}\n"

    msg = (
        f"{match['emoji']} <b>{html.escape(match['update_type'])} · {html.escape(post.get('org_name') or 'VacancyBox')}</b>\n\n"
        f"<b>Live Post:</b> <a href=\"{html.escape(post['link'])}\">{html.escape(post['title'])}</a> "
        f"(ID #{post['post_id']})\n"
        f"{advt_line}"
        f"{last_date_line}"
        f"<b>Match Basis:</b> {html.escape(match['match_reason'])}\n\n"
        f"<b>New Official Notice:</b>\n"
        f"• {html.escape(link['text'][:220])}\n"
        f"• <a href=\"{html.escape(link['url'])}\">Open Official Notice / PDF</a>\n\n"
        f"✏️ <a href=\"{html.escape(post['edit_url'])}\">Edit Existing Post in WordPress</a>"
    )

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_UPDATE_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_ADMIN_CHAT_ID,
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if resp.status_code == 200:
            return True
        print(f"[WARN] Telegram API error {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        print(f"[WARN] Telegram send exception: {exc}")
    return False


def main() -> int:
    print(f"=== Agent 6: Live Post Update Tracker ({WP_URL}) ===")
    state = load_state()
    tracked_state: dict[str, Any] = state.setdefault("tracked_posts", {})

    portals_by_domain = load_portals_by_domain()
    raw_posts = fetch_published_posts()
    print(f"Fetched {len(raw_posts)} published posts from WordPress.")

    targets = build_tracked_post_targets(raw_posts, portals_by_domain)
    print(f"Active lifecycle posts eligible for update tracking: {len(targets)}")

    if not targets:
        save_state(state)
        return 0

    unique_pages: list[str] = []
    for t in targets:
        for u in t["scan_urls"]:
            if u not in unique_pages:
                unique_pages.append(u)

    print(f"Scanning {len(unique_pages)} unique official portal pages...")
    page_links_map: dict[str, list[dict[str, str]]] = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_map = {executor.submit(scrape_page_links, u): u for u in unique_pages}
        for fut in as_completed(future_map):
            page_url = future_map[fut]
            try:
                page_links_map[page_url] = fut.result()
            except Exception as exc:
                print(f"[WARN] Worker error on {page_url}: {exc}")
                page_links_map[page_url] = []

    alerts_sent = 0
    baselined_count = 0
    new_matches_total = 0

    for post in targets:
        pid_key = str(post["post_id"])
        is_first_time = pid_key not in tracked_state
        entry = tracked_state.setdefault(
            pid_key,
            {
                "title": post["title"],
                "advt_no": post["advt_clean"],
                "seen_fps": [],
                "baselined_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
        entry["title"] = post["title"]
        entry["advt_no"] = post["advt_clean"]
        seen_fps: set[str] = set(entry.get("seen_fps", []))

        post_matches: list[dict[str, Any]] = []
        for scan_url in post["scan_urls"]:
            for link in page_links_map.get(scan_url, []):
                if link["fp"] in seen_fps:
                    continue
                m = match_link_to_post(link, post)
                if m:
                    post_matches.append(m)
                    seen_fps.add(link["fp"])

        if is_first_time:
            entry["seen_fps"] = sorted(seen_fps)[-300:]
            baselined_count += 1
            print(
                f"[BASELINE] Post #{post['post_id']} ({post['title'][:55]}): "
                f"baselined {len(post_matches)} existing matched link(s)."
            )
            continue

        if post_matches:
            new_matches_total += len(post_matches)
            for m in post_matches:
                if alerts_sent >= MAX_ALERTS_PER_RUN:
                    print("[INFO] Reached MAX_ALERTS_PER_RUN cap; remaining alerts deferred.")
                    break
                print(
                    f"[UPDATE] Post #{post['post_id']} | {m['update_type']} | "
                    f"{m['link']['text'][:80]} -> {m['link']['url']}"
                )
                if send_update_telegram(post, m):
                    alerts_sent += 1

        entry["seen_fps"] = sorted(seen_fps)[-300:]

    save_state(state)
    print(
        f"=== Summary: Tracked={len(targets)} | Baselined={baselined_count} | "
        f"NewUpdates={new_matches_total} | AlertsSent={alerts_sent} ==="
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
