"""Read published vacancies via documented GET endpoints. Form access is authorized separately."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from app.matching.posting import Posted, Window, verdict
from app.portals.base import PortalAdapter
from app.portals.queries import query_track
from app.portals.types import ApplyOutcome, ApplyResult, JobPosting

APIS = {
    "ashby": "https://api.ashbyhq.com",
    "greenhouse": "https://boards-api.greenhouse.io",
    "lever": "https://api.lever.co",
}
ENGINEERING = re.compile(
    r"front.?end|full.?stack|developer|software (?:development )?engineer|(?:AI|LLM|RAG|application|web|product|UI) engineer",
    re.I,
)


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"p", "li", "br", "div", "h2", "h3", "h4"}:
            self.parts.append("\n")


def plain(value):
    parser = PlainText()
    parser.feed(html.unescape(value or ""))
    return "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())


def publication(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, UTC).replace(tzinfo=None)
        dt = datetime.fromisoformat(value)
        return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class PublicBoard(PortalAdapter):
    login_url = ""

    def __init__(self, name, engine):
        super().__init__(engine, APIS[name])
        self.name = name
        self.display_name = name.title()

    async def is_logged_in(self, navigate=True):
        return True  # Public feed requests use no account, browser or credentials.

    async def fetch_details(self, job):
        return job  # Full text is retrieved inside search, solely from the fixed API.

    async def apply(self, job, ctx):
        return ApplyResult(
            ApplyOutcome.EXTERNAL, "Continue to the employer application", external_url=job.external_url or job.url
        )

    async def search(self, query):
        board = query.keywords
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", board):
            raise ValueError("Invalid employer board identifier")
        paths = {
            "ashby": f"/posting-api/job-board/{board}",
            "lever": f"/v0/postings/{board}",
            "greenhouse": f"/v1/boards/{board}/jobs",
        }
        path = paths[self.name]
        stats = query.extra.setdefault("metrics", {})
        stats.update(
            raw_cards=0,
            unique_cards=0,
            fresh_cards=0,
            excluded_age_cards=0,
            unknown_date_cards=0,
            excluded_occupation_cards=0,
            missing_description=0,
            pages=0,
            repeated_cards=0,
        )
        pool = []
        seen = set()
        window = query.extra.get("public_window") or Window(days=query.posted_within_days)
        async with httpx.AsyncClient(base_url=self.base_url, timeout=15, follow_redirects=False) as client:
            for page in range(query.max_pages if self.name == "lever" else 1):
                params = {"mode": "json", "limit": 100, "skip": page * 100} if self.name == "lever" else {}
                response = await client.get(path, params=params)
                response.raise_for_status()
                payload = response.json()
                rows = payload if self.name == "lever" else payload["jobs"]
                stats["pages"] += 1
                for row in rows:
                    if row.get("isListed") is False:
                        continue
                    stats["raw_cards"] += 1
                    key = str(row.get("id") or row.get("jobUrl") or "")
                    if not key or key in seen:
                        stats["repeated_cards"] += 1
                        continue
                    seen.add(key)
                    stats["unique_cards"] += 1
                    date = publication(row.get("first_published") or row.get("publishedAt"))
                    age, _ = verdict(Posted(date) if date else None, window)
                    if age == "out":
                        stats["excluded_age_cards"] += 1
                        continue
                    if not date or age == "unknown":
                        stats["unknown_date_cards"] += 1
                        if not window.all_dates:
                            continue
                    elif not window.all_dates:
                        stats["fresh_cards"] += 1
                    title = row.get("title") or row.get("text") or ""
                    if not ENGINEERING.search(title):
                        stats["excluded_occupation_cards"] += 1
                        continue
                    loc = row.get("location") or row.get("categories", {}).get("location") or ""
                    loc = loc.get("name", "") if isinstance(loc, dict) else loc
                    preferred = query.extra.get("preferred_locations", [])
                    areas = query.extra.get("search_locations", [])
                    priority = (
                        any(place.casefold() in loc.casefold() for place in preferred if place),
                        any(
                            place.casefold() in loc.casefold()
                            for place in areas
                            if place and place.casefold() != "remote"
                        ),
                    )
                    track = query_track(title)
                    pool.append((priority, bool(track), date or datetime.min, key, title, loc, row))
                if self.name != "lever" or len(rows) < 100:
                    break
            yielded = 0
            for _, _, posted, key, title, location, row in sorted(pool, key=lambda item: item[:4], reverse=True):
                url = row.get("jobUrl") or row.get("absolute_url") or row.get("hostedUrl") or ""
                if urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
                    continue
                ref = f"{board}:{key}"
                questions = []
                if self.name == "greenhouse":
                    if not key.isdecimal():
                        continue
                    response = await client.get(f"{path}/{key}", params={"questions": "true"})
                    response.raise_for_status()
                    detail = response.json()
                    description = plain(detail.get("content"))
                    fields_by_section = [*(detail.get("questions") or []), *(detail.get("location_questions") or [])]
                    for question in fields_by_section:
                        fields = question.get("fields") or []
                        if any(f.get("type") == "input_file" and f.get("name") == "resume" for f in fields):
                            continue
                        field = fields[0] if len(fields) == 1 else {}
                        kind = {
                            "input_text": "text",
                            "textarea": "textarea",
                            "multi_value_single_select": "select",
                            "multi_value_multi_select": "checkbox",
                        }.get(field.get("type"), "unknown")
                        questions.append(
                            {
                                "question": question["label"],
                                "required": bool(question.get("required")),
                                "field_type": kind,
                                "options": [str(v["label"]) for v in field.get("values", []) if v.get("label")],
                            }
                        )
                elif self.name == "ashby":
                    description = row.get("descriptionPlain") or plain(row.get("descriptionHtml"))
                else:
                    description = "\n".join(
                        filter(
                            None,
                            [
                                row.get("descriptionPlain"),
                                *(
                                    item.get("text", "") + "\n" + plain(item.get("content"))
                                    for item in row.get("lists", [])
                                ),
                                row.get("additionalPlain"),
                            ],
                        )
                    )
                if not description.strip():
                    stats["missing_description"] += 1
                    continue
                apply_url = row.get("applyUrl") or url
                if urlsplit(apply_url).scheme != "https":
                    apply_url = url
                yield JobPosting(
                    self.name,
                    ref,
                    url,
                    title,
                    row.get("company_name") or board,
                    location=location,
                    posted_at=None if posted == datetime.min else posted,
                    description=description,
                    external_url=apply_url,
                    apply_type="external",
                    details_loaded=True,
                    extra={"public_questions": questions},
                )
                yielded += 1
                if yielded >= query.max_jobs:
                    break
