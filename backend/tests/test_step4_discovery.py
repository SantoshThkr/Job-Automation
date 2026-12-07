"""Offline discovery budgets/identity/cache/recency tests; no browsers, models or submissions."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.db import session_scope
from app.engine.recorder import set_status, upsert_job
from app.matching.posting import Window, parse_date, parse_label, recency_state
from app.models import ApplicationEvent, Job, JobStatus, utcnow
from app.portals.base import SearchQuery
from app.portals.discovery import PageProgress, cached_details, canonical_url, discovery_duplicate, identity_relation
from app.portals.queries import TARGET_TITLES, compile_queries, plan_searches, query_track
from app.portals.types import JobPosting
from tests.test_discovery_runs import JD, _orch, _SamePortal

TITLES = [s for values in TARGET_TITLES.values() for s in values]


@pytest.mark.parametrize("portal", ["naukri", "linkedin", "instahyre"])
def test_all_requested_titles_covered_without_duplicate_queries(portal):
    specs = compile_queries(portal, TITLES)
    assert {s.track for s in specs} == set(TARGET_TITLES)
    assert sum(len(s.aliases) for s in specs) == 30
    assert len({s.group for s in specs}) == len(specs) < 29
    for title in TITLES:
        assert query_track(title)


@pytest.mark.parametrize(
    "title",
    [
        "ML Research Engineer",
        "Data Scientist",
        "Python Backend Developer",
        "React Sales Manager",
        "Model Training Engineer",
        "React Native Developer",
    ],
)
def test_pure_off_track_titles_do_not_become_searches(title):
    assert query_track(title) is None


def test_track_exploration_budget_and_no_permanent_empty_query_ban():
    p = plan_searches(
        "naukri",
        TITLES,
        ["Noida", "Remote"],
        budget=3,
        history={
            s.group: {"searches": 100, "unique": 0, "relevant_unique": 0} for s in compile_queries("naukri", TITLES)
        },
    )
    assert len(p) == 3 and {s.track for s, city in p} == set(TARGET_TITLES)
    assert {plan_searches("naukri", TITLES, ["Noida"], budget=1, seed=s)[0][0].track for s in range(3)} == set(
        TARGET_TITLES
    )
    first = plan_searches("naukri", TITLES, ["Noida", "Remote"], budget=12, seed=1)
    second = plan_searches("naukri", TITLES, ["Noida", "Remote"], budget=12, seed=2)
    assert [(s.group, c) for s, c in first] != [(s.group, c) for s, c in second]
    p = plan_searches(
        "naukri",
        ["Frontend Developer", "React Developer", "Next.js Developer"],
        ["Noida"],
        budget=4,
        history={
            "frontend:react": {"searches": 10, "unique": 100, "relevant_unique": 10},
            "frontend:next": {"searches": 10, "unique": 0, "relevant_unique": 0},
        },
    )
    assert [s.group for s, city in p] == ["frontend:general", "frontend:typescript", "frontend:react", "frontend:next"]


def test_one_overlapping_page_is_not_exhaustion():
    q = SearchQuery("React")
    p = PageProgress(q)
    assert p.page(["a", "b"]) and p.page(["a", "b"]) and p.page(["a", "b", "c"])
    assert p.page(["a", "b", "c"]) and not p.page(["a", "b", "c"])
    assert q.extra["metrics"]["termination"] == "repeated_pages"


def test_identity_preserves_requisitions_and_ignores_tracking_only():
    a = JobPosting("naukri", "1", "https://company.test/apply?id=123&utm_source=x", "Engineer", "Acme")
    b = JobPosting("linkedin", "2", "https://company.test/apply?id=456", "Engineer", "Acme")
    assert identity_relation(a, b) == "potential"
    b.url = "https://company.test/apply?id=123&utm_source=y"
    assert identity_relation(a, b) == "same"
    assert canonical_url("https://company.test/careers?utm_source=x") == ""
    a.url = "https://naukri.test/job/1"
    b.url = "https://linkedin.test/job/2"
    a.extra = {"requisition_id": "R1"}
    b.extra = {"requisition_id": "R2"}
    assert identity_relation(a, b) == "distinct"
    b.url = a.url
    assert identity_relation(a, b) == "distinct"  # explicit different requisitions outrank a shared generic URL


def test_discovery_does_not_merge_company_title_alone(clean_db):
    with session_scope() as s:
        a, _ = upsert_job(s, JobPosting("naukri", "1", "https://naukri.test/jobs/1", "Engineer", "Acme"))
        set_status(s, a, JobStatus.APPLIED, "retained")
        b, _ = upsert_job(s, JobPosting("naukri", "2", "https://naukri.test/jobs/2", "Engineer", "Acme"))
        assert discovery_duplicate(s, b) == (None, None)
        c, _ = upsert_job(s, JobPosting("linkedin", "3", "https://linkedin.test/jobs/3", "Engineer", "Acme"))
        definite, potential = discovery_duplicate(s, c)
        assert definite is None and potential.id == a.id
        a.external_url = "https://co.test/jobs/R1?utm_source=naukri"
        c.title = "Different advertised title"
        c.fingerprint = "different|title"
        c.external_url = "https://co.test/jobs/R1?utm_source=linkedin"
        s.flush()
        definite, potential = discovery_duplicate(s, c)
        assert definite.id == a.id and potential is None
        set_status(s, a, JobStatus.QUEUED, "canonical eligible opening, no submission")
        assert discovery_duplicate(s, c)[0].id == a.id


def test_complete_shorter_updated_jd_and_confirmed_repost_preserve_status(clean_db):
    with session_scope() as s:
        a, _ = upsert_job(
            s, JobPosting("naukri", "x", "https://naukri.test/x", "Engineer", "Acme", description="old " * 300)
        )
        set_status(s, a, JobStatus.APPLIED, "history")
        a.posted_at = utcnow() - timedelta(days=30)
        a.posted_source = "page"
        fresh = JobPosting(
            "naukri",
            "x",
            a.url,
            a.title,
            a.company,
            description="New complete JD.",
            details_loaded=True,
            posted_text="Reposted 2 hours ago",
            posted_at=utcnow() - timedelta(hours=2),
        )
        b, created = upsert_job(s, fresh)
        assert not created and b.id == a.id and b.description == "New complete JD." and b.status == JobStatus.APPLIED
        assert b.posted_at > utcnow() - timedelta(days=1)


def test_detail_cache_is_ttl_and_identity_bound():
    old = SimpleNamespace(
        match_details={"discovery_identity": {"complete_description": True}},
        evaluated_at=utcnow(),
        description="complete JD " * 50,
        title="Engineer",
        company="Acme",
        posted_at=None,
        url="https://co.test/jobs/1",
        skills=["React"],
        experience_text="3-5",
        salary_text="",
        external_url=None,
        apply_type="portal",
    )
    p = JobPosting("naukri", "1", old.url, old.title, old.company)
    assert cached_details(old, p, 6) and p.details_loaded
    p = JobPosting("naukri", "1", old.url, old.title, old.company, posted_text="Reposted 1 hour ago")
    assert not cached_details(old, p, 6)
    old.evaluated_at = utcnow() - timedelta(hours=7)
    assert not cached_details(old, p, 6)


@pytest.mark.parametrize("days", [1, 3, 7])
def test_strict_window_unknown_boundary_and_reposted_labels(days):
    now = utcnow()
    fresh = parse_label("Reposted 2 hours ago", seen=now)
    stale = parse_label(f"{days + 1} days ago", seen=now)
    assert recency_state(fresh, Window(days=days), now=now) == "in"
    assert recency_state(stale, Window(days=days), now=now) == "out"
    assert recency_state(None, Window(days=days), now=now) == "unknown"
    assert recency_state(parse_label(f"{days} days ago", seen=now), Window(days=days), now=now) == "unknown"
    assert parse_date("05/06/2026", now=now) is None


def test_iso_fraction_and_timezone_survive_a_strict_boundary():
    now = datetime(2026, 12, 7, 13, 42, 39, 602536, tzinfo=UTC).replace(tzinfo=None)
    p = parse_date("2026-12-06T19:12:39.602536+05:30", now=now)
    assert p.at == now - timedelta(days=1)
    assert recency_state(p, Window(days=1), now=now) == "in"


class _LateRelevant(_SamePortal):
    async def search(self, q):
        self.searched.append(q.keywords)
        if len(self.searched) < 5:
            for job in ["a", "b"]:
                yield JobPosting(
                    "instahyre",
                    job,
                    "https://test/" + job,
                    "Frontend Engineer",
                    "Co " + job,
                    description=JD,
                    location="Bengaluru",
                    posted_text="1 hour ago",
                    details_loaded=True,
                )
        else:
            yield JobPosting(
                "instahyre",
                "late",
                "https://test/late",
                "Frontend Engineer",
                "Late Co",
                description=JD,
                location="Bengaluru",
                posted_text="1 hour ago",
                details_loaded=True,
            )


async def test_late_query_recovery_after_three_repeat_queries(clean_db, profile, record_property):
    portal = _LateRelevant()
    o = _orch(portal, profile)
    o.profile.search.max_queries_per_portal = 6
    await o.discover_portal("instahyre")
    with session_scope() as s:
        assert s.scalar(select(Job).where(Job.external_id == "late")) is not None
        events = list(s.scalars(select(ApplicationEvent).where(ApplicationEvent.type == "search_done")))
        assert len(events) == 6 and all("relevant_unique" in e.data for e in events)
    assert o.stats["unique_listings"] == 3 and len(portal.searched) == 6
    assert o.stats["relevant"] == 3
    record_property(
        "fixture_metrics",
        json.dumps(
            {
                "case": "late_query",
                "before_queries": 4,
                "after_queries": 6,
                "before_unique": 2,
                "after_unique": 3,
                "before_relevant": 2,
                "after_relevant": 3,
                "before_sightings": 8,
                "after_sightings": o.stats["discovered"],
            }
        ),
    )


async def test_details_can_confirm_a_cross_portal_duplicate_without_application(clean_db, profile):
    with session_scope() as s:
        a, _ = upsert_job(
            s,
            JobPosting(
                "naukri",
                "old",
                "https://naukri.test/old",
                "Senior Frontend Engineer",
                "Acme",
                external_url="https://co.test/jobs/R1",
            ),
        )
        set_status(s, a, JobStatus.APPLIED, "history")
    portal = _SamePortal()
    o = _orch(portal, profile)
    o.engine.fresh_page = AsyncMock()

    async def fetched(p):
        p.external_url = "https://co.test/jobs/R1"
        p.description = JD
        p.details_loaded = True
        return p

    portal.fetch_details = fetched
    await o.handle_posting(
        portal,
        JobPosting(
            "instahyre",
            "new",
            "https://instahyre.test/new",
            "Senior Frontend Engineer",
            "Acme",
            posted_text="1 hour ago",
        ),
    )
    with session_scope() as s:
        assert s.scalar(select(Job).where(Job.external_id == "new")).status == JobStatus.DUPLICATE
    assert o.stats["duplicates"] == 1 and o.stats["apply_attempts"] == 0


@pytest.mark.parametrize("portal", ["naukri", "linkedin", "instahyre"])
async def test_adapters_reach_new_third_page_after_duplicate_second_page(portal, monkeypatch, record_property):
    import importlib

    module = importlib.import_module("app.portals." + portal)

    class Locator:
        first = None

        def __init__(self):
            self.first = self

        def filter(self, **kw):
            return self

        async def count(self):
            return 0 if portal == "linkedin" else 1

    class Engine:
        n = 0
        page = None

        def __init__(self):
            self.page = self

        async def goto(self, url):
            self.n += 1

        async def wait_for_any(self, *a, **kw):
            return "cards", None

        async def scroll_to_load_all(self, *a, **kw):
            pass

        def locator(self, selector):
            assert selector != "h2"
            return Locator()

        async def evaluate(self, code, arg=None):
            return str(self.n)

        async def click(self, *a):
            self.n += 1

        async def wait_for_function(self, code, **kw):
            assert "args.page" in code and kw["arg"]["page"] == self.n

    e = Engine()

    async def cards(*args, **kw):
        return [
            {
                "job_id": str(1 if e.n < 3 else 2),
                "title": "React Engineer",
                "company": "Same company",
                "href": "/jobs/" + str(e.n),
            }
        ]

    monkeypatch.setattr(module, "extract_cards", cards)
    cls = getattr(
        module, {"naukri": "NaukriAdapter", "linkedin": "LinkedInAdapter", "instahyre": "InstahyreAdapter"}[portal]
    )
    a = cls(e, "https://" + portal + ".test")
    a._check_session = AsyncMock() if portal == "naukri" else lambda: None
    q = SearchQuery("React", max_pages=3, max_jobs=50)
    found = [p async for p in a.search(q)]
    assert len(found) == 2 and e.n == 3 and q.repeat_sightings == 1
    record_property(
        "fixture_metrics",
        json.dumps(
            {
                "case": "overlap_page",
                "portal": portal,
                "before_unique": 1,
                "after_unique": len(found),
                "before_pages": 2,
                "after_pages": e.n,
                "after_repeat_cards": q.repeat_sightings,
            }
        ),
    )
