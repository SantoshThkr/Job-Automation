"""Matching accuracy: bounded logic, exact aliases, scoped tenure and transferable fit evidence."""

import json
from pathlib import Path

import pytest

from app.answers.knowledge import CandidateKnowledge
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.matching.requirements import analyze_requirements, evaluate_experience, evaluate_obligations
from app.matching.skills import canonicalize
from app.profile import Profile

BANK = json.loads((Path(__file__).parent / "fixtures/matching_audit_60.json").read_text())


@pytest.fixture
def candidate():
    return Profile.model_validate(BANK["candidate"])


def req(text, title="Software Engineer"):
    return analyze_requirements(JobInput(title=title, description=text))


@pytest.mark.parametrize("cloud", ["AWS", "Azure", "GCP"])
def test_vendor_prefixes_and_oxford_comma_are_one_cloud_choice(candidate, cloud):
    r = req("Requirements: Familiarity with AWS, Microsoft Azure, or Google Cloud Platform.")
    assert r.obligations[0].paths == [["AWS"], ["Azure"], ["GCP"]]
    assert evaluate_obligations(r, candidate, {cloud})[:2] == ([], [])


@pytest.mark.parametrize(
    "expression,expected",
    [
        (
            "Python and (Django or Flask) and (React or Angular)",
            [
                {"Python", "Django", "React"},
                {"Python", "Django", "Angular"},
                {"Python", "Flask", "React"},
                {"Python", "Flask", "Angular"},
            ],
        ),
        ("(Python and Django) or (Node.js and Express)", [{"Python", "Django"}, {"Node.js", "Express"}]),
        ("React or Angular and Generative AI", [{"React", "Generative AI"}, {"Angular", "Generative AI"}]),
        ("Python and Django or Node.js and Express", [{"Python", "Django"}, {"Node.js", "Express"}]),
    ],
)
def test_compound_paths_preserve_every_conjunct(expression, expected):
    r = req("Requirements: " + expression)
    assert len(r.obligations) == 1
    assert [set(p) for p in r.obligations[0].paths] == expected


def test_frontend_alternative_does_not_make_genai_optional(candidate):
    r = req("Requirements: React or Angular and Generative AI technologies.")
    assert evaluate_obligations(r, candidate, {"React"})[1]
    assert evaluate_obligations(r, candidate, {"React", "Generative AI"})[:2] == ([], [])


def test_multiline_choices_preserve_csharp_and_do_not_leak_java(candidate):
    r = req(
        "Required Technical Skills:\nStrong hands-on experience in one or more of the following:\nPython\nC#\nNode.js\nJava\nExperience in at least one framework:\nReact\nAngular"
    )
    assert r.obligations[0].paths == [["Python"], [".NET"], ["Node.js"], ["Java"]]
    assert r.obligations[1].paths == [["React"], ["Angular"]]
    assert evaluate_obligations(r, candidate, {"Python", "React"})[:2] == ([], [])


@pytest.mark.parametrize(
    "a,b", [("CloudFormation", "Terraform"), ("Terraform", "CloudFormation"), ("Ansible", "Terraform")]
)
def test_iac_tools_are_not_qualification_aliases(candidate, a, b):
    assert canonicalize(a) == a and canonicalize(a) != canonicalize(b)
    blockers, flags, _ = evaluate_obligations(req("Requirements: Hands-on experience with " + a), candidate, {b})
    assert not blockers and flags


def test_explicit_required_skill_is_not_cancelled_by_another_choice(candidate):
    r = req("Requirements:\nPython or Java.\nJava is mandatory.", "Java Full Stack Developer")
    assert evaluate_obligations(r, candidate, {"Python"})[0]


def test_summary_conflicting_with_detailed_choice_needs_clarification(candidate):
    r = req(
        "Primary Skills:\nPython, .net hands-on experience\nRequired Technical Skills:\nStrong experience in one or more of the following:\nPython\nC#\nJava",
        ".NET Developer",
    )
    b, f, checks = evaluate_obligations(r, candidate, {"Python"})
    assert not b and f and any(c["classification"] == "ambiguous_employer_requirement" for c in checks)


def test_item_preference_does_not_make_next_requirement_optional(candidate):
    r = req("Qualifications:\nGood to have: React\nExperience with CloudFormation.")
    assert r.obligations[-1].strength == "required"
    assert evaluate_obligations(r, candidate, {"React", "Terraform"})[1]


def test_experience_section_after_preferences_restores_mandatory_minimum():
    r = req(
        "Preferred Skills:\nTerraform\nExperience & Qualifications:\n8+ years overall software development, including at least 3 years with AWS."
    )
    assert len(r.experience) == 2 and all(e.mandatory for e in r.experience)


def test_distributed_systems_never_borrows_overall_tenure(candidate):
    r = req("Qualifications: 3+ years as a senior software engineer working on scalable distributed systems.")
    assert r.experience[0].axis == "distributed_systems"
    b, f, checks = evaluate_experience(r, candidate)
    assert not b and f and checks[0]["state"] == "unknown"


def test_python_and_ai_tenure_are_two_obligations(candidate):
    r = req(
        "Requirements: 6+ years of hands-on experience in Python software engineering and AI application development."
    )
    candidate.skills.years["Python"] = 7
    b, f, checks = evaluate_experience(r, candidate)
    assert not b and any(c["candidate_axis"] == "ai" and c["state"] == "unknown" for c in checks) and f


def test_directly_joined_framework_years_are_not_ignored(candidate):
    r = req("Minimum 4 years of experience in React and TypeScript.")
    candidate.skills.years = {"React": 6}
    b, f, checks = evaluate_experience(r, candidate)
    assert not b and f and any(c["candidate_axis"] == "skill:TypeScript" for c in checks)


@pytest.mark.parametrize("text", ["Experience: 310 years", "47 years of professional software development experience"])
def test_malformed_range_is_not_guessed(text):
    assert req(text).ambiguities


def test_supporting_library_choice_can_use_existing_client_cache_evidence(candidate):
    job = JobInput(
        title="Frontend Engineer",
        description="Responsibilities:\nBuild React web applications.\nRequirements:\nReact and TypeScript.\nServer-state/data fetching: React Query, SWR, RTK Query.",
        location="Bengaluru",
    )
    r = JobMatcher(candidate, None).evaluate_rules_only(job)
    assert r.decision == "APPLY"
    checks = r.analysis["requirements"]["skill_checks"]
    transfer = next(c for c in checks if c["classification"] == "transferable_support")
    assert not transfer["satisfied"] and not transfer["exact_skill_evidence"]
    assert not CandidateKnowledge(candidate).has_skill("React Query")
    assert r.analysis["requirements"]["eligibility_policy"]["submission_authorization_assessed"] is False


def test_explicit_production_library_experience_is_still_held(candidate):
    r = req("Requirements: Must have production experience with React Query.")
    b, f, checks = evaluate_obligations(r, candidate, {"React", "GraphQL", "Apollo Client"})
    assert not b and f and checks[0]["classification"] == "missing_evidence"


def test_linux_transfer_is_not_an_assertion_of_linux_experience(candidate):
    r = req("Requirements: Docker and Linux fundamentals.")
    b, f, checks = evaluate_obligations(r, candidate, {"AWS", "Docker"})
    assert not b and not f and checks[0]["classification"] == "transferable_support"
    assert not CandidateKnowledge(candidate).has_skill("Linux")


def test_unsupported_keyword_is_review_not_incapability(candidate):
    r = req("Requirements: Rust APIs and React.")
    b, f, _ = evaluate_obligations(r, candidate, {"React"})
    assert not b and f


def test_broad_microservices_fit_requires_actual_owned_service_evidence(candidate):
    r = req("Requirements: Backend service design, REST APIs, microservices.")
    b, f, checks = evaluate_obligations(r, candidate, {"Python", "FastAPI", "REST APIs"})
    assert not b and not f and any(c["classification"] == "transferable_support" for c in checks)
    empty = Profile()
    assert evaluate_obligations(r, empty, {"Python", "FastAPI", "REST APIs"})[1]


def test_web_application_duration_does_not_become_every_framework_duration(candidate):
    r = req("Requirements: 5+ years of experience building web applications using React and TypeScript.")
    assert r.experience[0].axis == "frontend"
    candidate.skills.years = {"TypeScript": 1}
    assert evaluate_experience(r, candidate)[:2] == ([], [])


def test_multiline_choice_does_not_require_literal_following_word(candidate):
    r = req("Requirements:\nStrong backend experience with one or more of:\nJava\nNode.js / NestJS\nPython / FastAPI")
    assert len(r.obligations) == 1
    assert evaluate_obligations(r, candidate, {"Python", "FastAPI"})[:2] == ([], [])


def test_path_expansion_is_bounded_and_remains_unresolved(candidate):
    from app.matching.logic import UNRESOLVED

    r = req("Requirements: " + " and ".join(["(React or Angular)"] * 10))
    assert r.obligations[0].paths == [[UNRESOLVED]]
    assert evaluate_obligations(r, candidate, {"React", "Angular"})[1]


def test_alternative_stacks_keep_required_frameworks(candidate):
    r = req(
        "Requirements: Strong backend development experience in at least one stack: Java, Spring Boot and microservices, OR Python, Django and related API frameworks."
    )
    paths = r.obligations[0].paths
    assert [set(p) for p in paths] == [{"Java", "Spring Boot", "Microservices"}, {"Python", "Django"}]
    assert evaluate_obligations(r, candidate, {"Python", "FastAPI"})[1]
    assert evaluate_obligations(r, candidate, {"Python", "Django"})[:2] == ([], [])


def test_unbalanced_group_is_unresolved_not_a_guessed_disqualification(candidate):
    from app.matching.logic import UNRESOLVED

    r = req("Requirements: Python and (Django or Flask")
    assert r.obligations[0].paths == [[UNRESOLVED]]
    assert evaluate_obligations(r, candidate, {"Python", "Flask"})[1]


@pytest.mark.parametrize(
    "text,mine",
    [
        ("Proficiency in modern JavaScript (ES6+) and React.js.", {"JavaScript", "React"}),
        ("Testing (using Jest) and deployment.", {"Jest"}),
        ("Experience with Next.js or Remix (SSR/SSG).", {"Next.js"}),
    ],
)
def test_parenthetical_notation_is_not_a_broken_boolean_group(candidate, text, mine):
    b, f, _ = evaluate_obligations(req("Requirements: " + text), candidate, mine)
    assert not b and not f
