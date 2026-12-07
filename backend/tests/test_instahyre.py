"""Phase 7: Instahyre adapter against a local mock of Instahyre's opportunities, job page and apply modal.

Live verification against instahyre.com needs your logged-in session and is not part of the automated tests.
"""

from __future__ import annotations

import pytest

from app.browser.engine import BrowserEngine
from app.engine.context import GateResult
from app.models import AgentMode
from app.portals.base import SearchQuery
from app.portals.instahyre import InstahyreAdapter
from app.portals.types import ApplyOutcome
from tests.helpers import FakeGate, make_ctx

pytestmark = pytest.mark.browser

@pytest.fixture(autouse=True)
def approve_fixture_resume(profile, site_server):
    import hashlib
    profile.workflow.permitted_origins = [site_server]
    profile.workflow.submission_authorized = True
    profile.resumes[0].approved_sha256 = hashlib.sha256(profile.resumes[0].absolute_path.read_bytes()).hexdigest()



@pytest.fixture
async def engine(site_server, tmp_path):
    e = BrowserEngine(headless=True, user_data_dir=tmp_path / "p", screenshot_dir=tmp_path / "s", human_delays=False)
    await e.start()
    yield e
    await e.stop()


@pytest.fixture
def ih(engine, site_server):
    return InstahyreAdapter(engine, f"{site_server}/instahyre")


async def _job(ih, job_id):
    async for j in ih.search(SearchQuery("React", "Bangalore", max_pages=1)):
        if j.external_id == job_id:
            return await ih.fetch_details(j)
    raise AssertionError(job_id)


async def test_login_detection(ih, engine, site_server):
    assert await ih.is_logged_in()
    await engine.context.add_cookies([{"name": "ih_logged_out", "value": "1", "url": site_server}])
    assert not await ih.is_logged_in()

    async def login(page):
        await page.fill("#email", "me@example.com")
        await page.fill("#password", "x")
        await page.click("#login")
        await page.wait_for_url("**/candidate/opportunities/**")
        return GateResult.RESOLVED

    await ih.ensure_logged_in(FakeGate([login]))
    assert await ih.is_logged_in()


async def test_search_dedupes_opportunities_and_search(ih):
    jobs = [j async for j in ih.search(SearchQuery("React", "Bangalore", experience_years=7))]
    assert [j.external_id for j in jobs] == ["5001", "5002", "5003", "5004"]
    assert jobs[0].company == "Nova Payments" and jobs[0].title == "Frontend Developer"
    assert jobs[0].skills == ["React", "TypeScript"] and jobs[2].already_applied
    assert "skills=React" in ih.search_url(SearchQuery("React", "Bangalore", experience_years=7))


async def test_details(ih):
    job = await _job(ih, "5001")
    assert "Requirements" in job.description and job.apply_type == "portal"
    assert job.experience_text == "4 - 8 years"


async def test_apply_with_modal(ih, engine, profile):
    job = await _job(ih, "5001")
    ctx = make_ctx(engine, profile, job, AgentMode.AUTO)
    res = await ih.apply(job, ctx)
    assert res.outcome == ApplyOutcome.APPLIED, res.message
    assert ctx.submits == [True]  # modal opener is preparation, final submit is marked exactly once
    assert any(t == "resume_verified" for t, _ in ctx.events)
    assert await engine.page.evaluate("() => window.ECTC") == "38"


async def test_one_click_apply_and_dry_run(ih, engine, profile):
    job = await _job(ih, "5002")
    ctx = make_ctx(engine, profile, job, AgentMode.DRY_RUN)
    assert (await ih.apply(job, ctx)).outcome == ApplyOutcome.DRY_RUN and ctx.submits == []
    res = await ih.apply(job, make_ctx(engine, profile, job, AgentMode.AUTO))
    assert res.outcome == ApplyOutcome.APPLIED and "successfully applied" in res.confirmation_text


async def test_review_mode_approval(ih, engine, profile):
    job = await _job(ih, "5002")
    gate = FakeGate([GateResult.APPROVE])
    res = await ih.apply(job, make_ctx(engine, profile, job, AgentMode.REVIEW, gate))
    assert res.outcome == ApplyOutcome.APPLIED and gate.calls[0][0] == "review"


async def test_already_applied(ih, engine, profile):
    job = await _job(ih, "5003")
    res = await ih.apply(job, make_ctx(engine, profile, job, AgentMode.AUTO))
    assert res.outcome == ApplyOutcome.ALREADY_APPLIED


def test_search_uses_instahyre_frontend_function_and_singular_location(ih):
    from urllib.parse import parse_qs, urlsplit

    params = parse_qs(urlsplit(ih.search_url(SearchQuery("Next.js", "Bengaluru"))).query)
    assert params["job_functions"] == ["/api/v1/job_function/3"]
    assert params["location"] == ["Bangalore"]
    assert params["skills"] == ["Next.js"]


async def test_numbered_results_are_collected_before_details_replace_the_page(ih, engine, monkeypatch):
    async def load_results(url):
        await engine.page.set_content("""
          <h2>Showing 1 - 1 out of 2 React jobs</h2>
          <div class="job-card" data-job-id="10"><h3>Frontend Developer</h3></div>
          <ul><li ng-click="nthPage(pageNumber)" onclick="
            document.querySelector('h2').textContent='Showing 2 - 2 out of 2 React jobs';
            document.querySelector('.job-card').dataset.jobId='20'">2</li></ul>""")

    monkeypatch.setattr(engine, "goto", load_results)
    found = []
    async for posting in ih.search(SearchQuery("React", "Noida", max_pages=2)):
        found.append(posting.external_id)
        await engine.page.set_content("<h1>Job details</h1>")
    assert found == ["10", "20"]


async def test_native_resume_missing_control_holds_before_one_click(ih, engine, profile):
    job = await _job(ih, "5002")
    await engine.page.locator('input[type=file]').evaluate_all('(els) => els.forEach(e => e.remove())')
    await engine.page.evaluate("() => document.body.insertAdjacentHTML('beforeend','<p>resume-frontend.pdf</p>')")
    ctx = make_ctx(engine, profile, job)
    res = await ih.apply(job, ctx)
    assert res.outcome == ApplyOutcome.MANUAL_ACTION_REQUIRED
    assert 'resume verification' in res.message.lower()
    assert not ctx.submits and not res.submit_attempted


async def test_native_resume_changed_approval_holds(ih, engine, profile):
    job = await _job(ih, "5002")
    profile.resumes[0].approved_sha256 = '0' * 64
    ctx = make_ctx(engine, profile, job)
    res = await ih.apply(job, ctx)
    assert res.outcome == ApplyOutcome.MANUAL_ACTION_REQUIRED and not ctx.submits


async def test_modal_missing_answer_does_not_mark_submission(ih, engine, profile):
    job = await _job(ih, "5001")
    await engine.page.locator('#m').evaluate("e => e.insertAdjacentHTML('afterbegin', '<label for=unknown>Exact professional Rust experience years</label><input id=unknown required>')")
    ctx = make_ctx(engine, profile, job)
    res = await ih.apply(job, ctx)
    assert res.outcome == ApplyOutcome.MANUAL_ACTION_REQUIRED
    assert not res.submit_attempted and not ctx.submits


async def test_actual_radio_values_recover_repeated_question_labels(engine, profile):
    from app.browser.forms import scan_fields
    await engine.page.set_content('''<fieldset><legend>Do you have WebSockets experience?</legend>
      <label>Do you have WebSockets experience?<input type=radio name=ws value=Yes required></label>
      <label>Do you have WebSockets experience?<input type=radio name=ws value=No required></label></fieldset>''')
    fields = await scan_fields(engine.page)
    assert fields[0].option_labels == ['Yes', 'No']
    await engine.page.locator('input').evaluate_all("es => es.forEach(e => e.removeAttribute('value'))")
    fields = await scan_fields(engine.page)
    assert all(not o for o in fields[0].option_labels)  # no invented yes/no from historical malformed labels


async def test_naukri_native_selected_bytes_and_missing_control(engine, profile, site_server):
    from app.portals.naukri import NaukriAdapter
    from app.portals.types import JobPosting
    adapter = NaukriAdapter(engine, site_server + '/naukri')
    job = JobPosting('naukri', '10012000000', site_server + '/naukri/job-10012000000.html', 'Frontend Developer', 'Synthetic')
    await engine.goto(job.url)
    ctx = make_ctx(engine, profile, job)
    assert not await ctx.verify_native_resume(engine.page)
    await engine.page.locator('input[type=file]').evaluate_all('(es) => es.forEach(e => e.remove())')
    result = await adapter.apply(job, ctx)
    assert result.outcome == ApplyOutcome.MANUAL_ACTION_REQUIRED
    assert not ctx.submits and 'resume verification' in result.message.lower()


async def test_naukri_native_verified_file_reaches_simulated_confirmation(engine, profile, site_server):
    from app.portals.naukri import NaukriAdapter
    from app.portals.types import JobPosting
    adapter = NaukriAdapter(engine, site_server + '/naukri')
    job = JobPosting('naukri','10012000000',site_server+'/naukri/job-10012000000.html','Frontend Developer','Synthetic')
    await engine.goto(job.url)
    ctx=make_ctx(engine, profile, job)
    result=await adapter.apply(job, ctx)
    assert result.outcome==ApplyOutcome.APPLIED, result.message
    assert ctx.submits==[True] and any(t=='resume_verified' for t,_ in ctx.events)
