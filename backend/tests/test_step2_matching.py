"""F01–F03: retained full JDs plus adversarial obligation/tenure cases, without AI or portals."""

import json
from pathlib import Path

import pytest

from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.matching.requirements import analyze_requirements, evaluate_experience, evaluate_obligations
from app.profile import Profile

BANK = json.loads((Path(__file__).parent / "fixtures/matching_audit_60.json").read_text())
# Reviewed from full JD duties, explicit prerequisites and documented candidate evidence.
# Step 2.1: broad service-design and ordinary support-library fit can use sourced transferable evidence.
# Exact prior experience, tenure and screening answers remain separate.
# Step 3: #6634's backend-only JD says "leveraging"; that substring is not RAG evidence.
APPLY = {6682, 6646, 186, 6306, 6683, 6383, 6369, 6345, 6312, 6068, 6311, 6630, 6234, 6232, 6636, 6643, 6638, 6632, 198}
REVIEW = {6687, 6676, 6681, 6668, 6667, 6651, 6377, 6310, 6136, 6645, 6644, 6641, 6629, 187}


@pytest.fixture
def candidate():
    return Profile.model_validate(BANK["candidate"])


@pytest.mark.parametrize("record", BANK["jobs"], ids=lambda j: f"{j['portal']}-{j['id']}")
def test_retained_full_jd(candidate, record):
    job = JobInput(**{k: v for k, v in record.items() if k not in {"id", "portal"}})
    result = JobMatcher(candidate, None).evaluate_rules_only(job)
    expected = "APPLY" if record["id"] in APPLY else "MANUAL_REVIEW" if record["id"] in REVIEW else "SKIP"
    assert result.decision == expected, (result.blockers, result.flags)


def parse(text):
    return analyze_requirements(JobInput(title="Software Engineer", description=text))


def gaps(text, candidate, mine):
    return evaluate_obligations(parse(text), candidate, set(mine))[:2]


@pytest.mark.parametrize(
    "text",
    [
        "Requirements: Backend languages such as Java, C#, Python or Rust.",
        "Requirements: Backend languages (Java, unknown-tool, Python, Rust).",
        "Requirements:\nExperience with one of the following:\nJava / Spring Boot\nPython / FastAPI\nNode.js",
        "Requirements: Python or Java.\nPreferred Skills:\nRust and SFCC",
        "Requirements: React\nNice-to-have: SFCC\nRust is preferred.",
        "Requirements: Server-state/data fetching: React Query (TanStack Query), SWR, RTK Query.",
    ],
)
def test_alternative_and_preferred_technologies(text, candidate):
    assert gaps(text, candidate, {"Python", "FastAPI", "React", "SWR"}) == ([], [])


def test_example_does_not_swallow_subsequent_requirement(candidate):
    b, f = gaps(
        "Minimum Qualifications:\nExperience using caching such as Redis or Solr, including delivery using CQRS, command-based, or event-sourcing patterns.",
        candidate,
        {"Redis"},
    )
    assert not b and any("CQRS" in s for s in f)


def test_required_primary_heading_and_and_group(candidate):
    b, f = gaps(
        "Must have Skills (Primary):\nFrontend React\nBackend Python, Cosmos DB\nAPIs – Rust",
        candidate,
        {"React", "Python"},
    )
    assert not b and any("Rust" in s for s in f) and any("Cosmos DB" in s for s in f)


def test_optional_does_not_hide_separate_java_requirement(candidate):
    b, f = gaps(
        "Requirements:\nPython or Java.\nJava and Spring Boot are mandatory.\nRust is preferred.", candidate, {"Python"}
    )
    assert any("Java" in s for s in b + f)


@pytest.mark.parametrize(
    "text,axis,minimum",
    [
        ("Minimum 6 years of full-stack development experience.", "fullstack", 6),
        ("Minimum 8 years of overall software development experience.", "overall", 8),
        ("Minimum 8 years building frontend web applications.", "frontend", 8),
        ("Minimum 3 years of backend development.", "backend", 3),
        ("Minimum 4 years of experience in React.", "skill", 4),
        ("Minimum 2 years hands-on experience in Node.js and modern frontend technologies.", "skill", 2),
        ("Minimum 1 year building UIs for LLM features.", "ai_ui", 1),
        ("At least 4 years with modern front-end and back-end systems.", "fullstack", 4),
    ],
)
def test_separate_experience_axes(text, axis, minimum):
    req = parse(text).experience
    assert len(req) == 1 and req[0].axis == axis and req[0].minimum == minimum


@pytest.mark.parametrize(
    "text,blocked,review",
    [
        ("Minimum 6 years full-stack development.", True, False),
        ("Minimum 8 years overall software development.", True, False),
        ("Minimum 8 years frontend development.", False, True),
        ("Minimum 4 years in React.", False, True),
        ("At least 4 years with modern front-end and back-end systems.", False, True),
        ("Preferred Skills:\nMinimum 6 years in React.", False, False),
        ("Requirements:\n15 years of full-time education.", False, False),
        ("About Us:\nOur company has 35 years of history.", False, False),
    ],
)
def test_no_borrowed_or_fabricated_tenure(candidate, text, blocked, review):
    b, f, _ = evaluate_experience(parse(text), candidate)
    assert bool(b) == blocked and bool(f) == review


def test_named_language_duration_can_use_one_alternative(candidate):
    candidate.skills.years = {"JavaScript": 6, "TypeScript": 4}
    b, f, _ = evaluate_experience(parse("Requirements:\n5+ years of experience with JavaScript/TypeScript."), candidate)
    assert not b and not f


def test_explicit_minimum_not_tolerance(candidate):
    candidate.matching.experience_tolerance_years = 10
    b, _, _ = evaluate_experience(parse("Minimum 8 years overall software development."), candidate)
    assert b


def test_engineering_degree_and_equivalence(candidate):
    assert gaps("Mandatory: Bachelor of Engineering in Computer Science.", candidate, [])[0]
    assert gaps("Mandatory: Bachelor of Engineering or equivalent related degree.", candidate, []) == ([], [])
    assert gaps("Requirements: Must be proficient in React.", candidate, ["React"]) == ([], [])


def test_duties_establish_tracks_not_title_or_collaboration():
    req = parse(
        "Responsibilities:\nBuild React user interfaces.\nBuild Python backend APIs.\nIntegrate LLM and RAG applications."
    )
    assert {"frontend", "fullstack", "fullstack_ai"} <= set(req.tracks)
    req = parse(
        "Responsibilities:\nBuild React user interfaces.\nCollaborate with backend teams to integrate APIs.\nUse Cursor for coding."
    )
    assert req.tracks == ["frontend"]


def test_fullstack_low_frontend_share_not_global_gate(candidate):
    job = JobInput(
        title="Full Stack Engineer",
        description="Responsibilities:\nBuild React user interfaces.\nDevelop Python backend APIs, database services, workers, queues and monitoring.\nRequirements:\nReact and Python.\nFastAPI and PostgreSQL.\nPreferred Skills:\nJava, Spring Boot, Rust, Snowflake, Cosmos DB, SFCC.",
        location="Bengaluru",
    )
    result = JobMatcher(candidate, None).evaluate_rules_only(job)
    assert result.decision == "APPLY", (result.blockers, result.flags)
    assert not any("minimum is 50%" in s for s in result.blockers)
    assert result.analysis["requirements"]["track_assessments"]["fullstack"]["assigned"]


def test_missing_alternative_duration_is_not_known_failure(candidate):
    candidate.skills.years = {"JavaScript": 2}
    b, f, _ = evaluate_experience(parse("Requirements:\n5+ years with JavaScript/TypeScript."), candidate)
    assert not b and f


def test_explicit_maximum_is_preserved(candidate):
    b, _, _ = evaluate_experience(parse("At most 5 years of overall experience."), candidate)
    assert b


def test_ai_duration_is_not_ui_duration():
    assert parse("Minimum 3 years building AI applications.").experience[0].axis == "ai"


def test_generic_api_knowledge_does_not_invent_microservices(candidate):
    b, f = gaps("Requirements: Experience building microservices.", candidate, {"Python", "FastAPI", "REST APIs"})
    assert not b and f


def test_stated_frontend_share_overrides_keyword_estimate():
    from app.matching.analyzer import analyze_job

    job = next(j for j in BANK["jobs"] if j["id"] == 6676)
    assert analyze_job(JobInput(**{k: v for k, v in job.items() if k not in {"id", "portal"}})).frontend_ratio == 0.7


def test_optional_heading_does_not_require_foreign_tool(candidate):
    assert gaps("Requirements: React\nOptional Tools:\nStrong proficiency in Java.", candidate, {"React"}) == ([], [])


async def test_ai_cannot_fill_unknown_candidate_tenure(candidate):
    from app.ai.job_assistant import JobAssistant
    from tests.conftest import fake_ollama

    candidate.matching.use_ai = True
    candidate.matching.ai_for_ambiguous_only = False
    job = next(j for j in BANK["jobs"] if j["id"] == 6377)
    provider = fake_ollama(
        [
            {
                "is_frontend_role": True,
                "frontend_percentage": 90,
                "relevance_score": 99,
                "important_skills": ["React"],
                "concerns": [],
                "recommendation": "APPLY",
                "confidence": 0.99,
                "summary": "Good fit",
            }
        ]
    )
    r = await JobMatcher(candidate, JobAssistant(provider)).evaluate(
        JobInput(**{k: v for k, v in job.items() if k not in {"id", "portal"}})
    )
    assert r.decision == "MANUAL_REVIEW" and any("ai_ui experience" in f for f in r.flags)


def test_async_capability_is_not_generic_python_or_net(candidate):
    b, f = gaps(
        "Requirements: Knowledge of Python asyncio, C# async/await, or multi-threaded application design.",
        candidate,
        {"Python"},
    )
    assert not b and f


def test_and_or_language_tenure_uses_supported_alternative(candidate):
    candidate.skills.years = {"Python": 8}
    b, f, _ = evaluate_experience(
        parse("Minimum 8 years of practical experience with C# and/or Python development."), candidate
    )
    assert not b and not f


def test_version_and_tool_tenure_remain_precise(candidate):
    candidate.skills.years = {"React": 6, "Generative AI": 3}
    for text in ["Minimum 3 years of experience in React 18.", "Minimum 2 years of experience with GitHub Copilot."]:
        b, f, _ = evaluate_experience(parse(text), candidate)
        assert not b and f
    candidate.skills.years["React 18"] = 3
    b, f, _ = evaluate_experience(parse("Minimum 3 years of experience in React 18."), candidate)
    assert not b and not f


def test_exact_tool_claim_survives_broad_scoring_alias(candidate):
    from app.matching.rules import evaluate_rules

    candidate.skills.secondary.append("GitHub Copilot")
    r = evaluate_rules(
        candidate,
        JobInput(
            title="Frontend Engineer",
            description="Requirements: React and TypeScript.\nGitHub Copilot is mandatory.",
            location="Bengaluru",
        ),
    )
    assert not any("Copilot" in f for f in r.flags + r.blockers)
    candidate.skills.secondary = [s for s in candidate.skills.secondary if s != "GitHub Copilot"]
    r = evaluate_rules(
        candidate,
        JobInput(
            title="Frontend Engineer",
            description="Requirements: React and TypeScript.\nGitHub Copilot is mandatory.",
            location="Bengaluru",
        ),
    )
    assert any("Copilot" in f for f in r.flags)


def test_unneeded_language_examples_cannot_dilute_skill_coverage(candidate):
    m = JobMatcher(candidate, None)
    base = "Responsibilities:\nBuild React frontend interfaces with reusable components and accessible responsive layouts for customer-facing web applications.\nDevelop Python backend APIs.\nRequirements:\nReact and TypeScript.\nBackend languages such as Python"
    plain = m.evaluate_rules_only(JobInput(title="Full Stack Engineer", description=base, location="Bengaluru"))
    examples = m.evaluate_rules_only(
        JobInput(
            title="Full Stack Engineer",
            description=base + ", Java, Rust, C++, Scala, PHP, C#, or Go.",
            location="Bengaluru",
        )
    )
    assert plain.decision == examples.decision == "APPLY"
    assert examples.breakdown["skills"] == plain.breakdown["skills"]
