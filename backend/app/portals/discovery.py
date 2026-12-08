"""Bounded discovery helpers; no application or submission policy."""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.models import utcnow


def complete_description(text):
    text=(text or "").strip()
    return bool(text) and not (len(text)<350 and re.search(r"(?:\.\.\.|…)\s*$",text))


def canonical_url(url):
    if not url:
        return ""
    p = urlsplit(url)
    query = [
        (k, v)
        for k, v in parse_qsl(p.query)
        if not k.lower().startswith("utm_") and k.lower() not in {"ref", "source", "src", "trk", "trackingid", "refid"}
    ]
    has_id = any(
        k.lower() in {"id", "jobid", "job_id", "jid", "gh_jid", "reqid", "requisitionid", "requisition_id"}
        for k, v in query
    )
    if not has_id and p.path.rstrip("/") in {
        "",
        "/jobs",
        "/careers",
        "/career",
        "/search-jobs",
        "/apply",
        "/application",
        "/jobs/search",
    }:
        return ""
    return urlunsplit(
        (
            p.scheme.lower() or "https",
            p.netloc.lower().removeprefix("www."),
            p.path.rstrip("/"),
            urlencode(sorted(query)),
            "",
        )
    )


def identity_relation(a, b):
    if a.portal == b.portal and a.external_id and a.external_id == b.external_id:
        return "same"
    pa = getattr(a, "extra", {}) or (getattr(a, "match_details", {}) or {}).get("discovery_identity", {})
    pb = getattr(b, "extra", {}) or (getattr(b, "match_details", {}) or {}).get("discovery_identity", {})
    ra, rb = pa.get("requisition_id"), pb.get("requisition_id")
    company = lambda s: re.sub(r"\W+", " ", (s or "").lower()).strip()
    if ra and rb and ra != rb:
        return "distinct"
    if ra and rb and company(a.company) and company(a.company) == company(b.company):
        return "same"
    left = {canonical_url(getattr(a, attr, None)) for attr in ["url", "external_url"]} - {""}
    right = {canonical_url(getattr(b, attr, None)) for attr in ["url", "external_url"]} - {""}
    if left & right:
        return "same"
    if a.portal == b.portal:
        return "distinct"
    from app.engine.recorder import fingerprint

    return "potential" if fingerprint(a.company, a.title) == fingerprint(b.company, b.title) else "distinct"


def cached_details(job, posting, hours):
    if not (getattr(job, "match_details", {}) or {}).get("discovery_identity", {}).get("complete_description"):
        return False
    if job.evaluated_at and job.evaluated_at > utcnow():
        return False
    if not hours or not job.evaluated_at or job.evaluated_at < utcnow() - timedelta(hours=hours):
        return False
    if len(job.description or "") < 250 or job.title != posting.title or job.company != posting.company:
        return False
    if canonical_url(job.url) != canonical_url(posting.url):
        return False
    if re.search(r"reposted", posting.posted_text or "", re.IGNORECASE):
        return False
    if posting.posted_at and job.posted_at and posting.posted_at > job.posted_at + timedelta(hours=1):
        return False
    for attr in ["description", "skills", "experience_text", "salary_text", "external_url", "apply_type"]:
        value = getattr(job, attr, None)
        if value:
            setattr(posting, attr, value)
    posting.details_loaded = True
    posting.extra["cached_details"] = True
    return True


class PageProgress:
    def __init__(self, query):
        self.query = query
        self.stale = 0
        self.seen = set()
        self.limit = query.extra.get("repeat_pages_before_stop", 2)
        self.card_counts = {"useful_cards": 0, "excluded_occupation_cards": 0, "excluded_age_cards": 0}

    def count_card(self, job):
        """Keep all sightings, but only plausible cards consume the useful-result budget."""
        from app.portals.queries import unrelated_occupation
        from app.matching.posting import Window, parse_label, posted_of, recency_state

        key = "useful_cards"
        if unrelated_occupation(job.title):
            key = "excluded_occupation_cards"
        elif self.query.posted_within_days:
            now = utcnow()
            posted = posted_of(job) or parse_label(job.posted_text or "", seen=now)
            if posted and recency_state(posted, Window(days=self.query.posted_within_days), now=now) == "out":
                key = "excluded_age_cards"
        self.card_counts[key] += 1
        self.query.extra.setdefault("metrics", {}).update(self.card_counts)
        return self.card_counts["useful_cards"]

    def page(self, ids):
        ids = set(ids)
        new = ids - self.seen
        self.seen.update(ids)
        self.stale = 0 if new else self.stale + 1
        metrics = self.query.extra.setdefault("metrics", {})
        metrics["pages"] = metrics.get("pages", 0) + 1
        metrics["unique_cards"] = len(self.seen)
        if self.stale >= self.limit:
            metrics["termination"] = "repeated_pages"
            return False
        return True


def query_history(session, portal):
    """Reuse existing append-only events; legacy first-query attribution is only a weak prior."""
    from sqlalchemy import select

    from app.models import ApplicationEvent, Job
    from app.portals.queries import compile_queries

    history = {}
    events = session.scalars(
        select(ApplicationEvent)
        .where(ApplicationEvent.type == "search_done")
        .order_by(ApplicationEvent.id.desc())
        .limit(600)
    )
    for event in events:
        d = event.data or {}
        if d.get("portal") != portal or not d.get("query_group"):
            continue
        h = history.setdefault(d["query_group"], {"searches": 0, "unique": 0, "relevant_unique": 0})
        for key in h:
            h[key] += int(
                d.get("new_relevant_unique", d.get(key, 0))
                if key == "relevant_unique"
                else d.get(key, 1 if key == "searches" else 0)
            )
    if history:
        return history
    for job in session.scalars(
        select(Job).where(Job.portal == portal, Job.search_query != "").order_by(Job.id.desc()).limit(1000)
    ):
        specs = compile_queries(portal, [job.search_query])
        if not specs:
            continue
        h = history.setdefault(specs[0].group, {"searches": 1, "unique": 0, "relevant_unique": 0})
        h["unique"] += 1
        h["relevant_unique"] += int(job.decision == "APPLY")
    return history


def discovery_duplicate(session, job, *, include_queued=True):
    from sqlalchemy import case, or_, select

    from app.models import Application, Job, JobStatus

    identities = [Job.fingerprint == job.fingerprint]
    strong = []
    requisition = (job.match_details or {}).get("discovery_identity", {}).get("requisition_id")
    if requisition:
        identities.append(Job.match_details["discovery_identity"]["requisition_id"].as_string() == requisition)
        strong.append(identities[-1])
    for url in [canonical_url(job.url), canonical_url(job.external_url)]:
        if url:
            strong.extend([Job.url == url, Job.external_url == url])
            prefix = url.split("?")[0]
            parts = urlsplit(prefix)
            prefixes = {prefix, urlunsplit((parts.scheme, "www." + parts.netloc, parts.path, "", ""))}
            for value in prefixes:
                identities.extend(
                    [Job.url.startswith(value, autoescape=True), Job.external_url.startswith(value, autoescape=True)]
                )
    candidates = session.scalars(
        select(Job)
        .where(
            Job.id != job.id,
            or_(*identities),
            or_(
                Job.status.in_(
                    [
                        *([JobStatus.QUEUED] if include_queued else []),
                        JobStatus.APPLIED,
                        JobStatus.ALREADY_APPLIED,
                        JobStatus.APPLYING,
                        JobStatus.AWAITING_APPROVAL,
                    ]
                ),
                Job.application.has(Application.submit_attempted.is_(True)),
                Job.application.has(Application.confirmed.is_(True)),
                Job.application.has(Application.verification_state == "user_reported"),
            ),
        )
        .order_by(case((or_(*strong), 0), else_=1) if strong else Job.id.desc(), Job.updated_at.desc())
        .execution_options(yield_per=50)  # bounded batches; never hide an older confirmed requisition after row 100
    )
    potential = None
    for other in candidates:
        state = identity_relation(job, other)
        if state == "same":
            return other, None
        if state == "potential" and other.updated_at >= utcnow() - timedelta(days=60):
            potential = other
    return None, potential
