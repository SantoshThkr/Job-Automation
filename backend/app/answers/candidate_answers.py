"""Deterministic control answers from the shared scoped evidence projection."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from app.answers.question_bank import Answer
from app.candidate import CandidateEvidence, identity


def _missing(note):
    return Answer(None, 0, "profile", needs_review=True, note=note, sources=["candidate_facts"])


def _salary(ctx, p, q, evidence):
    if not re.search(r"ctc|salary|compensation|(?:expected|desired) pay|^expected annual$", q):
        return None
    if "currency" in q:
        return None
    if re.search(
        r"equity|unpaid|no compensation|(?:accept|okay|comfortable|agree|willing)[^.?]{0,100}(?:salary|compensation|pay|ctc)|(?:salary|compensation|pay|ctc)[^.?]{0,100}(?:acceptable|okay|comfortable)",
        q,
    ):
        return _missing("Employer-specific compensation acceptance is not a reusable candidate fact")
    expected = bool(re.search(r"expected|expecting|expectation|desired|targeting|\bectc\b", q))
    last = bool(
        re.search(r"last.?drawn|last (?:ctc|salary|compensation)|(?:current\s*[/|]\s*last|last\s*[/|]\s*current)", q)
    )
    if (not expected and not last and evidence.engagement() == "freelance"
            and re.search(r"current|present|(?:your|^\s*) ctc|^ctc\b", q)):
        if ctx.field_type not in {"text", "textarea", "contenteditable"} or ctx.options:
            return _missing("Current freelance income/compensation is unconfirmed; last permanent CTC is separate")
        text = "Currently freelancing; current compensation/freelance income is not confirmed."
        if p.professional.last_drawn_ctc_lpa is not None:
            text += f" Last drawn permanent-employment total CTC: {p.professional.last_drawn_ctc_lpa:g} LPA."
        if "notice" in q and p.professional.notice_period_days == 0:
            text += " Notice period: 0 days."
        if ctx.max_length and len(text) > ctx.max_length:
            return _missing("Control is too short to preserve freelance/current versus historical pay meaning")
        return Answer(text, .98, "profile", sources=["employment.engagement_type", "professional.last_drawn_ctc_lpa"],
                      note="Freelance status is confirmed; income is not. No salary or availability inferred.")
    if re.search(r"minimum acceptable|minimum.*(?:accept|join)|lowest|walk.away|willing to accept|accept.*offer", q):
        return _missing("Minimum acceptable pay or acceptance of an employer offer is not an expected CTC range")
    expectation = evidence.fact("preference.expected_ctc")
    if expected or "negotiab" in q:
        if not expectation:
            return _missing("Expected compensation confirmation is missing, conflicting or stale")
        if "negotiab" in q:
            return Answer(
                "Yes" if p.professional.salary_negotiable else "No",
                0.99,
                "profile",
                yes_no=p.professional.salary_negotiable,
                sources=[expectation.source],
                note="Recorded expectation negotiability; no employer offer accepted",
            )
    if (
        (expected or last or p.professional.employed is not False)
        and re.search(r"in.hand|take.home|\bnet\b|\bgross\b|\bfixed\b|\bbase\b|exclude.*(?:bonus|incentive)", q)
        and not re.search(r"total.*\(base.*(?:bonus|commission)", q)
    ):
        return _missing("Total CTC does not establish fixed/base, gross salary, take-home or component breakdown")
    if re.search(r"\busd\b|\bus\s*\$|\$|dollars?|\beur\b|euros?|\bgbp\b|pounds?|\baed\b|\bsgd\b|hourly", q):
        return _missing("Only INR annual CTC is confirmed; currency/hourly conversions are not established")
    if (
        ctx.job
        and re.search(
            r"united states|\busa?\b|united kingdom|\buk\b|canada|germany|singapore|dubai|australia",
            ctx.job.location or "",
            re.IGNORECASE,
        )
        and not re.search(r"\binr\b|lpa|lakh|lac|rupees|₹", q)
    ):
        return _missing("Foreign job compensation currency is unspecified; INR must not be assumed")
    if expected:
        lo, hi = expectation.minimum, expectation.maximum
        source = expectation.source
    elif last:
        lo = hi = p.professional.last_drawn_ctc_lpa
        source = "professional.last_drawn_ctc_lpa"
    else:
        if not re.search(r"current|present|(?:your|^\s*) ctc|^ctc\b", q):
            return None
        if p.professional.employed is not False:
            return None
        if evidence.records("employment.employed") and not evidence.fact("employment.employed"):
            return _missing("Current employment needs fresh confirmation")
        if ctx.field_type not in {"text", "textarea", "contenteditable"} or ctx.options:
            return _missing("No numeric current compensation is confirmed while unemployed; last drawn is separate")
        suffix = (
            f" Last drawn total CTC: {p.professional.last_drawn_ctc_lpa:g} LPA."
            if p.professional.last_drawn_ctc_lpa is not None
            else ""
        )
        text = "Not currently employed; no current employment salary." + suffix
        if ctx.max_length and len(text) > ctx.max_length:
            text = "Not currently employed"
        if "notice" in q:
            text += " Notice period: 0 days." if p.professional.notice_period_days == 0 else ""
        if ctx.max_length and len(text) > ctx.max_length:
            return _missing("Control is too short to preserve the unemployment qualification")
        return Answer(
            text,
            0.98,
            "profile",
            sources=["employment.employed", "professional.last_drawn_ctc_lpa"],
            note="Free text explicitly distinguishes unemployment from historical CTC; numeric controls remain held",
        )
    if lo is None or hi is None:
        return _missing("The requested compensation fact is unavailable")
    monthly = bool(re.search(r"monthly|per month", q))
    # An annual total / 12 is a monthly CTC equivalent, never a gross or take-home salary claim.
    scale = Decimal(100000) / (12 if monthly else 1)
    if re.search(r"lpa|lakh|lac", q) and not monthly:
        scale = Decimal(1)
    elif re.search(r"thousands?", q):
        scale /= 1000
    elif not monthly and not re.search(r"inr|rupees|₹|annual|per annum|numbers", q) and ctx.field_type != "number":
        scale = Decimal(1)
    low, high = Decimal(str(lo)) * scale, Decimal(str(hi)) * scale
    if ctx.options:
        from app.answers.options import parse_option_range, real_options

        matches = []
        for option in real_options(ctx.options):
            cleaned = re.sub(r"(?<=\d),(?=\d)", "", option)
            rng = parse_option_range(cleaned)
            if not rng:
                continue
            option_scale = Decimal(1) if re.search(r"lpa|lakh|lac", option, re.IGNORECASE) else scale
            if re.search(r"\d{6,}", cleaned):
                option_scale = Decimal(100000) / (12 if monthly else 1)
            a, b = rng
            if Decimal(str(a)) <= Decimal(str(lo)) * option_scale and Decimal(str(hi)) * option_scale <= Decimal(
                str(b)
            ):
                matches.append((b - a, option))
        if matches:
            return Answer(
                min(matches)[1],
                0.98,
                "profile",
                sources=[source],
                note="Entire confirmed compensation interval fits the offered option",
            )
        return _missing("No offered compensation option contains the whole confirmed interval")
    if re.match(r"(?:are|is|can|will|would|do)\b", q) or ctx.field_type in {"radio", "checkbox"}:
        return _missing("Specific compensation threshold or employer commitment needs an explicit compatible fact")
    if low != high and ctx.field_type == "number":
        return _missing("Expected CTC is a range; no exact target or range endpoint selected")
    fmt = lambda n: (
        format(n.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f").rstrip("0").rstrip(".")
        if n % 1
        else str(int(n))
    )
    shown = fmt(low) if low == high else fmt(low) + "–" + fmt(high)
    unit = (
        "monthly INR CTC equivalent"
        if monthly
        else "LPA"
        if scale == 1
        else "thousand INR per annum"
        if scale == 100
        else "INR per annum"
    )
    if ctx.field_type != "number":
        shown += " " + unit + (" (negotiable)" if expected else "")
        if monthly and (low % 1 or high % 1):
            shown = "Approximately " + shown
    if ctx.max_length and len(shown) > ctx.max_length:
        return _missing("Control is too short for the confirmed interval, units and context")
    return Answer(
        shown,
        0.98,
        "profile",
        sources=[source],
        note=("Expected total CTC range" if expected else "Last-drawn total CTC, not current salary")
        + "; deterministic unit conversion",
    )


def _bound_answer(ctx, duration, months=False):
    lo = duration.minimum * (12 if months else 1)
    hi = None if duration.maximum is None else duration.maximum * (12 if months else 1)
    note = "Confirmed " + duration.scope + " duration; " + duration.source
    if ctx.options:
        from app.answers.options import parse_option_range, real_options

        candidates = []
        for o in real_options(ctx.options):
            if re.fullmatch(r"(?:experienced|working professional)", o, re.IGNORECASE) and lo > 0:
                return Answer(o, 0.98, "profile", note=note, sources=[duration.source])
            rng = parse_option_range(o)
            if not rng:
                continue
            a, b = rng
            scale = (
                12
                if re.search(r"month", o, re.IGNORECASE) and not months
                else 1 / 12
                if re.search(r"year", o, re.IGNORECASE) and months
                else 1
            )
            # Compare in the option's unit, preserving strict boundaries and approximate precision.
            if re.search(r"more than|over|above|^\s*>(?!=)", o, re.IGNORECASE) and lo * scale <= a:
                continue
            if re.search(r"less than|under|below|^\s*<(?!=)", o, re.IGNORECASE) and (hi is None or hi * scale >= b):
                continue
            if a == b and not duration.exact:
                continue
            if a <= lo * scale and (hi is not None and hi * scale <= b or hi is None and b == float("inf")):
                candidates.append((b - a, o))
        if candidates:
            return Answer(min(candidates)[1], 0.98, "profile", note=note, sources=[duration.source])
        return _missing(note + "; no offered option contains the complete confirmed duration")
    if duration.exact:
        return Answer(
            f"{lo:g}",
            0.99,
            "profile",
            numeric=duration.minimum,
            unit_scale=1 / 12 if months else 1,
            note=note,
            sources=[duration.source],
        )
    if ctx.field_type == "number" or ctx.options:
        return _missing(note + "; range cannot be replaced by a scalar or incompatible option")
    return Answer(
        f"{lo:g}" + (f"–{hi:g}" if hi is not None else "+") + (" months" if months else " years"),
        0.98,
        "profile",
        note=note,
        sources=[duration.source],
    )


def resolve_candidate(ctx, p, q):
    evidence = CandidateEvidence(p)
    if not evidence.facts:
        return None
    if re.search(r"what\s*(?:%|percentage)|share of (?:your )?time|percentage of (?:your )?(?:time|code)", q):
        return _missing("Daily time/code percentages are not established by capability or duration facts")
    if re.fullmatch(r"(?:company|employer) name|(?:job )?title|designation", q) and not ctx.section and not ctx.options:
        return _missing("Bare employment label needs current/last/applied-role/work-entry context")
    if re.search(r"home\s*town|native (?:place|city|town)", q) and p.personal.hometown:
        if re.search(r"street|postal|pin code|full address", q):
            return _missing("Hometown does not establish a full address or postal code")
        value = p.personal.hometown.split(",")[0] if "city" in q else p.personal.hometown
        return Answer(value, .99, "profile", sources=["personal.hometown"], note="Hometown, not current/preferred location or permanent address")
    if evidence.engagement() == "freelance":
        if re.search(r"looking for.*next.*role", q) and "expect from" in q:
            return _missing("Specific employer/role expectations have not been confirmed")
        if re.search(r"direct payroll|payroll employee|employment restrictions|post.employment restrictions", q):
            return _missing("Freelance status does not establish payroll arrangements or employment restrictions")
        current_label = r"(?:(?:what is|what's|please enter|your)\s+)?(?:your\s+)?(?:current|present) "
        if re.fullmatch(current_label + r"(?:company|employer|organi[sz]ation)(?: name)?[ ?]*", q):
            return Answer(p.professional.current_company + " (freelance engagement)", .99, "profile",
                          sources=["professional.current_company", "employment.engagement_type"])
        if re.fullmatch(current_label + r"(?:(?:job )?title|designation|role)[ ?]*", q):
            return Answer(p.professional.current_title, .99, "profile", sources=["professional.current_title"])
        if re.search(r"why.*leav\w*.*current (?:position|role|job)", q):
            return _missing("Reason for leaving the current freelance engagement is not confirmed")
        if re.fullmatch(r"(?:your )?(?:last|previous) permanent (?:employer|company)(?: name)?[ ?]*", q):
            return Answer(p.professional.last_employer, .99, "profile", sources=["professional.last_employer"])
        if re.search(r"currently employed|currently working|are you employed|employment status|permanent.*(?:employed|employee)|(?:employed|employment).*permanent", q):
            if re.search(r"permanent|full.time|salaried", q):
                return Answer("No", .99, "profile", yes_no=False, sources=["employment.permanent_employed"])
            offered = next((o for o in ctx.options if re.fullmatch(r"freelanc(?:e|er|ing)", o.strip(), re.I)), None)
            if offered:
                return Answer(offered, .99, "profile", sources=["employment.engagement_type"])
            if "currently working" in q and (ctx.options or ctx.field_type in {"radio", "checkbox"}):
                return Answer("Yes", .99, "profile", yes_no=True, sources=["employment.engagement_type"])
            if ctx.options or ctx.field_type in {"radio", "checkbox"}:
                return _missing("Currently freelance, not permanently employed; this binary/control needs compatible employment meaning")
            return Answer("Currently freelancing as " + p.professional.current_title + " at " + p.professional.current_company
                          + "; not in permanent employment", .99, "profile", sources=["employment.engagement_type", "employment.permanent_employed"])
    employment = evidence.fact("employment.employed")
    if re.search(r"why.*leaving.*current (?:position|role|job)", q) and employment and employment.value is False:
        return Answer(
            "I am not currently employed"
            + (
                "; my last working day was " + p.professional.last_working_day
                if p.professional.last_working_day
                else ""
            )
            + ".",
            0.98,
            "profile",
            sources=[employment.source, "professional.last_working_day"],
            note="Corrected false current-employment premise; no reason for the past departure invented",
        )
    # A multi-select asks about each offered capability, not the word 'experience' as a duration.
    if ctx.field_type == "checkbox_group" and ctx.options and re.search(r"experience|skills|hands.on", q):
        from app.answers.knowledge import CandidateKnowledge

        knowledge = CandidateKnowledge(p)
        picked = []
        for option in ctx.options:
            aliases = {
                "components": "React",
                "hooks": "React Hooks",
                "state management": "Redux",
                "performance optimization": "Web Performance",
                "restful services": "REST APIs",
                "ai/ml technologies": "Generative AI",
            }
            topic = aliases.get(option.lower(), option)
            if re.search(r"none|select|above|skip", option, re.IGNORECASE):
                continue
            supported = knowledge.has_skill(topic)
            if "professional" in q:
                supported = evidence.usage(topic, "professional") is True or any(
                    topic in f.skills for f in knowledge.facts if f.scope == "professional" and f.kind == "role"
                )
                if topic == "React Hooks":
                    supported = any(
                        re.search(r"\bhooks?\b", f.text, re.IGNORECASE) and "React" in f.skills
                        for f in knowledge.facts
                        if f.kind in {"role", "resume_skill"}
                    )
            if supported:
                picked.append(option)
        return (
            Answer(
                "; ".join(picked),
                0.97,
                "profile",
                choices=picked,
                sources=["candidate_facts", "professional.work_history", "resume skill evidence"],
                note="Only individually supported offered capabilities selected",
            )
            if picked
            else _missing("No supplied option has compatible capability evidence")
        )
    # Explicit historical employment labels never mean current employment.
    if re.fullmatch(r"(?:most recent|latest|last|previous) (?:job )?(?:title|designation)", q):
        employer = p.professional.last_employer
        role = next((w for w in p.professional.work_history if w.company == employer), None)
        if role and role.title:
            return Answer(
                role.title,
                0.98,
                "profile",
                sources=["professional.work_history"],
                note="Recorded last-employer title; not current employment or leadership",
            )
    if re.fullmatch(r"last\s*[/|]\s*current company name", q) and p.professional.last_employer:
        return Answer(
            p.professional.last_employer + (" (last permanent employer; currently freelancing)" if evidence.engagement() == "freelance" else " (last employer; not currently employed)"),
            0.98,
            "profile",
            sources=["professional.last_employer", "employment.employed"],
        )
    if (
        re.fullmatch(r"current (?:organisation|organization)(?: name)?", q)
        and evidence.fact("employment.employed")
        and p.professional.employed is False
    ):
        return Answer("Not currently employed", 0.99, "profile", sources=["employment.employed"])
    if ctx.options and any(re.search(r"position applied for", o, re.IGNORECASE) for o in ctx.options):
        from app.answers.question_bank import h_position_choice

        return h_position_choice(ctx, p, q)
    if (
        re.search(r"residing or willing to relocate", q)
        and p.work_preferences.willing_to_relocate
        and ctx.field_type == "checkbox_group"
    ):
        from app.answers.options import real_options
        from app.matching.analyzer import normalize_city

        choices = [
            o
            for o in real_options(ctx.options)
            if not re.search(r"skip|prefer not|none", o, re.IGNORECASE) and normalize_city(o)
        ]
        return (
            Answer(
                "; ".join(choices),
                0.97,
                "profile",
                choices=choices,
                sources=["work_preferences.willing_to_relocate"],
                note="Offered relocation cities, not current residence or preferred-city priority",
            )
            if choices
            else _missing("No recognizable offered relocation city")
        )
    for key, pattern in [
        ("employment.employed", r"notice period|immediate joiner"),
        ("preference.contract", r"contract (?:role|position)|contract role|looking for contract"),
        ("preference.us_shifts", r"us (?:shifts?|hours)"),
    ]:
        if re.search(pattern, q) and evidence.records(key) and not evidence.fact(key):
            return _missing("The applicable employment/preference confirmation has expired or conflicts")
    employer_query = bool(
        re.fullmatch(
            r"(?:(?:what is|what's|please enter|your)\s+)?(?:your\s+)?(?:current|present) (?:company|employer|title|designation|job title)(?: name)?[ ?]*",
            q,
        )
    )
    if employer_query and evidence.records("employment.employed") and not evidence.fact("employment.employed"):
        return _missing("Employment confirmation has expired or conflicts")
    if re.search(r"date of birth|\bdob\b", q) and p.personal.date_of_birth:
        from app.answers.question_bank import format_date_for, parse_profile_date

        d = parse_profile_date(p.personal.date_of_birth)
        if d:
            return Answer(
                d.isoformat() if ctx.field_type == "date" else format_date_for(q, d) or d.isoformat(),
                0.99,
                "profile",
                sources=["personal.date_of_birth"],
            )
    if employer_query and re.search(r"title|designation", q) and p.professional.employed is False:
        return Answer("Not currently employed", 0.99, "profile", sources=["professional.employed"])
    yn = (
        bool(re.match(r"(?:do|did|have|has|are|is|can|will|would)\b", q))
        or ctx.field_type in {"radio", "checkbox"}
        or bool(ctx.options and all(o.lower() in {"yes", "no"} for o in ctx.options))
    )
    if re.search(r"pf (?:account|number)|provident fund", q) and not re.search(
        r"enter|provide.*number|what.*number", q
    ):
        f = evidence.fact("employment.pf_available")
        if f:
            return Answer("Yes" if f.value else "No", 0.99, "profile", yes_no=bool(f.value), sources=[f.source])
    if re.search(r"currently employed|currently working|are you employed|employment status", q):
        f = evidence.fact("employment.employed")
        if f:
            return Answer(
                "Employed" if f.value else "Unemployed" if "status" in q else "No",
                0.99,
                "profile",
                yes_no=bool(f.value),
                sources=[f.source],
            )
        if evidence.records("employment.employed"):
            return _missing("Employment confirmation has expired or conflicts")
    if employer_query and re.search(r"company|employer", q) and p.professional.employed is False:
        return Answer("Not currently employed", 0.99, "profile", sources=["professional.employed"])
    if (
        re.fullmatch(r"(?:your )?(?:most recent|last|previous) (?:employer|company)(?: name)?[ ?]*", q)
        and p.professional.last_employer
    ):
        return Answer(p.professional.last_employer, 0.99, "profile", sources=["professional.last_employer"])
    if re.search(r"(?:regular|correspondence|mode of study|education.*mode|study.*mode)", q):
        degree = (
            "MCA"
            if re.search(r"mca|post.?grad|master", q)
            else "BCA"
            if re.search(r"bca|under.?grad|bachelor", q)
            else None
        )
        if degree:
            e = next((e for e in p.professional.education if e.degree == degree), None)
            if e and e.study_mode:
                regular = e.study_mode.lower() == "regular"
                return Answer(
                    ("Yes" if regular else "No") if yn and "regular" in q else e.study_mode,
                    0.99,
                    "profile",
                    yes_no=regular if yn and "regular" in q else None,
                    sources=["professional.education"],
                )
    salary = _salary(ctx, p, q, evidence)
    if salary is not None:
        return salary
    if re.search(r"join|start date|available.*start", q) and not re.search(r"notice period|immediate joiner", q):
        f = evidence.fact("availability.joining_days")
        if f:
            if yn or ctx.options or ctx.field_type in {"number", "date"}:
                return _missing(
                    "Joining was stated as conditional within 5–7 days; confirm current availability for a firm date/commitment"
                )
            return Answer(
                f"Within {f.minimum:g}–{f.maximum:g} days, subject to current availability",
                0.96,
                "profile",
                sources=[f.source],
            )
        if evidence.records("availability.joining_days"):
            return _missing("Conditional joining availability needs a current confirmation")
    if re.search(r"us (?:shifts?|hours)|united states.*shifts?", q) and not re.search(
        r"\d\s*(?:am|pm|:)|weekend|rotating", q
    ):
        f = evidence.fact("preference.us_shifts")
        if f:
            return Answer("Yes", 0.99, "profile", yes_no=True, sources=[f.source])
    if re.search(r"how many.*(?:pwa|progressive web).*projects|how many projects.*pwa", q):
        f = evidence.fact("capability.PWA_projects")
        if f:
            return Answer(str(int(f.value)), 0.99, "profile", numeric=float(f.value), sources=[f.source])
    if re.search(r"how many", q) and not re.search(r"years?|months?|days?|weeks?|hours?", q):
        return _missing("The requested count is not established by a general capability or duration")
    from app.answers.intent import question_skills

    topics = [identity(s) for s in question_skills(q)]
    if (
        not topics
        and re.search(r"(?:experience|experince).*\b(?:with|using|in|as)\b", q)
        and not re.search(
            r"full[ -]?stack|front[ -]?end|back[ -]?end|software (?:development|engineering)|web (?:application )?development|ui development|\bin (?:it|years|months)\b",
            q,
        )
    ):
        return _missing("Specific domain or role experience is not established by overall tenure")
    if (
        re.search(r"professional experience|software development", q)
        and re.search(r"full[ -]?stack", q)
        and len(re.findall(r"\d+\s*(?:years?|[-–])", q)) > 1
    ):
        return _missing("Compound overall and full-stack duration requirements need separate evidence checks")
    # Identities that broad relevance aliases must never turn into a personal fact.
    precise = {
        "service workers": "Service Workers",
        "service worker": "Service Workers",
        "workbox": "Workbox",
        "offline support": "Offline Support",
        "push notifications": "Push Notifications",
        "langchain": "LangChain",
        "langgraph": "LangGraph",
        "apollo client": "Apollo Client",
        "apollo server": "Apollo Server",
        "codex": "Codex",
        "django rest framework": "Django REST Framework",
    }
    for word, topic in precise.items():
        if word in q:
            topics = [topic]
            break
    if re.search(r"\b(?:ms sql|sql server|mysql)\b", q) and not re.search(r"\bor\b|such as|e\.g", q):
        topics = ["MySQL" if "mysql" in q else "SQL Server"]
        if re.search(r"years?|months?|how long", q) and not evidence.duration(topics[0]):
            return _missing("Generic SQL duration does not establish " + topics[0] + " professional tenure")
    if re.search(r"full[ -]?stack", q):
        topics = ["fullstack"]
    elif re.search(r"back[ -]?end experience|years.*back[ -]?end", q):
        topics = ["backend"]
    elif re.search(r"front[ -]?end experience|years.*front[ -]?end|ui development|web (?:application )?development", q):
        topics = ["frontend"]
    elif (
        re.search(r"overall|total.*experience|professional experience|software engineering", q)
        and not topics
        or not topics
        and re.fullmatch(
            r"(?:how many |what is your |your )?(?:years? of )?(?:work |professional |it )?experience(?: do you have)?[ ?]*",
            q,
        )
    ):
        topics = ["overall"]
    if re.search(r"relevant.*experience", q) and not topics:
        topics = ["fullstack" if ctx.job and re.search(r"full.?stack", ctx.job.title, re.IGNORECASE) else "frontend"]
    if not topics:
        return None
    if re.search(r"(?:ai|llm|chat).*(?:chat ui|streaming interfaces|streaming ui)|ai chat (?:ui|interfaces)", q):
        topics = ["AI Chat UI"]
    scope = (
        "administration"
        if re.search(r"administration|administering|infrastructure ownership", q)
        else "ownership"
        if re.search(r"ownership|owned end.to.end|owning features|team leadership|architecture leadership", q)
        else "personal"
        if re.search(r"personal|hobby", q)
        else "production"
        if re.search(r"production|shipped|live applications", q)
        else "professional"
    )
    duration_question = (
        bool(re.search(r"years?|months?|how long", q))
        or ctx.field_type in {"number", "select"}
        and "experience" in q
        and not yn
    ) and bool(re.search(r"experience|used|worked|working|knowledge|building|years.*(?:react|python|node)", q))
    if duration_question:
        ds = [evidence.duration(topic, scope) for topic in topics]
        if re.search(r"\bmern\b|\bmean\b", q):
            return _missing("Separate technology durations do not establish combined-stack tenure")
        if len(topics) > 1 and set(topics) & {"SQL", "PostgreSQL", "MongoDB", "MySQL", "SQL Server"}:
            if ctx.field_type in {"text", "textarea"} and not ctx.options and not yn:
                values=[]
                for topic,d in zip(topics,ds):
                    if d:
                        amount=f"{d.minimum:g}"if d.exact else f"{d.minimum:g}–{d.maximum:g}"if d.maximum is not None else f"{d.minimum:g}+"
                        values.append(topic+": "+amount+" years")
                    else: values.append(topic+": professional tenure unconfirmed")
                return Answer("; ".join(values), .98, "profile", sources=[d.source for d in ds if d],
                              note="Separate per-technology tenure, not one inferred aggregate or equivalent product duration")
            return _missing("A single exact combined database tenure is not established by separate tool durations")
        if not any(ds) and not any(
            evidence.records("experience." + topic) or evidence.records("skill." + topic) for topic in topics
        ):
            return None
        if any(d is None for d in ds):
            return _missing("Exact scoped experience is unknown or conflicting: " + ", ".join(topics))
        # Multi-skill compound semantics are handled by existing groups, using shared per-skill values.
        if len(ds) > 1:
            return None
        d = ds[0]
        threshold = re.search(r"(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|months?)", q)
        if yn and threshold:
            needed = float(threshold[1]) / (12 if "month" in threshold[0] else 1)
            answer = True if d.minimum >= needed else False if d.maximum is not None and d.maximum < needed else None
            if answer is None:
                return _missing("Confirmed range straddles the requested threshold")
            return Answer("Yes" if answer else "No", 0.99, "profile", yes_no=answer, sources=[d.source])
        return _bound_answer(ctx, d, "month" in q and "years and months" not in q)
    if yn or re.search(r"do you have|have you|are you familiar", q):
        level = (
            "ownership"
            if re.search(r"ownership|owned|independently.*production", q)
            else "production"
            if scope == "production"
            else "familiarity"
            if re.search(r"familiar|knowledge", q)
            else "hands_on"
        )
        values = []
        for topic in topics:
            value = evidence.usage(topic, scope, level)
            if value is None and scope == "professional" and not re.search(r"professional|production", q):
                value = evidence.usage(topic, "general", level)
            if (
                value is None
                and evidence.records("skill." + topic, "general")
                and not re.search(r"professional|production", q)
            ):
                return _missing("Only scoped familiarity is recorded for " + topic)
            values.append(value)
        if any(v is False for v in values):
            return Answer("No", 0.99, "profile", yes_no=False, sources=["candidate_facts"])
        if all(v is True for v in values):
            return Answer("Yes", 0.99, "profile", yes_no=True, sources=["candidate_facts"])
        if re.search(r"professional|production|owned|leadership|administration|administering", q) or any(
            evidence.records("skill." + t) or evidence.records("experience." + t) for t in topics
        ):
            return _missing(
                "Requested professional/production scope or capability is not confirmed: " + ", ".join(topics)
            )
    return None
