#!/usr/bin/env python3
"""
Vacancy Box Auto-Monitor & AI Auto-Draft Agent (monitor.py)
- Scans all portals in portals.json + official URLs of active WordPress posts
- Per-portal auto-baseline (new portals added later won't flood old notices)
- Strict noise filtering + Freshness/Expiry date filter (skips old/expired notices)
- Supports 1-hop Careers/Notices sub-page discovery
- Matches updates (Corrigendum, Exam Date, Admit Card, Answer Key, Result)
  against existing live/draft WordPress posts using Advt No., Post Codes & Domain
- Extracts text from notice PDFs (via pypdf) or detail webpages and uses Gemini AI
  to verify, classify, and generate full Vacancy Box Data Entry Form JSON
- Automatically saves verified new notices as WordPress Drafts (empty Post Body,
  all 39 vb_* & Yoast SEO REST meta fields populated) with duplicate protection
- Sends private Telegram Admin Alerts with structured cards & direct WP Edit Draft links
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
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None  # type: ignore[assignment]

WP_URL = os.getenv("WP_URL", "https://vacancybox.in").rstrip("/")
WP_USERNAME = os.getenv("WP_USERNAME", "").strip()
WP_APP_PASSWORD = os.getenv("WP_APP_PASSWORD", "").strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

AUTO_CREATE_DRAFTS = os.getenv("AUTO_CREATE_DRAFTS", "true").strip().lower() in (
    "1", "true", "yes", "on"
)
MAX_AUTO_DRAFTS_PER_RUN = int(os.getenv("MAX_AUTO_DRAFTS_PER_RUN", "5"))

PORTALS_FILE = Path(os.getenv("PORTALS_FILE", "portals.json"))
STATE_FILE = Path(os.getenv("STATE_FILE", "seen_notices.json"))

REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "12"))
DOC_FETCH_TIMEOUT = int(os.getenv("DOC_FETCH_TIMEOUT", "15"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "30"))
MAX_NEW_ALERTS_PER_RUN = int(os.getenv("MAX_NEW_ALERTS_PER_RUN", "25"))
MAX_AI_EXTRACTIONS_PER_RUN = int(os.getenv("MAX_AI_EXTRACTIONS_PER_RUN", "15"))
PDF_MAX_BYTES = int(os.getenv("PDF_MAX_BYTES", str(8 * 1024 * 1024)))
PDF_MAX_PAGES = int(os.getenv("PDF_MAX_PAGES", "8"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

ALERT_TYPE_TO_CAT_ID = {
    "new vacancy": 2,
    "admit card": 3,
    "exam date": 3,
    "result": 4,
    "answer key": 5,
    "syllabus": 6,
    "admission": 7,
    "corrigendum": 2,
}

ALLOWED_WP_META_KEYS = {
    "vb_short_info", "vb_org_name", "vb_advt_no", "vb_total_posts",
    "vb_job_location", "vb_salary", "vb_start_date", "vb_last_date",
    "vb_fee_date", "vb_correction_date", "vb_exam_date", "vb_fee_gen",
    "vb_fee_sc", "vb_fee_female", "vb_pay_mode", "vb_age_cutoff",
    "vb_min_age", "vb_max_age", "vb_age_note", "vb_vacancies",
    "vb_cat_vacancies", "vb_selection", "vb_exam_pattern",
    "vb_negative_marking", "vb_syllabus", "vb_syllabus_details",
    "vb_physical", "vb_how_to_apply", "vb_faqs", "vb_apply_url",
    "vb_admit_url", "vb_result_url", "vb_answer_key_url",
    "vb_syllabus_url", "vb_pdf_url", "vb_official_url",
    "_yoast_wpseo_title", "_yoast_wpseo_metadesc", "_yoast_wpseo_focuskw",
}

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


def wp_auth_tuple() -> tuple[str, str] | None:
    if WP_USERNAME and WP_APP_PASSWORD:
        return (WP_USERNAME, WP_APP_PASSWORD)
    return None


def is_stale_notice_by_year(title: str, url: str) -> bool:
    current_year = datetime.now(timezone.utc).year
    years = {int(y) for y in re.findall(r"\b(20\d{2})\b", f"{title} {url}")}
    if not years:
        return False
    return max(years) < current_year


def parse_ddmmyyyy(date_str: str) -> date | None:
    cleaned = normalize_text(date_str)
    if not cleaned or cleaned.upper() == "N/A":
        return None
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b", cleaned)
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def is_expired_vacancy(ai_data: dict[str, Any] | None) -> bool:
    if not ai_data:
        return False
    alert_type = normalize_text(str(ai_data.get("alert_type", ""))).lower()
    if alert_type not in ("new vacancy", "admission"):
        return False
    last_dt = parse_ddmmyyyy(str(ai_data.get("last_date", "")))
    if last_dt is None:
        return False
    today = datetime.now(timezone.utc).date()
    return last_dt < today


def make_clean_slug(text: str, fallback: str = "govt-job-update") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug[:70].rstrip("-")) or fallback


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
    raw = load_json(path, [])
    portals: list[dict[str, str]] = []

    if isinstance(raw, list):
        for idx, item in enumerate(raw):
            if isinstance(item, dict) and item.get("url"):
                portals.append({
                    "id": str(item.get("id", f"portal_{idx}")),
                    "name": str(item.get("name", item.get("id", f"Portal {idx}"))),
                    "url": str(item["url"]).strip(),
                    "official_site": str(item.get("official_site", item["url"])).strip(),
                    "category": str(item.get("category", "General")),
                })
    elif isinstance(raw, dict):
        for key, item in raw.items():
            if isinstance(item, dict) and item.get("url"):
                portals.append({
                    "id": str(key),
                    "name": str(item.get("name", key)),
                    "url": str(item["url"]).strip(),
                    "official_site": str(item.get("official_site", item["url"])).strip(),
                    "category": str(item.get("category", "General")),
                })
            elif isinstance(item, str) and item.startswith("http"):
                portals.append({
                    "id": str(key),
                    "name": str(key),
                    "url": item.strip(),
                    "official_site": item.strip(),
                    "category": "General",
                })
    return portals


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


def fetch_wp_existing_posts(wp_url: str) -> list[dict[str, Any]]:
    posts: list[dict[str, Any]] = []
    endpoint = f"{wp_url}/wp-json/wp/v2/posts"
    auth = wp_auth_tuple()
    statuses = ["publish", "draft", "pending"] if auth else ["publish"]

    for status in statuses:
        params = {"per_page": 100, "status": status}
        try:
            resp = requests.get(
                endpoint, params=params, headers=HEADERS, auth=auth, timeout=REQUEST_TIMEOUT
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, list):
                continue

            for item in data:
                post_id = item.get("id")
                raw_title = item.get("title", {}).get("rendered", "")
                title = html.unescape(
                    normalize_text(BeautifulSoup(raw_title, "html.parser").get_text())
                )
                link = item.get("link", "")
                meta = item.get("meta", {}) if isinstance(item.get("meta"), dict) else {}

                advt_no = normalize_text(str(meta.get("vb_advt_no", "")))
                org_name = normalize_text(
                    str(meta.get("vb_org_name") or meta.get("vb_org") or "")
                )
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
                    "status": status,
                    "title": title,
                    "link": link,
                    "edit_link": f"{wp_url}/wp-admin/post.php?post={post_id}&action=edit",
                    "advt_no": advt_no,
                    "org": org_name,
                    "official_url": official_url,
                    "pdf_url": pdf_url,
                    "domains": domains,
                    "advt_tokens": advt_tokens,
                    "keywords": title_keywords,
                })
        except Exception as exc:
            print(f"[WARN] Could not fetch WordPress {status} posts: {type(exc).__name__}")

    print(f"[INFO] Loaded {len(posts)} WordPress posts (publish/draft) for matching & dedup.")
    return posts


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
                "official_site": portal.get("official_site", base_portal_url),
                "category": portal["category"],
                "title": title,
                "url": abs_url,
                "domain": get_domain(abs_url),
            })

    return notices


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
                        result["text"] = extracted[:12000]
                    except Exception as exc:
                        print(f"[WARN] PDF parse failed for {url}: {exc}")

                if len(result["text"]) < 80 and len(raw_bytes) <= 2 * 1024 * 1024:
                    result["scanned_pdf_bytes"] = raw_bytes
            else:
                soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="ignore"), "html.parser")
                strip_chrome(soup)
                page_text = normalize_text(soup.get_text(" ", strip=True))
                result["text"] = page_text[:8000]

    except Exception as exc:
        print(f"[WARN] Document fetch failed ({url}): {type(exc).__name__}")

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

    today_str = datetime.now(timezone.utc).strftime("%d/%m/%Y")
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )
    prompt = (
        f"You are an expert Indian Government Job & Exam editor for VacancyBox.in (Today: {today_str}).\n"
        "Analyze the official notice metadata and document content below.\n"
        "1. Determine if this is a GENUINE, CURRENT recruitment/job/exam/admit card/result/answer key/"
        "syllabus/admission/corrigendum notice for public applicants (NOT a tender, quotation, internal "
        "transfer, promotion, seniority list, pension, holiday, RTI, or old archived notice).\n"
        "2. If genuine, ALSO populate the `wp_draft` object using ONLY facts explicitly present in the "
        "source text (leave unknown fields as empty string \"\"). Never invent dates, fees, or vacancy counts.\n\n"
        f"Portal Name: {notice['portal_name']}\n"
        f"Official Site: {notice.get('official_site', '')}\n"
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
        '  "summary": "1 crisp English sentence summarizing the key update (max 140 chars)",\n'
        '  "wp_draft": {\n'
        '    "post_title": "SEO English title e.g. CSIR-NML Technician Recruitment 2026 (Advt 01/2026) – Apply Online for 28 Posts",\n'
        '    "slug": "short-seo-slug-2026",\n'
        '    "vb_short_info": "2-3 sentence factual English overview",\n'
        '    "vb_org_name": "Full organization name",\n'
        '    "vb_advt_no": "Exact Advt No or empty",\n'
        '    "vb_total_posts": "Total posts number or empty",\n'
        '    "vb_job_location": "Location or All India",\n'
        '    "vb_salary": "Pay level / salary range or empty",\n'
        '    "vb_start_date": "DD/MM/YYYY or empty",\n'
        '    "vb_last_date": "DD/MM/YYYY or empty",\n'
        '    "vb_fee_date": "DD/MM/YYYY or empty",\n'
        '    "vb_exam_date": "Exam date or To be notified",\n'
        '    "vb_fee_gen": "Gen/OBC/EWS fee or empty",\n'
        '    "vb_fee_sc": "SC/ST/PwBD fee or empty",\n'
        '    "vb_fee_female": "Female fee or empty",\n'
        '    "vb_pay_mode": "Online / SBI Collect / etc. or empty",\n'
        '    "vb_age_cutoff": "Age crucial date or empty",\n'
        '    "vb_min_age": "e.g. 18 Years or empty",\n'
        '    "vb_max_age": "e.g. 28 Years or empty",\n'
        '    "vb_age_note": "Age relaxation summary or empty",\n'
        '    "vb_vacancies": "Multi-line 8-col pipe rows: Post Name | UR | OBC | SC | ST | EWS | Total | Qualification (or empty)",\n'
        '    "vb_selection": "Selection stages summary or empty",\n'
        '    "vb_syllabus_details": "Multi-line 5-col pipe rows: Exam / Tier | Subject | Questions | Marks | Key Topics (or empty)",\n'
        '    "vb_how_to_apply": "Concise numbered apply steps or empty",\n'
        '    "vb_faqs": "4-6 lines in format: Question? | Answer",\n'
        '    "vb_apply_url": "Official apply URL if in source, else empty",\n'
        '    "_yoast_wpseo_focuskw": "Short English focus keyphrase",\n'
        '    "_yoast_wpseo_title": "SEO title under 65 chars",\n'
        '    "_yoast_wpseo_metadesc": "English meta description 130-155 chars"\n'
        "  }\n"
        "}\n"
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
            timeout=35,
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
        print(f"[WARN] Gemini extraction failed: {type(exc).__name__}")
        return None


def enrich_notice(notice: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if not GEMINI_API_KEY:
        return None, {"is_pdf": False, "text": ""}
    doc_info = fetch_notice_document(notice["url"])
    details = extract_details_with_gemini(notice, doc_info)
    time.sleep(0.5)
    return details, doc_info

def canonical_advt_no(raw: str) -> str:
    s = html.unescape(str(raw or "")).strip()
    s = re.sub(r"\(\s*dated[^)]*\)", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"^(advt\.?\s*no\.?\s*[:\-]?\s*)", "", s, flags=re.IGNORECASE).strip()
    return re.sub(r"[^a-z0-9]+", "", s.lower())

def is_duplicate_wp_post(
    notice: dict[str, str],
    ai_data: dict[str, Any],
    existing_posts: list[dict[str, Any]],
) -> dict[str, Any] | None:
    notice_pdf_norm = unquote(notice["url"]).strip().lower()
    ai_advt = normalize_text(str(ai_data.get("advt_no", ""))).lower()
    if ai_advt in ("", "n/a", "none"):
        ai_advt = ""
    ai_advt_canon = canonical_advt_no(ai_advt)
    draft_title = ""
    if isinstance(ai_data.get("wp_draft"), dict):
        draft_title = str(ai_data["wp_draft"].get("post_title", ""))
    cand_keywords = extract_title_keywords(f"{notice['title']} {draft_title}")

    for post in existing_posts:
        post_pdf_norm = unquote(post.get("pdf_url", "")).strip().lower()
        if post_pdf_norm and post_pdf_norm == notice_pdf_norm:
            return post
        if (ai_advt and post.get("advt_no", "").lower() == ai_advt) or (len(ai_advt_canon) >= 5 and canonical_advt_no(post.get("advt_no", "")) == ai_advt_canon):
            if notice["domain"] in post["domains"] or len(cand_keywords & post["keywords"]) >= 2:
                return post
        if notice["domain"] and notice["domain"] in post["domains"]:
            if len(cand_keywords & post["keywords"]) >= 4:
                return post
    return None


def create_wp_draft_for_notice(
    notice: dict[str, str],
    ai_data: dict[str, Any],
    doc_info: dict[str, Any],
    existing_posts: list[dict[str, Any]],
) -> dict[str, Any] | None:
    auth = wp_auth_tuple()
    if not AUTO_CREATE_DRAFTS or not auth or not ai_data:
        return None

    wp_draft = ai_data.get("wp_draft")
    if not isinstance(wp_draft, dict):
        return None

    dup = is_duplicate_wp_post(notice, ai_data, existing_posts)
    if dup is not None:
        print(f"[INFO] Skipping auto-draft (already exists as WP #{dup['id']}): {notice['title'][:70]}")
        return None

    alert_type = normalize_text(str(ai_data.get("alert_type", "New Vacancy"))).lower()
    cat_id = ALERT_TYPE_TO_CAT_ID.get(alert_type, 2)

    post_title = normalize_text(str(wp_draft.get("post_title") or notice["title"]))
    slug = make_clean_slug(str(wp_draft.get("slug") or post_title))

    meta: dict[str, str] = {}
    for key, val in wp_draft.items():
        if key in ALLOWED_WP_META_KEYS and val is not None:
            sval = str(val).strip()
            if sval and sval.upper() != "N/A":
                meta[key] = sval

    if doc_info.get("is_pdf") or notice["url"].lower().split("?")[0].endswith(".pdf"):
        meta["vb_pdf_url"] = unquote(notice["url"])
    if alert_type == "admit card" and not meta.get("vb_admit_url"):
        meta["vb_admit_url"] = notice["url"]
    elif alert_type == "result" and not meta.get("vb_result_url"):
        meta["vb_result_url"] = notice["url"]
    elif alert_type == "answer key" and not meta.get("vb_answer_key_url"):
        meta["vb_answer_key_url"] = notice["url"]
    elif alert_type == "syllabus" and not meta.get("vb_syllabus_url"):
        meta["vb_syllabus_url"] = notice["url"]

    if not meta.get("vb_official_url"):
        meta["vb_official_url"] = notice.get("official_site") or f"https://{notice['domain']}/"
    if not meta.get("vb_org_name"):
        meta["vb_org_name"] = normalize_text(str(ai_data.get("organization") or notice["portal_name"]))
    if not meta.get("vb_advt_no"):
        advt_val = normalize_text(str(ai_data.get("advt_no") or ""))
        if advt_val and advt_val.upper() != "N/A":
            meta["vb_advt_no"] = advt_val
    if not meta.get("vb_last_date"):
        ld = normalize_text(str(ai_data.get("last_date") or ""))
        if ld and ld.upper() != "N/A":
            meta["vb_last_date"] = ld

    payload = {
        "title": post_title,
        "slug": slug,
        "content": "",
        "status": "draft",
        "categories": [cat_id],
        "meta": meta,
    }

    endpoint = f"{WP_URL}/wp-json/wp/v2/posts"
    try:
        resp = requests.post(
            endpoint,
            headers={**HEADERS, "Content-Type": "application/json"},
            auth=auth,
            json=payload,
            timeout=20,
        )
        if resp.status_code in (200, 201):
            created = resp.json()
            post_id = created.get("id")
            edit_link = f"{WP_URL}/wp-admin/post.php?post={post_id}&action=edit"
            print(f"[INFO] Auto-created WP Draft #{post_id}: {post_title[:70]}")
            existing_posts.append({
                "id": post_id,
                "status": "draft",
                "title": post_title,
                "link": created.get("link", ""),
                "edit_link": edit_link,
                "advt_no": meta.get("vb_advt_no", ""),
                "org": meta.get("vb_org_name", ""),
                "official_url": meta.get("vb_official_url", ""),
                "pdf_url": meta.get("vb_pdf_url", ""),
                "domains": {notice["domain"]} if notice["domain"] else set(),
                "advt_tokens": extract_advt_tokens(f"{meta.get('vb_advt_no', '')} {post_title}"),
                "keywords": extract_title_keywords(post_title),
            })
            return {"id": post_id, "edit_link": edit_link, "title": post_title}
        print(f"[WARN] WP Draft creation HTTP {resp.status_code}: {resp.text[:200]}")
        return None
    except Exception as exc:
        print(f"[WARN] WP Draft creation failed: {type(exc).__name__}")
        return None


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
    notice_canon = re.sub(r"[^a-z0-9]+", "", unquote(notice_text).lower())
    is_explicit_update = update_type not in ("📢 POST UPDATE", "🔥 NEW VACANCY / RECRUITMENT")

    for post in live_posts:
        if post.get("status") != "publish":
            continue
        shared_tokens = notice_tokens & post["advt_tokens"]
        if shared_tokens:
            if notice_domain in post["domains"] or (notice_keywords & post["keywords"]):
                reason = f"Advt/Code match: {', '.join(sorted(shared_tokens))}"
                return post, update_type, reason
        post_advt_canon = canonical_advt_no(post.get("advt_no", ""))
        if len(post_advt_canon) >= 5 and post_advt_canon in notice_canon:
          reason = f"Canonical Advt. No. match ({post.get('advt_no', '')})"
          return post, update_type, reason 
        if notice_domain and notice_domain in post["domains"] and is_explicit_update:
            overlap = notice_keywords & post["keywords"]
            if len(overlap) >= 2:
                reason = f"Official domain + keywords ({', '.join(sorted(list(overlap))[:3])})"
                return post, update_type, reason

    return None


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
        print(f"[WARN] Telegram API error ({resp.status_code}): {resp.text[:200]}")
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


def telegram_notice_heading(title: str, fallback: str) -> str:
    text = title.lower()
    rules = [
        (r"(?:last|closing) date.{0,24}extend|extension of (?:the )?last date", "🟠 अंतिम तारीख बढ़ी"),
        (r"corrigendum|addendum|amendment|errata", "📝 संशोधन"),
        (r"admit card|hall ticket|call letter", "🎫 एडमिट कार्ड / कॉल लेटर"),
        (r"answer key|response sheet", "🔑 उत्तर कुंजी"),
        (r"result|merit list", "🏆 परिणाम / मेरिट सूची"),
        (r"exam date|exam schedule", "📅 परीक्षा की तारीख"),
    ]
    for pattern, label in rules:
        if re.search(pattern, text):
            return label
    return fallback


def format_enriched_notice_card(
    idx: int,
    notice: dict[str, str],
    ai: dict[str, Any] | None,
    draft_info: dict[str, Any] | None = None,
) -> str:
    url = html.escape(notice["url"])
    if not ai:
        tag = telegram_notice_heading(notice["title"], classify_update_type(notice["title"], notice["url"]))
        return (
            f"{idx}. <b>{html.escape(tag)}</b>\n"
            f"<b>{html.escape(notice['portal_name'])}</b> - "
            f'<a href="{url}">{html.escape(notice["title"][:140])}</a>'
        )

    raw_type = normalize_text(str(ai.get("alert_type", "Other"))).lower()
    tag = ALERT_TYPE_EMOJIS.get(raw_type, f"📢 {raw_type.upper()}")
    tag = telegram_notice_heading(notice["title"], "🆕 नई भर्ती" if raw_type == "new vacancy" else tag)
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
        f"{idx}. <b>{html.escape(tag)}</b> - <b>{html.escape(org)}</b>",
        f"📌 {html.escape(post_name)}",
    ]
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    if qual.upper() != "N/A":
        lines.append(f"🎓 <b>Qual:</b> {html.escape(qual)}")
    if summary and summary.upper() != "N/A":
        lines.append(f"📝 {html.escape(summary)}")
    lines.append(f'🔗 <a href="{url}">Open Official Notice / PDF</a>')
    if draft_info:
        lines.append(
            f'✅ <b>WP Draft Ready (#{draft_info["id"]}):</b> '
            f'<a href="{html.escape(draft_info["edit_link"])}">Review &amp; Publish in WordPress</a>'
        )
    return "\n".join(lines)


def main() -> int:
    init_mode = "--init" in sys.argv
    portals = load_portals(PORTALS_FILE)
    existing_posts = fetch_wp_existing_posts(WP_URL)

    existing_urls = {p["url"].rstrip("/").lower() for p in portals}
    for post in existing_posts:
        if post.get("status") != "publish":
            continue
        off_url = post.get("official_url", "")
        if off_url.startswith("http") and off_url.rstrip("/").lower() not in existing_urls:
            portals.append({
                "id": f"wp_post_{post['id']}",
                "name": post["org"] or post["title"][:40],
                "url": off_url,
                "official_site": off_url,
                "category": "LivePostWatch",
            })
            existing_urls.add(off_url.rstrip("/").lower())

    if not portals:
        print(f"[ERROR] No portals found in {PORTALS_FILE} or WordPress.")
        return 1

    state = load_json(STATE_FILE, {"seen_ids": [], "seen_portals": [], "last_run": ""})
    seen_ids: set[str] = set(state.get("seen_ids", []))
    seen_portals: set[str] = set(state.get("seen_portals", []))
    is_first_baseline = init_mode or (len(seen_ids) == 0)

    if not is_first_baseline and not seen_portals:
        seen_portals = {p["id"] for p in portals}

    print(
        f"[INFO] Scanning {len(portals)} portals "
        f"(workers={MAX_WORKERS}, baseline={is_first_baseline}, "
        f"ai_enabled={bool(GEMINI_API_KEY)}, auto_drafts={AUTO_CREATE_DRAFTS and bool(wp_auth_tuple())})..."
    )
    all_notices: list[dict[str, str]] = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_map = {executor.submit(fetch_portal_notices, p): p for p in portals}
        for future in as_completed(future_map):
            try:
                all_notices.extend(future.result())
            except Exception as exc:
                portal = future_map[future]
                print(f"[WARN] Portal failed ({portal['id']}): {type(exc).__name__}")

    unique_notices: dict[str, dict[str, str]] = {}
    for n in all_notices:
        unique_notices[n["id"]] = n

    new_portal_ids = {p["id"] for p in portals} - seen_portals
    silently_baselined = 0
    stale_skipped = 0
    fresh_new_notices: list[dict[str, str]] = []

    for nid, n in unique_notices.items():
        if nid in seen_ids:
            continue
        if not is_first_baseline and n["portal_id"] in new_portal_ids:
            silently_baselined += 1
            continue
        if is_stale_notice_by_year(n["title"], n["url"]):
            stale_skipped += 1
            continue
        fresh_new_notices.append(n)

    print(
        f"[INFO] Total scraped: {len(unique_notices)} | Fresh new notices: {len(fresh_new_notices)} | "
        f"Stale year skipped: {stale_skipped} | New-portal baselined: {silently_baselined}"
    )

    if is_first_baseline:
        print("[INFO] Baseline run - recording existing notices without sending spam alerts.")
    else:
        matched_updates: list[tuple[dict[str, str], dict[str, Any], str, str]] = []
        general_new: list[dict[str, str]] = []

        for notice in fresh_new_notices:
            match = match_existing_post(notice, existing_posts)
            if match is not None:
                post, update_type, reason = match
                matched_updates.append((notice, post, update_type, reason))
            else:
                general_new.append(notice)

        ai_calls_used = 0
        ai_filtered_out = 0
        expired_skipped = 0
        drafts_created = 0
        delegate_updates = os.environ.get("DELEGATE_POST_UPDATES_TO_AGENT6", "true").strip().lower() in ("1", "true", "yes", "on")
        for notice, post, update_type, reason in matched_updates:
            if delegate_updates:
                print(f"[Agent1 Guard] Matched existing WP post #{post.get('id')} ({post.get('title', '')[:60]}) — delegated to Agent 6 ({reason})")
                continue
            ai_data = None
            if GEMINI_API_KEY and ai_calls_used < MAX_AI_EXTRACTIONS_PER_RUN:
                 ai_data, _ = enrich_notice(notice)
                 ai_calls_used += 1
            msg = format_post_update_alert(notice, post, update_type, reason, ai_data)
            send_telegram_message(msg)
            time.sleep(0.5)

        cards: list[str] = []
        card_idx = 0
        for notice in general_new[:MAX_NEW_ALERTS_PER_RUN]:
            ai_data = None
            doc_info: dict[str, Any] = {"is_pdf": False, "text": ""}
            draft_info = None

            if GEMINI_API_KEY and ai_calls_used < MAX_AI_EXTRACTIONS_PER_RUN:
                ai_data, doc_info = enrich_notice(notice)
                ai_calls_used += 1
                if ai_data is not None and ai_data.get("is_genuine_job_notice") is False:
                    ai_filtered_out += 1
                    print(f"[INFO] AI filtered non-job notice: {notice['title'][:80]}")
                    continue
                if is_expired_vacancy(ai_data):
                    expired_skipped += 1
                    print(f"[INFO] Skipped expired notice: {notice['title'][:80]}")
                    continue
                if ai_data is not None and drafts_created < MAX_AUTO_DRAFTS_PER_RUN:
                    draft_info = create_wp_draft_for_notice(
                        notice, ai_data, doc_info, existing_posts
                    )
                    if draft_info is not None:
                        drafts_created += 1

            card_idx += 1
            cards.append(format_enriched_notice_card(card_idx, notice, ai_data, draft_info))

        if len(general_new) > MAX_NEW_ALERTS_PER_RUN:
            cards.append(f"...and {len(general_new) - MAX_NEW_ALERTS_PER_RUN} more notices.")

        if cards:
            header = (
                f"🆕 <b>Vacancy Box AI Researcher: {card_idx} Fresh Notice(s) "
                f"</b>"
            )
            send_chunked_telegram_cards(header, cards)

        print(
            f"[INFO] Alerts sent -> Existing Post Updates: {len(matched_updates)} | "
            f"Verified New Notices: {card_idx} | WP Drafts Created: {drafts_created} | "
            f"AI Filtered Noise: {ai_filtered_out} | Expired Skipped: {expired_skipped} | "
            f"AI Calls Used: {ai_calls_used}"
        )

    seen_ids.update(unique_notices.keys())
    seen_portals.update(p["id"] for p in portals)
    save_json(STATE_FILE, {
        "seen_ids": sorted(seen_ids),
        "seen_portals": sorted(seen_portals),
        "last_run": datetime.now(timezone.utc).isoformat(),
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
