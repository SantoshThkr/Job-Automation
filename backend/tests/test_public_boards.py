from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.engine.workflow import authorization_reason, read_reason
from app.portals.base import SearchQuery
from app.portals.public_boards import PublicBoard
from app.profile import WorkflowConfig


def test_read_permission_does_not_grant_form_or_submit():
    url = "https://employer.example/jobs/7"
    profile = SimpleNamespace(workflow=WorkflowConfig(discovery_origins=[url]))
    assert not read_reason(profile, url, "discovery")
    assert read_reason(profile, url, "description")
    assert authorization_reason(profile, url)
    profile.workflow.permitted_origins = [url]
    assert not authorization_reason(profile, url)
    assert authorization_reason(profile, url, submitting=True)


@pytest.mark.asyncio
async def test_board_uses_publication_and_only_fetches_eligible_details(monkeypatch):
    now = datetime.now(UTC)
    rows = [
        {
            "id": number,
            "title": "Frontend Engineer",
            "absolute_url": f"https://employer.example/{number}",
            "updated_at": now.isoformat(),
            "first_published": published,
        }
        for number, published in enumerate([None, (now - timedelta(days=8)).isoformat(), now.isoformat()], 1)
    ]
    calls = []

    def handler(request):
        assert request.method == "GET"
        assert request.url.host == "boards-api.greenhouse.io"
        calls.append(request.url.path)
        if request.url.path.endswith("/3"):
            return httpx.Response(
                200,
                json={
                    "content": "<p>Build accessible web applications.</p>",
                    "questions": [
                        {
                            "label": "What is your experience with React?",
                            "required": True,
                            "fields": [{"type": "input_text"}],
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"jobs": [*rows, rows[-1]]})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    query = SearchQuery(keywords="example", posted_within_days=3)
    jobs = [job async for job in PublicBoard("greenhouse", None).search(query)]
    assert calls == ["/v1/boards/example/jobs", "/v1/boards/example/jobs/3"]
    assert [job.external_id for job in jobs] == ["example:3"]
    assert jobs[0].description == "Build accessible web applications."
    assert jobs[0].extra["public_questions"][0]["required"]
    metrics = query.extra["metrics"]
    assert [metrics[k] for k in ("fresh_cards", "excluded_age_cards", "unknown_date_cards", "repeated_cards")] == [
        1,
        1,
        1,
        1,
    ]


def test_observed_preference_does_not_change_other_requirements():
    from app.matching.requirements import clauses

    parts = list(clauses("Requirements:\nExperience operating production systems.\nGo or Rust is a strong plus."))
    assert any("production systems" in text and strength == "required" for text, strength, _ in parts)
    assert any("Go or Rust" in text and strength == "preferred" for text, strength, _ in parts)
