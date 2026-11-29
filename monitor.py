#!/usr/bin/env python3
"""
Vacancy Box Auto-Monitor (monitor.py)
- Scans all portals in portals.json + official URLs of active WordPress posts
- Strict noise filtering (blocks tenders, quotations, transfers, RTI, office orders)
- Supports 1-hop Careers/Notices sub-page discovery
- Matches new notices (Corrigendum, Exam Date, Admit Card, Answer Key, Result)
  against existing live WordPress posts using Advt No., Post Codes & Official Domain
- Extracts text from notice PDFs (via pypdf) or detail webpages and enriches alerts
  with structured details using Gemini API (gemini-3.5-flash-lite) with safe fallback
- Sends private Telegram Admin Alerts with structured mini-cards & WP Edit links
"""

from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Configuration (via Environment Variables / GitHub Secrets)
# ---------------------------------------------------------------------------
WP_URL = os.getenv("WP_URL", "https://vacancybox.in").rstrip("/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

PORTALS_FILE = Path(os.getenv("PORTALS_FILE", "portals.json"))
STATE_FILE = Path(os.getenv("STATE_FILE", "seen_notices.json"))

REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "12"))
DOC_FETCH_TIMEOUT = int(os.getenv("DOC_FETCH_TIMEOUT", "15"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "30"))
MAX_NEW_ALERTS_PER_RUN = int(os.getenv("MAX_NEW_ALERTS_PER_RUN", "25"))
MAX_AI_EXTRACTIONS_PER_RUN = int(os.getenv("MAX_AI_EXTRACTIONS_PER_RUN", "15"))
PDF_MAX_BYTES = int(os.getenv("PDF_MAX_BYTES", str(6 * 1024 * 1024)))
PDF_MAX_PAGES = int(os.getenv("PDF_MAX_PAGES", "3"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# ---------------------------------------------------------------------------
# Strict Noise & Job Keyword Filters
# ---------------------------------------------------------------------------
JUNK_KEYWORDS = {
    "login", "sign in", "register", "forgot password", "privacy policy",
    "terms of use", "disclaimer", "sitemap", "contact us", "about us",
    "tender", "e-tender", "e-procurement", "quotation", "niq", "nit",
    "rfp", "rfq", "bid", "bidding", "auction", "expression of interest",
    "eoi", "work order", "contract award", "supply of", "purchase of",
    "hiring of vehicle", "housekeeping", "security services", "canteen",
    "blacklisted", "debarred", "gallery", "photo gallery", "video gallery",
    "rti", "right to information", "feedback", "archive", "screen reader",
    "skip to main", "skip to content", "accessibility", "facebook",
    "twitter", "instagram", "youtube", "linkedin", "whatsapp", "home",
    "back to top", "copyright", "hyperlinking", "help", "faq",
    "citizen charter", "vigilance", "grievance", "annual report",
    "transfer order", "posting order", "seniority list", "gradation list",
    "retirement", "pension", "holiday list", "holidays", "minutes of meeting",
    "office order", "office memorandum", "budget", "audit report",
    "payroll", "medical reimbursement", "gpf", "promotion order",
}

URL_JUNK_KEYWORDS = {
    "tender", "e-tender", "procurement", "quotation", "auction", "rti",
    "gallery", "holiday", "pension", "vigilance", "grievance", "budget",
    "audit", "transfer", "seniority", "annual-report", "annual_report",
}

JOB_KEYWORDS = {
    "recruitment", "vacancy", "vacancies", "advertisement", "advt",
    "notification", "apply online", "online application", "post", "posts",
    "admit card", "call letter", "hall ticket", "e-admit", "exam city",
    "intimation slip", "result", "merit list", "shortlist", "shortlisted",
    "selected", "score card", "scorecard", "cut off", "cutoff", "answer key",
    "objection", "response sheet", "syllabus", "exam date", "examination",
    "schedule", "corrigendum", "addendum", "extended", "last date",
    "interview", "document verification", "dv", "skill test", "typing test",
    "walk-in", "walk in", "apprentice", "admission", "counselling",
    "counseling", "engagement", "fellowship", "trainee", "constable",
    "inspector", "clerk", "assistant", "officer", "engineer", "teacher",
    "lecturer", "professor", "nurse", "doctor", "technician", "stenographer",
}

SUBPAGE_HINTS = (
    "career", "careers", "recruit", "recruitment", "vacancy", "vacancies",
    "notice", "notices", "notification", "latest", "result", "admit",
    "advertisement", "circular", "jobs", "opportunities",
)

UPDATE_TYPE_RULES: list[tuple[str, set[str]]] = [
    ("🔴 CORRIGENDUM / DATE CHANGE", {
        "corrigendum", "addendum", "extended", "extension", "last date",
        "revised", "cancellation", "cancelled", "postponed", "rescheduled",
    }),
    ("🎫 ADMIT CARD / CALL LETTER", {
        "admit card", "e-admit", "call letter", "hall ticket", "exam city",
        "intimation slip",
    }),
    ("📅 EXAM DATE / SCHEDULE", {
        "exam date", "examination schedule", "exam schedule", "date of exam",
        "cbt schedule", "tier-i", "tier-ii", "interview schedule", "interview date",
    }),
    ("🔑 ANSWER KEY / OBJECTION", {
        "answer key", "response sheet", "objection", "provisional key",
        "final key",
    }),
    ("✅ RESULT / MERIT LIST", {
        "result", "merit list", "shortlisted", "shortlist", "selected candidates",
        "provisionally selected", "score card", "scorecard", "cut off", "cutoff",
        "document verification",
    }),
    ("🔥 NEW VACANCY / RECRUITMENT", {
        "recruitment", "vacancy", "vacancies", "advertisement", "advt",
        "apply online", "online application", "walk-in", "walk in",
        "apprentice", "engagement", "trainee",
    }),
]

ALERT_TYPE_EMOJIS = {
    "new vacancy": "🔥 NEW VACANCY",
    "admit card": "🎫 ADMIT CARD",
    "result": "✅ RESULT",
    "answer key": "🔑 ANSWER KEY",
    "exam date": "📅 EXAM DATE",
    "corrigendum": "🔴 CORRIGENDUM",
    "syllabus": "📚 SYLLABUS",
    "admission": "🎓 ADMISSION",
}

STOPWORDS = {
    "the", "for", "and", "with", "from", "into", "under", "govt", "government",
    "india", "indian", "limited", "board", "commission", "recruitment",
    "online", "apply", "post", "posts", "vacancies", "vacancy", "exam",
    "examination", "notification", "notice", "2025", "2026", "2027",
    "phase", "group", "direct", "latest", "official", "download", "pdf",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def make_notice_id(url: str, title: str) -> str:
    raw = f"{url.strip().lower()}|{normalize_text(title).lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def get_domain(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        print(f"[WARN] Failed to load {path}: {exc}")
        return default


def save_json(path: Path, data: Any) -> None:
    with path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)


def load_portals(path: Path) -> list[dict[str, str]]:
    """Supports both list-of-dicts and dict-of-dicts portals.json formats."""
    raw = load_json(path, [])
    portals: list[dict[str, str]] = []

    if isinstance(raw, list):
        for idx, item in enumerate(raw):
            if isinstance(item, dict) and item.get("url"):
                portals.append({
                    "id": str(item.get("id", f"portal_{idx}")),
                    "name": str(item.get("name", item.get("id", f"Portal {idx}"))),
                    "url": str(item["url"]).strip(),
                    "category": str(item.get("category", "General")),
                })
    elif isinstance(raw, dict):
        for key, item in raw.items():
            if isinstance(item, dict) and item.get("url"):
                portals.append({
                    "id": str(key),
                    "name": str(item.get("name", key)),
                    "url": str(item["url"]).strip(),
                    "category": str(item.get("category", "General")),
                })
            elif isinstance(item, str) and item.startswith("http"):
                portals.append({
                    "id": str(key),
                    "name": str(key),
                    "url": item.strip(),
                    "category": "General",
                })
    return portals


# ---------------------------------------------------------------------------
# WordPress Active Posts Fetcher (for Existing Post Update Matching)
# ---------------------------------------------------------------------------
def extract_advt_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    if not text:
        return tokens

    for m in re.findall(r"\b\d{1,4}/\d{2,4}(?:-\d{2,4})?\b", text):
        tokens.add(m.lower())

    for m in re.findall(r"\b(?=[A-Za-z0-9/-]{6,25}\b)(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9/-]+\b", text):
        low = m.lower()
        if not re.fullmatch(r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}", low):
            tokens.add(low)

    return tokens


def extract_title_keywords(text: str) -> set[str]:
    words = re.findall(r"[a-zA-Z]{3,}", (text or "").lower())
    return {w for w in words if w not in STOPWORDS}


def fetch_wp_live_posts(wp_url: str) -> list[dict[str, Any]]:
    posts: list[dict[str, Any]] = []
    endpoint = f"{wp_url}/wp-json/wp/v2/posts"
    params = {"per_page": 100, "status": "publish"}

    try:
        resp = requests.get(endpoint, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return posts

        for item in data:
            post_id = item.get("id")
            raw_title = item.get("title", {}).get("rendered", "")
            title = html.unescape(normalize_text(BeautifulSoup(raw_title, "html.parser").get_text()))
            link = item.get("link", "")
            meta = item.get("meta", {}) if isinstance(item.get("meta"), dict) else {}

            advt_no = normalize_text(str(meta.get("vb_advt_no", "")))
            org_name = normalize_text(str(meta.get("vb_org", "")))
            official_url = normalize_text(str(meta.get("vb_official_url", "")))
            apply_url = normalize_text(str(meta.get("vb_apply_url", "")))
            pdf_url = normalize_text(str(meta.get("vb_pdf_url", "")))

            domains = {
                d for d in (get_domain(official_url), get_domain(apply_url), get_domain(pdf_url))
                if d
            }
            advt_tokens = extract_advt_tokens(f"{advt_no} {title}")
            title_keywords = extract_title_keywords(f"{title} {org_name}")

            posts.append({
                "id": post_id,
                "title": title,
                "link": link,
                "edit_link": f"{wp_url}/wp-admin/post.php?post={post_id}&action=edit",
                "advt_no": advt_no,
                "org": org_name,
                "official_url": official_url,
                "domains": domains,
                "advt_tokens": advt_tokens,
                "keywords": title_keywords,
            })
        print(f"[INFO] Loaded {len(posts)} live WordPress posts for update matching.")
    except Exception as exc:
        print(f"[WARN] Could not fetch WordPress live posts ({endpoint}): {exc}")

    return posts


# ---------------------------------------------------------------------------
# Portal Scraping (Strict Noise Filtering + 1-Hop Sub-Page Discovery)
# ---------------------------------------------------------------------------
JUNK_REGEX = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in sorted(JUNK_KEYWORDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
URL_JUNK_REGEX = re.compile(
    r"(?:^|[^a-z0-9])(?:" + "|".join(re.escape(k) for k in sorted(URL_JUNK_KEYWORDS, key=len, reverse=True)) + r")(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
JOB_REGEX = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in sorted(JOB_KEYWORDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


def is_valid_notice(title: str, href: str) -> bool:
    low_title = title.lower()
    low_href = href.lower()

    if len(title) < 10 or len(title) > 260:
        return False
    if low_href.startswith(("javascript:", "mailto:", "tel:", "#")):
        return False
    if JUNK_REGEX.search(low_title):
        return False
    if URL_JUNK_REGEX.search(low_href):
        return False

    return bool(JOB_REGEX.search(low_title) or JOB_REGEX.search(low_href))


def fetch_soup(session: requests.Session, url: str) -> BeautifulSoup | None:
    try:
        resp = session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT, verify=True)
        if resp.status_code != 200:
            return None
        content_type = resp.headers.get("Content-Type", "").lower()
        if "pdf" in content_type or "octet-stream" in content_type:
            return None
        return BeautifulSoup(resp.text, "html.parser")
    except Exception:
        return None


def strip_chrome(soup: BeautifulSoup) -> BeautifulSoup:
    for tag in soup.find_all(["header", "footer", "nav", "script", "style", "noscript"]):
        tag.decompose()
    return soup


def fetch_portal_notices(portal: dict[str, str]) -> list[dict[str, str]]:
    notices: list[dict[str, str]] = []
    seen_local: set[str] = set()
    base_portal_url = portal["url"]
    portal_domain = get_domain(base_portal_url)

    session = requests.Session()
    main_soup = fetch_soup(session, base_portal_url)
    if main_soup is None:
        return notices

    subpage_urls: list[str] = []
    for a_tag in main_soup.find_all("a", href=True):
        raw_href = a_tag["href"].strip()
        abs_url = urljoin(base_portal_url, raw_href)
        if abs_url == base_portal_url or abs_url.lower().endswith(".pdf"):
            continue
        if get_domain(abs_url) != portal_domain:
            continue
        link_text = normalize_text(a_tag.get_text(" ", strip=True)).lower()
        if any(hint in link_text or hint in abs_url.lower() for hint in SUBPAGE_HINTS):
            if abs_url not in subpage_urls:
                subpage_urls.append(abs_url)
            if len(subpage_urls) >= 2:
                break

    pages_to_scan: list[tuple[BeautifulSoup, str]] = [(strip_chrome(main_soup), base_portal_url)]
    for sub_url in subpage_urls:
        sub_soup = fetch_soup(session, sub_url)
        if sub_soup is not None:
            pages_to_scan.append((strip_chrome(sub_soup), sub_url))

    for page_soup, base_url in pages_to_scan:
        for a_tag in page_soup.find_all("a", href=True):
            raw_href = a_tag["href"].strip()
            abs_url = urljoin(base_url, raw_href)
            title = normalize_text(a_tag.get_text(" ", strip=True))

            if not title:
                title = normalize_text(a_tag.get("title", ""))
            if not is_valid_notice(title, abs_url):
                continue

            nid = make_notice_id(abs_url, title)
            if nid in seen_local:
                continue
            seen_local.add(nid)

            notices.append({
                "id": nid,
                "portal_id": portal["id"],
                "portal_name": portal["name"],
                "category": portal["category"],
                "title": title,
                "url": abs_url,
                "domain": get_domain(abs_url),
            })

    return notices


# ---------------------------------------------------------------------------
# PDF & Detail-Page Extraction + Gemini AI Structured Parsing
# ---------------------------------------------------------------------------
def fetch_notice_document(url: str) -> dict[str, Any]:
    result: dict[str, Any] = {"text": "", "is_pdf": False, "scanned_pdf_bytes": None}
    try:
        with requests.get(
            url, headers=HEADERS, timeout=DOC_FETCH_TIMEOUT, stream=True, verify=True
        ) as resp:
            if resp.status_code != 200:
                return result

            content_type = resp.headers.get("Content-Type", "").lower()
            is_pdf = ("pdf" in content_type) or url.lower().split("?")[0].endswith(".pdf")
            result["is_pdf"] = is_pdf

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > PDF_MAX_BYTES:
                    break
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)

        if not raw_bytes:
            return result

        if is_pdf:
            if PdfReader is not None:
                try:
                    reader = PdfReader(io.BytesIO(raw_bytes))
                    page_texts: list[str] = []
                    for page in reader.pages[:PDF_MAX_PAGES]:
                        txt = page.extract_text() or ""
                        if txt.strip():
                            page_texts.append(txt)
                    extracted = normalize_text("\n".join(page_texts))
                    result["text"] = extracted[:6000]
                except Exception as exc:
                    print(f"[WARN] PDF parse failed for {url}: {exc}")

            if len(result["text"]) < 80 and len(raw_bytes) <= 2 * 1024 * 1024:
                result["scanned_pdf_bytes"] = raw_bytes
        else:
            soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="ignore"), "html.parser")
            strip_chrome(soup)
            page_text = normalize_text(soup.get_text(" ", strip=True))
            result["text"] = page_text[:5000]

    except Exception as exc:
        print(f"[WARN] Document fetch failed ({url}): {exc}")

    return result


def parse_json_from_llm(raw_text: str) -> dict[str, Any] | None:
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
    return None


def extract_details_with_gemini(
    notice: dict[str, str],
    doc_info: dict[str, Any],
) -> dict[str, Any] | None:
    if not GEMINI_API_KEY:
        return None

    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )
    prompt = (
        "You are an expert Indian Government Job & Exam notification analyst for VacancyBox.in.\n"
        "Analyze the official notice metadata and document content below.\n"
        "Determine if this is a GENUINE recruitment/job/exam/admit card/result/answer key/syllabus/"
        "admission/corrigendum notice for public applicants (NOT a tender, quotation, internal transfer, "
        "promotion, seniority list, pension, holiday, RTI, or unrelated administrative circular).\n\n"
        f"Portal Name: {notice['portal_name']}\n"
        f"Notice Title: {notice['title']}\n"
        f"Notice URL: {notice['url']}\n"
        f"Extracted Text:\n{doc_info.get('text') or '(No plain text extracted; inspect attached PDF if present)'}\n\n"
        "Return ONLY valid JSON with these exact keys:\n"
        "{\n"
        '  "is_genuine_job_notice": true or false,\n'
        '  "alert_type": "New Vacancy" | "Admit Card" | "Result" | "Answer Key" | "Exam Date" | "Corrigendum" | "Syllabus" | "Admission" | "Other",\n'
        '  "organization": "Short official organization name",\n'
        '  "advt_no": "Exact Advt/Notification No. or N/A",\n'
        '  "post_name": "Main post/exam name (concise)",\n'
        '  "total_vacancies": "Exact total number (e.g. 245) or N/A",\n'
        '  "qualification": "Short qualification (e.g. 10th / Graduate / B.Tech) or N/A",\n'
        '  "last_date": "DD/MM/YYYY or N/A",\n'
        '  "summary": "1 crisp English sentence summarizing the key update (max 140 chars)"\n'
        "}\n"
        "Never guess or invent numbers/dates not present in the source; use \"N/A\" when unavailable."
    )

    parts: list[dict[str, Any]] = [{"text": prompt}]
    scanned_bytes = doc_info.get("scanned_pdf_bytes")
    if scanned_bytes:
        parts.append({
            "inline_data": {
                "mime_type": "application/pdf",
                "data": base64.b64encode(scanned_bytes).decode("ascii"),
            }
        })

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    try:
        resp = requests.post(
            endpoint,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": GEMINI_API_KEY,
            },
            json=payload,
            timeout=25,
        )
        if resp.status_code != 200:
            print(f"[WARN] Gemini API HTTP {resp.status_code}: {resp.text[:200]}")
            return None

        body = resp.json()
        candidates = body.get("candidates", [])
        if not candidates:
            return None
        resp_parts = candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join(p.get("text", "") for p in resp_parts if isinstance(p, dict))
        return parse_json_from_llm(raw_text)
    except Exception as exc:
        print(f"[WARN] Gemini extraction failed: {exc}")
        return None


def enrich_notice(notice: dict[str, str]) -> dict[str, Any] | None:
    if not GEMINI_API_KEY:
        return None
    doc_info = fetch_notice_document(notice["url"])
    details = extract_details_with_gemini(notice, doc_info)
    time.sleep(0.5)
    return details


# ---------------------------------------------------------------------------
# Existing Post Update Matcher
# ---------------------------------------------------------------------------
def classify_update_type(title: str, url: str) -> str:
    combined = f"{title} {url}".lower()
    for label, keywords in UPDATE_TYPE_RULES:
        if any(kw in combined for kw in keywords):
            return label
    return "📢 POST UPDATE"


def match_existing_post(
    notice: dict[str, str],
    live_posts: list[dict[str, Any]],
) -> tuple[dict[str, Any], str, str] | None:
    notice_text = f"{notice['title']} {notice['url']}"
    notice_tokens = extract_advt_tokens(notice_text)
    notice_keywords = extract_title_keywords(notice["title"])
    notice_domain = notice["domain"]
    update_type = classify_update_type(notice["title"], notice["url"])

    is_explicit_update = update_type not in ("📢 POST UPDATE", "🔥 NEW VACANCY / RECRUITMENT")

    for post in live_posts:
        shared_tokens = notice_tokens & post["advt_tokens"]
        if shared_tokens:
            if notice_domain in post["domains"] or (notice_keywords & post["keywords"]):
                reason = f"Advt/Code match: {', '.join(sorted(shared_tokens))}"
                return post, update_type, reason

        if notice_domain and notice_domain in post["domains"] and is_explicit_update:
            overlap = notice_keywords & post["keywords"]
            if len(overlap) >= 2:
                reason = f"Official domain + keywords ({', '.join(sorted(list(overlap))[:3])})"
                return post, update_type, reason

    return None


# ---------------------------------------------------------------------------
# Telegram Admin Alerts
# ---------------------------------------------------------------------------
def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_CHAT_ID:
        print("[INFO] Telegram credentials not set; printing alert to stdout:\n" + text)
        return False

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_ADMIN_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(api_url, json=payload, timeout=15)
        if resp.status_code == 200 and resp.json().get("ok"):
            return True
        print(f"[WARN] Telegram API error ({resp.status_code}): {resp.text}")
        return False
    except Exception as exc:
        print(f"[WARN] Telegram send failed: {type(exc).__name__}")
        return False


def send_chunked_telegram_cards(header: str, cards: list[str]) -> None:
    current = header
    for card in cards:
        if len(current) + len(card) + 2 > 3800:
            send_telegram_message(current)
            time.sleep(0.5)
            current = card
        else:
            current = f"{current}\n\n{card}"
    if current.strip():
        send_telegram_message(current)


def format_post_update_alert(
    notice: dict[str, str],
    post: dict[str, Any],
    update_type: str,
    reason: str,
    ai: dict[str, Any] | None = None,
) -> str:
    lines = [
        "⚠️ <b>EXISTING POST UPDATE DETECTED</b>",
        f"<b>Type:</b> {html.escape(update_type)}",
        f"<b>Matched Live Post:</b> {html.escape(post['title'])}",
        f"<b>Advt No:</b> {html.escape(post['advt_no'] or 'N/A')}",
        f"<b>Match Reason:</b> {html.escape(reason)}",
        "",
        f"<b>Official Notice:</b> {html.escape(notice['title'])}",
    ]
    if ai:
        summary = normalize_text(str(ai.get("summary", "")))
        last_date = normalize_text(str(ai.get("last_date", "")))
        if summary and summary.upper() != "N/A":
            lines.append(f"<b>AI Summary:</b> {html.escape(summary)}")
        if last_date and last_date.upper() != "N/A":
            lines.append(f"<b>Key Date:</b> {html.escape(last_date)}")

    lines.extend([
        f'🔗 <a href="{html.escape(notice["url"])}">Open Official Notice</a>',
        f'✏️ <a href="{html.escape(post["edit_link"])}">Edit Post in WordPress</a>',
        f'🌐 <a href="{html.escape(post["link"])}">View Live Post</a>',
    ])
    return "\n".join(lines)


def format_enriched_notice_card(
    idx: int,
    notice: dict[str, str],
    ai: dict[str, Any] | None,
) -> str:
    url = html.escape(notice["url"])
    if not ai:
        tag = classify_update_type(notice["title"], notice["url"])
        return (
            f"{idx}. <b>{html.escape(tag)}</b>\n"
            f"<b>{html.escape(notice['portal_name'])}</b> — "
            f'<a href="{url}">{html.escape(notice["title"][:140])}</a>'
        )

    raw_type = normalize_text(str(ai.get("alert_type", "Other"))).lower()
    tag = ALERT_TYPE_EMOJIS.get(raw_type, f"📢 {raw_type.upper()}")
    org = normalize_text(str(ai.get("organization") or notice["portal_name"]))
    post_name = normalize_text(str(ai.get("post_name") or notice["title"][:100]))
    advt_no = normalize_text(str(ai.get("advt_no") or "N/A"))
    vacancies = normalize_text(str(ai.get("total_vacancies") or "N/A"))
    qual = normalize_text(str(ai.get("qualification") or "N/A"))
    last_date = normalize_text(str(ai.get("last_date") or "N/A"))
    summary = normalize_text(str(ai.get("summary") or ""))

    meta_parts: list[str] = []
    if advt_no.upper() != "N/A":
        meta_parts.append(f"<b>Advt:</b> {html.escape(advt_no)}")
    if vacancies.upper() != "N/A":
        meta_parts.append(f"<b>Posts:</b> {html.escape(vacancies)}")
    if last_date.upper() != "N/A":
        meta_parts.append(f"<b>Last Date:</b> {html.escape(last_date)}")

    lines = [
        f"{idx}. <b>{html.escape(tag)}</b> — <b>{html.escape(org)}</b>",
        f"📌 {html.escape(post_name)}",
    ]
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    if qual.upper() != "N/A":
        lines.append(f"🎓 <b>Qual:</b> {html.escape(qual)}")
    if summary and summary.upper() != "N/A":
        lines.append(f"📝 {html.escape(summary)}")
    lines.append(f'🔗 <a href="{url}">Open Official Notice / PDF</a>')
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------
def main() -> int:
    init_mode = "--init" in sys.argv
    portals = load_portals(PORTALS_FILE)
    live_posts = fetch_wp_live_posts(WP_URL)

    existing_urls = {p["url"].rstrip("/").lower() for p in portals}
    for post in live_posts:
        off_url = post.get("official_url", "")
        if off_url.startswith("http") and off_url.rstrip("/").lower() not in existing_urls:
            portals.append({
                "id": f"wp_post_{post['id']}",
                "name": post["org"] or post["title"][:40],
                "url": off_url,
                "category": "LivePostWatch",
            })
            existing_urls.add(off_url.rstrip("/").lower())

    if not portals:
        print(f"[ERROR] No portals found in {PORTALS_FILE} or WordPress.")
        return 1

    state = load_json(STATE_FILE, {"seen_ids": [], "last_run": ""})
    seen_ids: set[str] = set(state.get("seen_ids", []))
    is_first_baseline = init_mode or (len(seen_ids) == 0)

    print(
        f"[INFO] Scanning {len(portals)} portals "
        f"(workers={MAX_WORKERS}, baseline={is_first_baseline}, ai_enabled={bool(GEMINI_API_KEY)})..."
    )
    all_notices: list[dict[str, str]] = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_map = {executor.submit(fetch_portal_notices, p): p for p in portals}
        for future in as_completed(future_map):
            try:
                all_notices.extend(future.result())
            except Exception as exc:
                portal = future_map[future]
                print(f"[WARN] Portal failed ({portal['id']}): {exc}")

    unique_notices: dict[str, dict[str, str]] = {}
    for n in all_notices:
        unique_notices[n["id"]] = n

    new_notices = [n for nid, n in unique_notices.items() if nid not in seen_ids]
    print(f"[INFO] Total scraped: {len(unique_notices)} | New after noise filter: {len(new_notices)}")

    if is_first_baseline:
        print("[INFO] Baseline run - recording existing notices without sending spam alerts.")
    else:
        matched_updates: list[tuple[dict[str, str], dict[str, Any], str, str]] = []
        general_new: list[dict[str, str]] = []

        for notice in new_notices:
            match = match_existing_post(notice, live_posts)
            if match is not None:
                post, update_type, reason = match
                matched_updates.append((notice, post, update_type, reason))
            else:
                general_new.append(notice)

        ai_calls_used = 0
        ai_filtered_out = 0

        for notice, post, update_type, reason in matched_updates:
            ai_data = None
            if GEMINI_API_KEY and ai_calls_used < MAX_AI_EXTRACTIONS_PER_RUN:
                ai_data = enrich_notice(notice)
                ai_calls_used += 1
            msg = format_post_update_alert(notice, post, update_type, reason, ai_data)
            send_telegram_message(msg)
            time.sleep(0.5)

        cards: list[str] = []
        card_idx = 0
        for notice in general_new[:MAX_NEW_ALERTS_PER_RUN]:
            ai_data = None
            if GEMINI_API_KEY and ai_calls_used < MAX_AI_EXTRACTIONS_PER_RUN:
                ai_data = enrich_notice(notice)
                ai_calls_used += 1
                if ai_data is not None and ai_data.get("is_genuine_job_notice") is False:
                    ai_filtered_out += 1
                    print(f"[INFO] AI filtered non-job notice: {notice['title'][:80]}")
                    continue

            card_idx += 1
            cards.append(format_enriched_notice_card(card_idx, notice, ai_data))

        if len(general_new) > MAX_NEW_ALERTS_PER_RUN:
            cards.append(f"...and {len(general_new) - MAX_NEW_ALERTS_PER_RUN} more notices.")

        if cards:
            header = f"🆕 <b>Vacancy Box Smart Monitor: {card_idx} Verified Notice(s)</b>"
            send_chunked_telegram_cards(header, cards)

        print(
            f"[INFO] Alerts sent -> Existing Post Updates: {len(matched_updates)} | "
            f"Verified New Notices: {card_idx} | AI Filtered Noise: {ai_filtered_out} | "
            f"AI Calls Used: {ai_calls_used}"
        )

    seen_ids.update(unique_notices.keys())
    save_json(STATE_FILE, {
        "seen_ids": sorted(seen_ids),
        "last_run": datetime.now(timezone.utc).isoformat(),
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
