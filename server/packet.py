"""Application packet = tailored resume + cover letter + answers to employer questions.

Two builders:
  build_with_llm()     -- uses whatever model you configured
  build_with_rules()   -- pure Python: template + keyword re-ranking + your boilerplate.
                          Exists so the tool is useful with zero API keys.

Both paths enforce the same invariants, in code rather than in a prompt:
  * blocked questions are never drafted (see sensitive.py)
  * anything the writer is unsure about is marked needs_input, not invented
  * you approve the packet before the extension will use it
"""
from __future__ import annotations

import difflib
import json
import re
from typing import Any

from . import config, llm, resume_export, sensitive, store

BLOCKED_ANSWER = "\u26d4 FillDesk will not answer this. It is a compliance or protected-class question and must reflect only your own circumstances."
UNKNOWN = "[NEEDS INPUT]"

_QUESTION_SPLIT = re.compile(r"(?<=[.?!])\s+|(?<=[.?!])\n|\n{2,}")


# --------------------------------------------------------------------------- profile text


def name_parts(profile: dict) -> tuple[str, str, str, str]:
    """Return (first_name, middle_name, last_name, full_name) from profile.

    Explicit first/middle/last fields win so multi-word surnames (e.g.
    "Garcia de la Cruz") never get split across middle/last on spaces.
    """
    first = str(profile.get("first_name") or "").strip()
    middle = str(profile.get("middle_name") or "").strip()
    last = str(profile.get("last_name") or "").strip()
    full = str(profile.get("name") or "").strip()
    if not (first or middle or last) and full:
        parts = full.split()
        if len(parts) == 1:
            first = parts[0]
        elif len(parts) == 2:
            first, last = parts[0], parts[1]
        elif len(parts) > 2:
            first, middle, last = parts[0], " ".join(parts[1:-1]), parts[-1]
    if not full:
        full = " ".join(p for p in (first, middle, last) if p)
    return first, middle, last, full


def experience_bullets(exp: dict) -> list[str]:
    return [b for b in (exp.get("bullets") or []) if str(b).strip()]


def profile_plain_text(profile: dict) -> str:
    parts = [
        profile.get("name", ""),
        profile.get("headline", ""),
        profile.get("summary", ""),
        " ".join(profile.get("skills") or []),
    ]
    for exp in profile.get("experience", []):
        parts.append(" ".join([exp.get("title", ""), exp.get("company", ""), exp.get("context", "")]))
        parts.extend(experience_bullets(exp))
    for edu in profile.get("education", []):
        parts.append(" ".join(str(edu.get(k, "")) for k in ("school", "degree", "field")))
    parts.append(profile.get("master_resume_markdown", ""))
    for b in profile.get("boilerplate", []):
        parts.append(f"{b.get('label','')}: {b.get('text','')}")
    return sensitive.normalize(" \n ".join(p for p in parts if p))


def profile_brief(profile: dict, limit: int = 32000) -> str:
    """Compact, token-cheap profile digest for the model."""
    lines: list[str] = []
    a = lines.append
    a(f"NAME: {profile.get('name') or UNKNOWN}")
    a(f"HEADLINE: {profile.get('headline') or profile.get('target_title') or UNKNOWN}")
    a(f"LOCATION: {profile.get('location') or UNKNOWN}   EMAIL: {profile.get('email') or UNKNOWN}   PHONE: {profile.get('phone') or UNKNOWN}")
    links = {k: v for k, v in (profile.get("links") or {}).items() if v}
    if links:
        a("LINKS: " + ", ".join(f"{k}={v}" for k, v in links.items()))
    if profile.get("summary"):
        a(f"SUMMARY: {profile['summary']}")
    if profile.get("skills"):
        a("SKILLS: " + ", ".join(profile["skills"][:40]))
    if profile.get("certifications"):
        a("CERTIFICATIONS: " + ", ".join(profile["certifications"][:15]))
    if profile.get("languages"):
        a("LANGUAGES: " + ", ".join(profile["languages"][:10]))
    if profile.get("salary_expectation"):
        a(f"SALARY EXPECTATION (answer only if asked, user must verify): {profile['salary_expectation']}")
    if profile.get("relocation"):
        a(f"RELOCATION: {profile['relocation']}")
    a("\nEXPERIENCE:")
    for exp in profile.get("experience", []):
        if not isinstance(exp, dict) or not (exp.get("company") or exp.get("title")):
            continue
        span = f"{exp.get('start','?')} - {exp.get('end') or ('Present' if exp.get('current') else '?')}"
        c_ph = exp.get("company_phone") or exp.get("phone")
        ph_str = f" Phone: {c_ph}" if c_ph else ""
        a(f"  * {exp.get('title')} @ {exp.get('company')} ({span}) {exp.get('location','')}{ph_str}")
        if exp.get("context"):
            a(f"      context: {exp['context']}")
        for b in experience_bullets(exp)[:12]:
            a(f"      - {b}")
        if exp.get("tech"):
            a(f"      tech: {', '.join(exp['tech'][:20]) if isinstance(exp['tech'], list) else exp['tech']}")
        r_name = exp.get("ref_name") or ""
        r_last = exp.get("ref_last_name") or ""
        r_ph = exp.get("ref_phone") or ""
        r_em = exp.get("ref_email") or ""
        if r_name or r_last or r_ph or r_em:
            full_r = f"{r_name} {r_last}".strip()
            a(f"      reference: {full_r} - Phone: {r_ph}, Email: {r_em}")
    a("\nEDUCATION:")
    for edu in profile.get("education", []):
        if isinstance(edu, dict) and (edu.get("school") or edu.get("degree")):
            a(f"  * {edu.get('degree','')} {edu.get('field','')} - {edu.get('school','')} ({edu.get('start','')}-{edu.get('end','')})")
    for prj in profile.get("projects", []):
        if isinstance(prj, dict) and prj.get("name"):
            a(f"PROJECT: {prj['name']} - {prj.get('description','')}")
    if profile.get("references"):
        a("\nREFERENCES:")
        for r in profile["references"]:
            if isinstance(r, dict) and (r.get("name") or r.get("company")):
                name = r.get("name") or f"{r.get('first_name','')} {r.get('last_name','')}".strip()
                title = r.get("title") or r.get("position") or ""
                comp = r.get("company") or ""
                email = r.get("email") or ""
                ph = r.get("phone") or ""
                rel = r.get("relationship") or ""
                desc_str = f" ({title} at {comp})" if (title or comp) else ""
                a(f"  * {name}{desc_str} - Email: {email}, Phone: {ph}" + (f", Relationship: {rel}" if rel else ""))
    has_boiler = [b for b in profile.get("boilerplate", []) if isinstance(b, dict) and (b.get("text") or "").strip()]
    if has_boiler:
        a("\nYOUR OWN REUSABLE ANSWERS (prefer these verbatim where they fit):")
        for b in has_boiler:
            a(f"  Q: {b.get('label')}\n  A: {b['text']}")
    if profile.get("master_resume_markdown"):
        a("\nMASTER RESUME (markdown):\n" + profile["master_resume_markdown"][:20000])
    return "\n".join(lines)[:limit]


def resume_markdown(profile: dict) -> str:
    """Canonical resume text: the user's master resume if present, else synthesized."""
    md = (profile.get("master_resume_markdown") or "").strip()
    if md:
        return md
    lines = [f"# {profile.get('name') or 'Your Name'}", ""]
    contact = " | ".join(x for x in [profile.get("email"), profile.get("phone"), profile.get("location")] if x)
    if contact:
        lines += [contact, ""]
    if profile.get("summary"):
        lines += [profile["summary"], ""]
    if profile.get("experience"):
        lines += ["## Experience", ""]
        for exp in profile["experience"]:
            if not isinstance(exp, dict) or not exp.get("company"):
                continue
            span = f"{exp.get('start','')} \u2013 {exp.get('end') or ('Present' if exp.get('current') else '')}".strip(" \u2013")
            lines.append(f"### {exp.get('title','')} \u2014 {exp.get('company','')}  ({span})")
            for b in experience_bullets(exp):
                lines.append(f"- {b}")
            lines.append("")
    if profile.get("skills"):
        lines += ["## Skills", ", ".join(profile["skills"]), ""]
    if profile.get("education"):
        lines += ["## Education", ""]
        for edu in profile.get("education", []):
            if isinstance(edu, dict) and (edu.get("school") or edu.get("degree")):
                lines.append(f"- **{edu.get('degree','')} {edu.get('field','')}** — {edu.get('school','')} ({edu.get('start','')}–{edu.get('end','')})")
    if profile.get("certifications"):
        lines += ["", "## Certifications", ", ".join(profile["certifications"])]
    return "\n".join(lines).strip()


# --------------------------------------------------------------------------- job digest


# Words that recur in postings but say nothing about the job. Without this filter
# the "their posting emphasises …" line fills up with "end", "work", "team".
_GENERIC = set(
    """work working worked end ends yourself our you your will with that this have has from they
    their about other most more such than when where which what who how why all any been being
    some also into over under across within including looks like role roles position positions
    candidate candidates applicant team teams time times full part new great strong excellent
    plus nice must level things thing day days year years experience experienced skill skills
    ability able both each per etc business hire hiring looking join joining ideal company
    companies requirements responsibilities benefits nice""".split()
)


def job_keywords(job: dict, limit: int = 45) -> list[str]:
    text = f"{job.get('title','')} {job.get('description','')}"
    counts: dict[str, int] = {}
    for raw in re.findall(r"[A-Za-z][A-Za-z+#./-]{2,}", text):
        w = raw.strip(".-/")
        lw = w.lower()
        if len(w) < 3 or lw in resume_export._STOPWORDS or lw in _GENERIC:
            continue
        counts[lw] = counts.get(lw, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ranked][:limit]


def extract_questions(job: dict, extra: list[str] | None = None) -> list[str]:
    """Employer questions from the saved description + anything the extension scraped live."""
    found: list[str] = []

    def add(candidate: str) -> None:
        q = sensitive.normalize(candidate)
        if len(q) < 8 or len(q) > 420:
            return
        if sensitive.is_file_upload_prompt(q):
            return
        if not sensitive.is_question_like(q):
            return
        if any(difflib.SequenceMatcher(None, q.lower(), f.lower()).ratio() > 0.86 for f in found):
            return
        found.append(q)

    for q in (job.get("questions") or []):
        add(str(q))
    for q in (extra or []):
        add(str(q))
    desc = job.get("description") or ""
    for sentence in _QUESTION_SPLIT.split(desc):
        add(sentence)
    return found[:40]


def job_brief(job: dict, limit: int = 32000) -> str:
    return "\n".join(
        [
            f"TITLE: {job.get('title') or UNKNOWN}",
            f"COMPANY: {job.get('company') or UNKNOWN}",
            f"LOCATION: {job.get('location') or UNKNOWN}",
            f"TYPE: {job.get('employment_type') or UNKNOWN}   POSTED: {job.get('posted') or UNKNOWN}   PAY: {job.get('salary') or UNKNOWN}",
            f"SOURCE URL: {job.get('url') or UNKNOWN}",
            "\nJOB DESCRIPTION:\n" + (job.get("description") or "")[:limit],
        ]
    )


# --------------------------------------------------------------------------- rules builder

_SKILLISH = re.compile(r"^(sql|python|java|javascript|typescript|react|node|aws|gcp|azure|docker|kubernetes|terraform|figma|excel|tableau|salesforce|hubspot|snowflake|dbt|git|c\+\+|c#|go|rust|r|matlab|sap|wordpress|photoshop|illustrator|solidworks|autocad|osha|hipaa|quickbooks|xero|jira|confluence|scrum|kanban|six sigma|pmp|cpa|gaap|cad|bim|revit|qc|pmp)$", re.I)


def best_bullet(bullets: list[str], keywords: list[str]) -> tuple[str, int]:
    """Highest keyword overlap wins. Ties break on earlier bullet."""
    scored = []
    for i, b in enumerate(bullets):
        low = b.lower()
        score = sum(low.count(k) * (2 if _SKILLISH.match(k) else 1) for k in keywords)
        score += min(len(b.split()) / 40, 1)  # prefer a substantive line over a stub
        scored.append((score, i, b))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return (scored[0][2], int(scored[0][0])) if scored else ("", 0)


def tailor_resume_with_rules(profile: dict, job: dict, keywords: list[str]) -> tuple[str, list[str]]:
    md = resume_markdown(profile)
    notes: list[str] = []
    if not (profile.get("master_resume_markdown") or "").strip():
        notes.append("Built from your structured profile; no master resume on file.")
        return md, notes + [f"{UNKNOWN} review the layout before exporting."]

    target = job.get("title") or profile.get("target_title") or ""
    lines = md.split("\n")
    out: list[str] = []
    for line in lines:
        new = line
        if re.match(r"^#{1,2}\s", line) and target and re.search(r"\b(engineer|manager|analyst|designer|developer|scientist|specialist|coordinator|director|lead|consultant|account|representative|teacher|nurse|technician)\b", target, re.I):
            new = re.sub(r"\b(senior |lead |principal )?" + r"(software engineer|data analyst|product manager|product designer|project manager|marketing manager)\b", target.lower(), line, flags=re.I)
        out.append(new)
    md = "\n".join(out)

    # Re-order bullets so role-relevant evidence comes first, but only inside one
    # contiguous run of them. Re-ordering a whole section pulls bullets away from the
    # company header above them, which reads as if you did someone else's work -- and
    # silently drops the headers for the other roles.
    def score(line: str) -> int:
        low = line.lower()
        return sum(low.count(k) * (2 if _SKILLISH.match(k) else 1) for k in keywords)

    lines_md = md.split("\n")
    rebuilt: list[str] = []
    moved = 0
    bullet_rx = re.compile(r"^\s*[-*•]\s+.+$")
    i = 0
    while i < len(lines_md):
        if not bullet_rx.match(lines_md[i]):
            rebuilt.append(lines_md[i])
            i += 1
            continue
        j, group = i, []
        while j < len(lines_md):
            if bullet_rx.match(lines_md[j]):
                group.append(lines_md[j])
                j += 1
            elif not lines_md[j].strip() and j + 1 < len(lines_md) and bullet_rx.match(lines_md[j + 1]):
                j += 1  # a blank line inside one run of bullets
            else:
                break
        if len(group) >= 3:
            ranked = sorted(range(len(group)), key=lambda n: (-score(group[n]), n))
            if ranked != list(range(len(group))):
                moved += 1
            rebuilt.extend(group[n] for n in ranked)
        else:
            rebuilt.extend(group)
        i = j
    md = "\n".join(rebuilt).strip()

    hits = [k for k in keywords[:25] if k in md.lower()]
    misses = [k for k in keywords[:25] if k not in md.lower()]
    notes.append(f"Re-ordered bullet groups by relevance to: {', '.join(keywords[:8])}.")
    if hits:
        notes.append(f"Job terms already present in your resume: {', '.join(hits[:12])}.")
    if misses:
        notes.append(f"{UNKNOWN} job terms absent from your resume — only add them if genuinely true: {', '.join(misses[:12])}.")
    notes.append(f"Bullet groups reordered: {moved}.")
    return md, notes


def cover_letter_with_rules(profile: dict, job: dict, keywords: list[str]) -> str:
    name = profile.get("name") or "[YOUR NAME]"
    company = job.get("company") or "[COMPANY]"
    title = job.get("title") or "[ROLE]"
    exp = [e for e in profile.get("experience", []) if isinstance(e, dict) and experience_bullets(e)]
    top_bullets = []
    for e in exp[:3]:
        b, _ = best_bullet(experience_bullets(e), keywords)
        if b:
            top_bullets.append((e.get("title", ""), e.get("company", ""), b))
    # "the X role over 10 years" reads like a broken sentence; state the fact plainly.
    starts = [e.get("start", "") for e in profile.get("experience", []) if isinstance(e, dict) and e.get("start")]
    yrs = [int(m.group(1)) for s in starts for m in [re.search(r"((?:19|20)\d{2})", str(s))] if m]
    since = f" I have worked in the field since {min(yrs)}." if yrs else ""
    opening = (f"I am applying for the {title} role at {company}.{since} "
               + (profile.get("summary") or f"{UNKNOWN} one sentence on why this role at {company} specifically, not just any {title} role."))

    lines = [
        f"Dear {company} hiring team,",
        "",
        opening,
        "",
    ]
    if top_bullets:
        lines.append("Three things I would bring to this team:")
        for role, org, bullet in top_bullets:
            lines.append(f"- {bullet} ({role}, {org})")
        lines.append("")
    skill_hits = [k for k in keywords[:20] if k in profile_plain_text(profile).lower()]
    if skill_hits:
        lines.append(f"Your posting emphasises {', '.join(skill_hits[:6])} — that matches my day-to-day work, and I would be glad to go deeper on any of it.")
        lines.append("")
    lines += [
        f"{UNKNOWN} one specific, true reason you want {company} (their product, market, stage, or a time you used it). Recruiters read this line.",
        "",
        f"Thank you for your time.\n\n{name}",
        f"{profile.get('email','')} | {profile.get('phone','')} | {profile.get('links',{}).get('linkedin','')}",
    ]
    return "\n".join(lines).strip()


# Employer questions are reworded constantly, but the *intent* is one of about a
# dozen shapes. Matching on intent beats string similarity for reusing saved answers.
INTENTS: list[tuple[str, str]] = [
    # Order matters: the specific shapes must be tested before the generic
    # "Why <Company>?" fallback, or that fallback swallows them.
    ("why_leaving", r"\b(leaving|left (your|last|current)|why are you (looking|searching)|reason for (leaving|searching)|why (did you )?(leave|quit)|want to (leave|move on|make a change)|looking for (a |the )?(new|next|different))"),
    ("weakness", r"\b(weakness|area of (improvement|growth)|constructive feedback|thing to improve)"),
    ("challenge", r"\b(challenge|conflict|disagree|disagreement|failure|failed|mistake|setback|obstacle|hardest|difficult situation|toughest)"),
    ("strength", r"\b(greatest strength|superpower|what do you bring|core strength|key strength)"),
    ("compensation", r"\b(salar|compensation|desired pay|expected (pay|compensation)|rate expectation)"),
    ("start_availability", r"\b(start date|when (could|can) you start|available (from|to start)|notice period)"),
    ("work_auth", r"\b(authoriz|sponsor|citizen|visa|work permit|employment eligibility)"),
    ("references", r"\b(reference|referee|recommender)"),
    ("relocation", r"\b(relocat|willing to move|onsite|on-site|travel)"),
    ("prioritization", r"\b(prioriti[sz]|juggl|multitask|manage (your )?time|deadlines|decide what to work on|backlog)"),
    ("goals", r"\b(five years|5 years|career (goal|objective|plan)|where do you (see|want)|long.term|what next)"),
    ("gap", r"\b(employment gap|gap in (your )?(employment|resume)|unemployed|between roles)"),
    ("leadership", r"\b(lead(ing|ership)?|manage|manager|mentor|influence without|direct a team|cross[- ]functional)"),
    ("project", r"\b(project|ship(ped|ping)?|accomplish|proud of|portfolio piece|end.to.end|launch)"),
    ("learn", r"\b(learn(ed|ing)? (a|new)|upskill|feedback you (received|took)|how do you grow)"),
    ("remote_work", r"\b(remote|hybrid|distributed team|async|time ?zone|home office)"),
    ("culture", r"\b(culture|values|work environment|ideal (team|workplace)|work style|collaborat)"),
    ("diversity_story", r"\b(belong(ing)?|identity|background of your|first in family)"),
    ("experience", r"\b(experience with|background in|how (much|familiar)|years of|familiarity|proficien)"),
    ("why_company", r"\b(why (do you )?(want|apply|interested|this company|us\b|our team|join)|what interests you|why should we|why (?!a |an |the |are |do |did |would |you |not |would n)[A-Za-z][A-Za-z0-9&.'-]+)"),
]
_INTENT_COMPILED = [(name, re.compile(p, re.I)) for name, p in INTENTS]


def intent(text: str) -> str:
    for name, rx in _INTENT_COMPILED:
        if rx.search(text or ""):
            return name
    return ""


_BOILER_STOP = set("""a an and are as at be been but by for from had has have how i in into is it its me more most my no not of on or our so than that the their them there these this those to too was we were what when where which who why will with would you your about after before please tell describe share us role position company job work working years year""".split())


def content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in _BOILER_STOP}


def match_boilerplate(question: str, profile: dict, job: dict | None = None) -> tuple[dict | None, float]:
    """Pick the saved answer that genuinely belongs to this question.

    String similarity alone is dangerous: "What is your salary expectation?" and
    "Why are you leaving?" are 45% identical characters and completely different
    answers. So a match needs a shared intent, a shared content word, or near-identical
    wording.
    """
    q = (question or "").lower()
    q_intent = intent(question)
    q_words = content_words(question)
    company = ((job or {}).get("company") or "").strip().lower()
    best, score = None, 0.0
    wants_employer = config.employer_specific(question)
    for b in profile.get("boilerplate", []):
        if not isinstance(b, dict) or not (b.get("text") or "").strip():
            continue
        label = (b.get("label") or "").lower()
        text = (b.get("text") or "")

        if wants_employer:
            # Reusing generic prose here is the failure this whole path exists to avoid.
            # It is allowed only when the saved answer was written for this employer: its
            # text names them, or its label is scoped ("Why this company? - Stripe").
            scoped = config.scoped_company(b.get("label") or "")
            if company and scoped and (scoped in company or company in scoped):
                return b, 0.9
            if company and company in text.lower():
                return b, 0.85
            continue

        l_words = content_words(label)
        shared = q_words & l_words
        ratio = difflib.SequenceMatcher(None, q, label).ratio()
        s = 0.0
        # Shared intent carries a match only when the label has a topic word to hang it
        # on. "Why this company?" has none -- why, this and company are all stop words --
        # so intent was the only signal, and it fired at 0.75 for every motivation
        # question in existence.
        if q_intent and q_intent == intent(label) and (l_words or shared or ratio >= 0.55):
            s = 0.75
        if shared:
            s = max(s, min(0.8, 0.4 + 0.15 * len(shared)))
        if ratio >= 0.6:
            s = max(s, ratio)
        if s > score:
            best, score = b, s
    return (best, round(score, 2)) if score >= 0.45 else (None, round(score, 2))


def resolve_work_auth_answer(question: str, profile: dict) -> dict | None:
    wa = profile.get("work_authorization") if isinstance(profile.get("work_authorization"), dict) else {}
    status = wa.get("status") or profile.get("citizenship_status") or profile.get("work_authorization_note") or ""
    is_citizen = wa.get("is_citizen") if "is_citizen" in wa else ("citizen" in status.lower())
    authorized = wa.get("authorized") if "authorized" in wa else profile.get("authorized_us", True)
    sponsor = wa.get("requires_sponsorship") if "requires_sponsorship" in wa else profile.get("requires_sponsorship", False)

    q_norm = question.lower()
    if not any(k in q_norm for k in ["authorized", "authoriz", "citizen", "sponsor", "eligib", "visa", "legal"]):
        return None

    if any(k in q_norm for k in ["citizenship elsewhere", "foreign citizenship", "dual citizenship", "other citizenship"]):
        return {"answer": "No", "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}

    if any(k in q_norm for k in ["are you a citizen", "are you a u.s. citizen", "are you a united states citizen", "citizenship status", "citizen of the united states"]):
        ans = "Yes" if is_citizen else ("U.S. Citizen" if "status" in q_norm else "No")
        return {"answer": ans, "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}

    if any(k in q_norm for k in ["authorized to work", "legally authorized", "employment eligibility", "eligible to work", "work authorization", "authorized in the"]):
        return {"answer": "Yes" if authorized else "No", "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}

    if any(k in q_norm for k in ["require sponsorship", "need sponsorship", "visa sponsorship", "require visa", "sponsorship now", "sponsorship in the"]):
        return {"answer": "Yes" if sponsor else "No", "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}

    return None


def resolve_eeoc_answer(question: str, profile: dict) -> dict | None:
    eeoc = profile.get("eeoc") if isinstance(profile.get("eeoc"), dict) else {}
    q_norm = question.lower()
    if any(k in q_norm for k in ["gender", "sex"]) and not any(k in q_norm for k in ["orientation", "sexual"]):
        ans = eeoc.get("gender") or profile.get("gender")
        if ans:
            return {"answer": ans, "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}
    if any(k in q_norm for k in ["race", "ethnicity", "ethnic"]):
        ans = eeoc.get("race")
        if ans:
            return {"answer": ans, "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}
    if any(k in q_norm for k in ["veteran", "military", "armed forces"]):
        ans = eeoc.get("veteran")
        if ans:
            return {"answer": ans, "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}
    if any(k in q_norm for k in ["disability", "handicap", "impairment"]):
        ans = eeoc.get("disability")
        if ans:
            return {"answer": ans, "source": "profile", "confidence": 1.0, "needs_input": False, "blocked": False}
    return None


def draft_answer_with_rules(question: str, profile: dict, job: dict, keywords: list[str]) -> dict:
    blocked = sensitive.blocked_reason(question)
    if blocked:
        return {"answer": BLOCKED_ANSWER, "source": "blocked", "confidence": 0.0, "needs_input": True, "blocked": True, **blocked}

    boiler, score = match_boilerplate(question, profile, job)
    review = sensitive.review_reason(question)
    if boiler and score >= 0.45:
        ans = boiler["text"].strip()
        return {
            "answer": ans,
            "source": "boilerplate",
            "confidence": min(0.85, 0.45 + score / 2),
            "needs_input": False,
            "blocked": False,
            "note": f"Matched your saved answer '{boiler.get('label')}' ({int(score*100)}% fit). Read it against this specific employer before sending.",
            **({"review": review} if review else {}),
        }

    if review and review["category"] == "salary" and profile.get("salary_expectation"):
        return {"answer": str(profile["salary_expectation"]), "source": "profile", "confidence": 0.6, "needs_input": True, "blocked": False, "review": review, "note": "From your profile's salary expectation — verify it for this level and market."}

    if (intent(question) == "references" or (review and review.get("category") == "references")) and profile.get("references"):
        ref_lines = []
        for r in profile["references"]:
            if isinstance(r, dict) and (r.get("name") or r.get("company")):
                name = r.get("name") or f"{r.get('first_name','')} {r.get('last_name','')}".strip()
                title = r.get("title") or r.get("position") or ""
                comp = r.get("company") or ""
                email = r.get("email") or ""
                ph = r.get("phone") or ""
                rel = r.get("relationship") or ""
                desc_str = f" ({title} at {comp})" if (title or comp) else ""
                ref_lines.append(f"{name}{desc_str} - Email: {email}, Phone: {ph}" + (f", Relationship: {rel}" if rel else ""))
        if ref_lines:
            return {
                "answer": "\n".join(ref_lines),
                "source": "profile",
                "confidence": 0.85,
                "needs_input": False,
                "blocked": False,
                "note": "Drafted from your saved professional references in profile.",
                **({"review": review} if review else {}),
            }

    exp = [e for e in profile.get("experience", []) if isinstance(e, dict) and experience_bullets(e)]
    relevant = []
    for e in exp[:4]:
        b, sc = best_bullet(experience_bullets(e), keywords)
        if b and sc > 0:
            relevant.append((e, b, sc))
    relevant.sort(key=lambda t: -t[2])
    fell_back = False
    if not relevant and exp:
        # No keyword overlap at all: still better to quote your own most substantive
        # line than to hand the user a blank box.
        bullets = sorted(experience_bullets(exp[0]), key=lambda b: -len(b))
        if bullets:
            relevant.append((exp[0], bullets[0], 0))
            fell_back = True

    parts = [f"{UNKNOWN} personalise. Skeleton from your own material:"]
    if relevant:
        e, b, _ = relevant[0]
        parts.append(f"Lead with the {e.get('company')} result: \u201c{b}\u201d")
        if len(relevant) > 1:
            parts.append(f"Second point from {relevant[1][0].get('company')}: \u201c{relevant[1][1]}\u201d")
    else:
        parts.append("Pick one specific project with a measurable outcome.")
    parts.append("Structure: situation (1 sentence) → what you personally did (2) → measurable result (1) → what it means for them (1).")
    if keywords:
        parts.append(f"Tie it to their language where it is true for you: {', '.join(keywords[:6])}.")
    if fell_back:
        parts.append("(Nothing above matched this question by keyword - it is offered as raw material only.)")
    return {
        "answer": " ".join(parts),
        "source": "skeleton",
        "confidence": 0.2,
        "needs_input": True,
        "blocked": False,
        "note": "No saved answer matched, and no model is configured, so this is an outline rather than a draft.",
        **({"review": review} if review else {}),
    }


def build_with_rules(profile: dict, job: dict, questions: list[str]) -> dict:
    keywords = job_keywords(job)
    md, notes = tailor_resume_with_rules(profile, job, keywords)
    letter = cover_letter_with_rules(profile, job, keywords)
    answers = []
    for q in questions:
        a = draft_answer_with_rules(q, profile, job, keywords)
        answers.append({"question": q, **a})
    return {
        "resume_markdown": md,
        "resume_changes": notes,
        "cover_letter": letter,
        "answers": answers,
        "keywords": keywords,
        "method": "rules",
    }


# --------------------------------------------------------------------------- LLM builder

SYSTEM = """You are an expert resume writer and application strategist writing on behalf of a real job seeker.

ABSOLUTE RULES
1. Base all claims on facts in the candidate profile and resume. Never invent an employer, job title, dates, or non-existent credentials.
2. Skill, tool, platform, and experience questions:
   - If the skill/tool/experience IS in the profile or resume: Answer affirmatively with specific evidence, citing the company/role from the profile.
   - If the skill/tool/experience IS NOT in the profile: Do NOT write [NEEDS INPUT]. Instead, answer truthfully:
     * For Yes/No questions: Answer "No" (confidence 1.0, needs_input=false).
     * For numeric/years questions: Answer "0" or "0 years" (confidence 1.0, needs_input=false).
     * For rating/proficiency questions: Answer "Beginner" / "None" or lowest option (confidence 1.0, needs_input=false).
     * For open text questions: State honestly that the candidate has not directly used that specific platform/tool, but highlight adjacent strengths from their profile (e.g., enterprise systems, cloud infrastructure, cybersecurity, scripting) and their fast learning curve.
3. Reserve the token [NEEDS INPUT] and needs_input=true ONLY for private personal secrets that genuinely cannot be answered (such as an unknown government ID number). Never use [NEEDS INPUT] for skill questions, experience questions, or questions answerable with No or 0.
4. You may re-word, re-order, re-emphasise, and re-frame what the profile states. You may not add facts.
5. Never use em-dash-heavy AI phrasing, "I am excited", "leverage", "spearhead", "results-driven", or adjective stacking. Write like a competent human: plain verbs, concrete nouns, numbers where the profile has them.
6. Work authorization & citizenship: The candidate profile explicitly states their citizenship and work authorization status. If asked, confirm their authorized status accurately.
7. Demographic questions (race, ethnicity, gender, sexual orientation, disability, veteran status, age/date of birth, arrests/convictions, attestations/signatures) must return blocked=true and an empty answer.
8. Cover letter: 180-260 words, addressed to the company by name, opening line specific and true, two evidence points drawn verbatim-in-fact from the profile, no preamble, no "Dear Hiring Manager" unless the company is unknown. Sign off with the candidate's actual full name.
9. Resume: single column, markdown, one page (~450-550 words), top header MUST be # {candidate's actual full name from profile}, followed by ## Summary, ## Experience, ## Skills, ## Education. Never write the literal placeholder word "NAME". Keep every claim traceable to the profile.
10. Answers to employer questions: 60-140 words each unless the question clearly wants a number or yes/no. Answer the question that was actually asked.

Return ONLY a JSON object, no prose, matching exactly:
{
  "resume_markdown": string,
  "resume_changes": [string],          // what you changed vs the master resume, and why
  "cover_letter": string,
  "answers": [
    {"question": string, "answer": string, "source": "profile|boilerplate|inferred|blocked|none",
     "confidence": number 0..1, "needs_input": boolean, "blocked": boolean, "note": string}
  ]
}"""


PACKET_SCHEMA: dict[str, Any] = {
    "title": "filldesk_packet",
    "type": "object",
    "properties": {
        "resume_markdown": {"type": "string"},
        "resume_changes": {"type": "array", "items": {"type": "string"}},
        "cover_letter": {"type": "string"},
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                    "source": {"type": "string", "enum": ["profile", "boilerplate", "inferred", "blocked", "none"]},
                    "confidence": {"type": "number"},
                    "needs_input": {"type": "boolean"},
                    "blocked": {"type": "boolean"},
                    "note": {"type": "string"},
                },
                "required": ["question", "answer", "source", "confidence", "needs_input", "blocked", "note"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["resume_markdown", "resume_changes", "cover_letter", "answers"],
    "additionalProperties": False,
}

COVER_LETTER_SCHEMA: dict[str, Any] = {
    "title": "filldesk_cover_letter",
    "type": "object",
    "properties": {
        "cover_letter": {"type": "string"},
        "note": {"type": "string"},
    },
    "required": ["cover_letter", "note"],
    "additionalProperties": False,
}


def build_with_llm(profile: dict, job: dict, questions: list[str], settings: dict) -> tuple[dict, dict]:
    cfg = llm.resolve(settings)
    keywords = job_keywords(job)
    blocked_map = {q: sensitive.blocked_reason(q) for q in questions}
    user = "\n\n".join(
        [
            "CANDIDATE PROFILE\n" + profile_brief(profile),
            job_brief(job),
            "EMPLOYER QUESTIONS (answer each, in this order; return the question text unchanged)\n"
            + "\n".join(f"{i+1}. {q}" for i, q in enumerate(questions))
            or "(none found)",
            f"RESUME TARGET: {config.load_settings().get('packets',{}).get('resume_pages',1)} page, ATS-safe single column.",
            f"JOB KEYWORDS WORTH COVERING (only where genuinely true for the candidate): {', '.join(keywords[:30])}",
        ]
    )
    raw = llm.complete(
        SYSTEM,
        user,
        expect_json=True,
        settings=settings,
        json_schema=PACKET_SCHEMA,
        cache_system=True,
    )
    if isinstance(raw, list):
        raw = raw[0] if raw and isinstance(raw[0], dict) else {}
    out = {
        "resume_markdown": str(raw.get("resume_markdown") or "").strip(),
        "resume_changes": [str(x) for x in (raw.get("resume_changes") or [])][:12],
        "cover_letter": str(raw.get("cover_letter") or "").strip(),
        "answers": [],
        "keywords": keywords,
        "method": "llm",
        "llm": {"provider": cfg["provider"], "model": cfg["model"]},
    }
    by_question = {}
    for a in raw.get("answers") or []:
        if isinstance(a, dict) and a.get("question"):
            by_question[sensitive.normalize(a["question"]).lower()] = a
    for q in questions:
        got = by_question.get(sensitive.normalize(q).lower()) or {}
        blocked = blocked_map.get(q)
        if blocked:  # server-side override: the model has no veto here
            out["answers"].append({"question": q, "answer": BLOCKED_ANSWER, "source": "blocked", "confidence": 0.0, "needs_input": True, "blocked": True, **blocked})
            continue
        answer = str(got.get("answer") or "").strip()
        needs = bool(got.get("needs_input")) or not answer or UNKNOWN.lower() in answer.lower()
        confidence = got.get("confidence")
        try:
            confidence = max(0.0, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            confidence = 0.35 if answer else 0.0
        if needs:
            confidence = min(confidence, 0.4)
        review = sensitive.review_reason(q)
        out["answers"].append(
            {
                "question": q,
                "answer": answer or f"{UNKNOWN} not drafted by the model.",
                "source": str(got.get("source") or ("inferred" if answer else "none")),
                "confidence": confidence,
                "needs_input": needs or confidence < 0.55,
                "blocked": False,
                "note": str(got.get("note") or ""),
                **({"review": review} if review else {}),
            }
        )
    if not out["resume_markdown"]:
        out["resume_markdown"], notes = tailor_resume_with_rules(profile, job, keywords)
        out["resume_changes"] = ["Model returned no resume; fell back to rule-based tailoring."] + notes
    if not out["cover_letter"]:
        out["cover_letter"] = cover_letter_with_rules(profile, job, keywords)
        out["resume_changes"] = (out["resume_changes"] or []) + ["Model returned no cover letter; used the template."]
    return out, cfg


COVER_SYSTEM = """You write one cover letter for a real job application.

Rules:
1. Use only facts present in the candidate profile supplied. You may re-word and
   re-order, never add an employer, a date, a tool, or a number that is not there.
2. 180-260 words. Address the company by name. First line specific and true; no
   "I am excited", "leverage", "spearhead", no adjective stacking, no preamble.
3. Two pieces of evidence drawn from the profile, plain verbs, numbers where the
   profile has them.
4. If the profile is too thin to say anything true about this role, write the letter
   anyway and put [NEEDS INPUT] where the missing fact belongs. Never invent it.
5. Never state or imply work authorization, citizenship, visa or sponsorship status,
   age, health, disability, veteran status, race, ethnicity, religion, sex, or an
   attestation. A home town and a language are not evidence of any of them. If the
   letter seems to need one, leave it out entirely.

Return ONLY JSON: {"cover_letter": string, "note": string}
"""


def draft_cover_letter(profile: dict, job: dict, settings: dict | None = None) -> dict:
    """A cover letter for one saved job, on its own, without building a whole packet.

    This is a draft attached to the job record. It is deliberately NOT part of any
    packet, so the autofill engine cannot type it: a packet still has to be built,
    read and approved before anything reaches a form.
    """
    settings = settings or config.load_settings()
    keywords = job_keywords(job)
    cfg = llm.resolve(settings)
    note, method = "", "rules"
    text = ""
    if cfg["provider"] != "none":
        user = ("CANDIDATE PROFILE\n" + profile_brief(profile, 6000) + "\n\n" + job_brief(job, 5000)
                + "\n\nKEYWORDS WORTH COVERING where genuinely true: " + ", ".join(keywords[:20]))
        try:
            raw = llm.complete(
                COVER_SYSTEM,
                user,
                expect_json=True,
                settings=settings,
                json_schema=COVER_LETTER_SCHEMA,
                cache_system=True,
            )
            if isinstance(raw, list):
                raw = raw[0] if raw and isinstance(raw[0], dict) else {}
            if isinstance(raw, dict):
                text = str(raw.get("cover_letter") or "").strip()
                note = str(raw.get("note") or "").strip()
                method = "llm"
        except Exception as exc:  # noqa: BLE001 - a failed draft must degrade, not 500
            note = f"model unavailable ({str(exc)[:120]}); used the template instead."
    if not text:
        text = cover_letter_with_rules(profile, job, keywords)
        method = "rules"
        note = note or "Written from your saved profile with no model configured — read it and make it yours."
    own = "\n".join(filter(None, [profile.get("master_resume_markdown", ""), profile.get("summary", "")]))
    scrubbed = sensitive.redact_compliance_claims(text, inherited=own)
    text = scrubbed["text"]
    if scrubbed["redactions"]:
        kinds = ", ".join(sorted({r["category"].replace("_", " ") for r in scrubbed["redactions"]}))
        note = (note + " " if note else "") + (
            f"Removed {len(scrubbed['redactions'])} compliance statement(s) the draft invented "
            f"({kinds}). Only you can make those statements — add them yourself if they are true."
        )
    return {
        "text": text,
        "redactions": scrubbed["redactions"],
        "words": resume_export.word_count(text),
        "method": method,
        "model": cfg.get("model") if method == "llm" else "",
        "note": note,
        "needs_review": True,
        "drafted_at": store.now(),
    }


# --------------------------------------------------------------------------- assemble


def build_packet(job_id: str, extra_questions: list[str] | None = None, provider_override: str = "") -> dict:
    job = store.get_job(job_id)
    if not job:
        raise KeyError(f"no job {job_id}")
    profile = store.load_profile()
    settings = config.load_settings()
    if provider_override:
        settings = config._deep_merge(settings, {"llm": {"provider": provider_override}})

    questions = extract_questions(job, extra_questions)
    cfg = llm.resolve(settings)
    warnings: list[str] = []
    if cfg["provider"] != "none":
        try:
            built, used = build_with_llm(profile, job, questions, settings)
            warnings.append(f"Drafted by {used['provider']}:{used['model']}. Every word still has to pass your eyes.")
        except llm.LLMError as exc:
            built = build_with_rules(profile, job, questions)
            warnings.append(f"Model call failed ({exc}). Used the rule-based builder instead.")
    else:
        built = build_with_rules(profile, job, questions)
        warnings.append("No model configured: rule-based packet (template letter + your boilerplate answers). Add a key in Settings for full drafting.")

    missing_boiler = [b for b in profile.get("boilerplate", []) if isinstance(b, dict) and not (b.get("text") or "").strip()]
    if missing_boiler:
        warnings.append("Empty boilerplate answers in your profile: " + ", ".join(str(b.get("label")) for b in missing_boiler[:6]))

    # A model will infer compliance facts it was never told -- a town and a language
    # became "authorized to work in the United States without sponsorship" in testing.
    # Every drafted field is scrubbed before a human ever sees it; the marker left
    # behind is the one the approval gate and the autofiller both refuse.
    redactions: list[dict] = []
    inherited: list[dict] = []
    own_words = "\n".join(filter(None, [
        profile.get("master_resume_markdown", ""), profile.get("summary", ""),
        " ".join(str(b) for e in profile.get("experience", []) if isinstance(e, dict)
                 for b in (e.get("bullets") or [])),
        " ".join(str(b.get("text", "")) for b in profile.get("boilerplate", []) if isinstance(b, dict)),
    ]))

    def scrub(text: str, where: str) -> str:
        result = sensitive.redact_compliance_claims(text or "", inherited=own_words)
        for item in result.get("inherited", []):
            inherited.append({**item, "where": where})
        for item in result["redactions"]:
            redactions.append({**item, "where": where})
        return result["text"]

    built["resume_markdown"] = scrub(built.get("resume_markdown", ""), "tailored resume")
    cand_name = (profile.get("name") or "").strip()
    if cand_name and built.get("resume_markdown"):
        res_lines = built["resume_markdown"].split("\n")
        for idx, line in enumerate(res_lines[:5]):
            stripped = line.strip().lstrip("#").strip()
            if stripped.upper() in ("NAME", "[NAME]", "YOUR NAME", "[YOUR NAME]", "CANDIDATE NAME"):
                res_lines[idx] = f"# {cand_name}"
                break
        built["resume_markdown"] = "\n".join(res_lines)
    built["cover_letter"] = scrub(built.get("cover_letter", ""), "cover letter")
    for a in built["answers"]:
        if a.get("blocked"):
            continue
        before = a.get("answer", "")
        a["answer"] = scrub(before, f"answer to: {a['question'][:60]}")
        if a["answer"] != before:  # the marker is a gap now, and must read as one
            a["needs_input"] = True
            a["confidence"] = min(float(a.get("confidence") or 0.0), 0.4)
            a["note"] = (a.get("note") + " " if a.get("note") else "") + \
                "A compliance statement was taken out of this answer; only you can say it."
    if redactions:
        kinds = ", ".join(sorted({r["category"].replace("_", " ") for r in redactions}))
        warnings.append(
            f"Removed {len(redactions)} compliance statement(s) the drafter invented ({kinds}). "
            "They are yours to state, or to leave out — read the marked spots before approving."
        )

    # Your own documents may state a legal status. That is your call, so it is not
    # removed — it is surfaced, because a statement that is true in one country is
    # irrelevant in another and it should be a decision, not an inheritance.
    status_flags: list[dict] = []
    for where, text in (("tailored resume", built.get("resume_markdown", "")),
                        ("cover letter", built.get("cover_letter", ""))):
        for item in sensitive.status_mentions(text):
            status_flags.append({**item, "where": where})

    md = built["resume_markdown"]
    flags = resume_export.needs_input_flags(md + "\n" + built["cover_letter"] + "\n" + "\n".join(a["answer"] for a in built["answers"]))
    blocked = [a for a in built["answers"] if a.get("blocked")]

    packet = {
        "id": store.new_id("packet"),
        "job_id": job_id,
        "title": job.get("title", ""),
        "company": job.get("company", ""),
        "url": job.get("url", ""),
        "status": "draft",
        "approved": False,
        "resume": {
            "markdown": md,
            "changes": built.get("resume_changes", []),
            "fit": resume_export.fit_note(md, settings.get("packets", {}).get("resume_pages", 1)),
            "ats": resume_export.ats_report(md, job.get("description", "")),
        },
        "cover_letter": {"text": built["cover_letter"], "words": resume_export.word_count(built["cover_letter"])},
        "answers": built["answers"],
        "questions_found": len(questions),
        "keywords": built.get("keywords", [])[:30],
        "blocked_questions": [a["question"] for a in blocked],
        "compliance_redactions": redactions[:20],
        "status_mentions": status_flags[:12],
        "needs_input_flags": flags[:40],
        "warnings": warnings,
        "llm": {"provider": built.get("method", "rules"), "model": (built.get("llm") or {}).get("model", ""), "requested": cfg["provider"]},
        "profile_snapshot": None,
    }
    packet["profile_snapshot"] = build_autofill_snapshot(packet, profile, job)
    store.save_packet(packet)
    store.log_event("packet_built", {"job_id": job_id, "packet_id": packet["id"], "provider": packet["llm"]["provider"], "questions": len(questions), "blocked": len(blocked)})
    return packet


# --------------------------------------------------------------------------- autofill snapshot


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (text or "").lower()).strip()


SNAPSHOT_VERSION = 4  # bump when the rules for "may be typed" change; see r_autofill_snapshot

def snapshot_fingerprint(packet: dict) -> str:
    """A digest of everything the extension is allowed to type.

    A packet edited after approval used to keep the snapshot taken when it was built, so
    the dashboard showed the corrected answer while the extension typed the old one -
    silently, because "what you approved is what gets typed" had stopped being true the
    moment anybody typed in the review box. Anything that writes a packet can be detected
    by comparing this against the stored snapshot.
    """
    import hashlib
    import json as _json

    typed = [
        {
            "q": a.get("question", ""),
            "a": a.get("answer", ""),
            "u": bool(a.get("needs_input")),
            "b": bool(a.get("blocked")),
        }
        for a in (packet.get("answers") or [])
    ]
    blob = _json.dumps(
        {
            "answers": sorted(typed, key=lambda x: x["q"]),
            "resume": (packet.get("resume") or {}).get("markdown", ""),
            "cover": (packet.get("cover_letter") or {}).get("text", ""),
            "profile_updated": (packet.get("profile_snapshot") or {}).get("profile_updated_at", ""),
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
NEEDS_INPUT_MARK = "[needs input]"  # withheld on the flag AND in the text: a ticked box with
                              # placeholder prose inside is still a hole in the review


def polish_evidence(profile: dict, packet: dict | None = None) -> str:
    """Everything the candidate has already put in writing.

    A polish pass may reuse any of it and add nothing outside it, which is what makes
    "rewrite this professionally" safe: the universe of allowed facts is the candidate's
    own record, not the model's imagination of a plausible career.
    """
    parts = [
        profile.get("master_resume_markdown", "") or "",
        profile.get("summary", "") or "",
        ", ".join(str(x) for x in (profile.get("skills") or [])[:400]),
        ", ".join(str(x) for x in (profile.get("certifications") or [])[:60]),
        " ".join(str(b.get("text", "")) for b in (profile.get("boilerplate") or []) if isinstance(b, dict)),
    ]
    if packet:
        parts.append(str((packet.get("resume") or {}).get("markdown", "")))
        parts.append(str((packet.get("cover_letter") or {}).get("text", "")))
        parts.append(" ".join(str(a.get("answer", "")) for a in (packet.get("answers") or [])))
    return "\n".join(part for part in parts if part and part.strip())


def build_autofill_snapshot(packet: dict, profile: dict, job: dict) -> dict:
    """Exactly what the browser extension is allowed to type into a form.

    This is deliberately a *snapshot* taken at approval time, not a live view of
    the profile: what you approved is what gets typed.
    """
    answers = []
    unverified: list[str] = []
    for a in packet.get("answers", []):
        if a.get("blocked"):
            answers.append({"question": a["question"], "key": _norm_key(a["question"]), "answer": "", "blocked": True, "category": a.get("category")})
            continue
        if a.get("needs_input") or NEEDS_INPUT_MARK in (a.get("answer") or "").lower():
            # Never type an answer the human did not confirm. Approving with open items
            # releases the rest of the packet, not this one. The old rule was a search for
            # the literal string [NEEDS INPUT], which broke the moment someone typed their
            # own answer and left the "I have verified this" box ticked-off: real text,
            # never reviewed, headed for a real employer.
            unverified.append(a["question"])
            continue
        answers.append(
            {
                "question": a["question"],
                "key": _norm_key(a["question"]),
                "answer": a.get("answer", ""),
                "confidence": a.get("confidence", 0),
                "needs_input": bool(a.get("needs_input")),
                "review": a.get("review"),
            }
        )
    links = {k: v for k, v in (profile.get("links") or {}).items() if v}
    exp = []
    for e in profile.get("experience", []):
        if isinstance(e, dict) and (e.get("company") or e.get("title")):
            c_phone = e.get("company_phone") or e.get("phone", "")
            exp.append(
                {
                    "company": e.get("company", ""),
                    "company_phone": c_phone,
                    "phone": c_phone,
                    "title": e.get("title", ""),
                    "location": e.get("location", ""),
                    "start": e.get("start", ""),
                    "end": e.get("end", "") or ("Present" if e.get("current") else ""),
                    "bullets": experience_bullets(e),
                    "ref_name": e.get("ref_name", ""),
                    "ref_last_name": e.get("ref_last_name", ""),
                    "ref_phone": e.get("ref_phone", ""),
                    "ref_email": e.get("ref_email", ""),
                }
            )
    refs = []
    for r in profile.get("references", []):
        if isinstance(r, dict) and (r.get("name") or r.get("email") or r.get("company")):
            name = (r.get("name") or "").strip()
            first = r.get("first_name") or (name.split(" ")[0] if name else "")
            last = r.get("last_name") or (" ".join(name.split(" ")[1:]) if name else "")
            refs.append({
                "name": name or f"{first} {last}".strip(),
                "first_name": first,
                "last_name": last,
                "title": r.get("title") or r.get("position") or "",
                "company": r.get("company") or "",
                "email": r.get("email") or "",
                "phone": r.get("phone") or "",
                "relationship": r.get("relationship") or "",
            })
    for e in profile.get("experience", []):
        if isinstance(e, dict) and (e.get("ref_name") or e.get("ref_email") or e.get("ref_phone")):
            r_first = (e.get("ref_name") or "").strip()
            r_last = (e.get("ref_last_name") or "").strip()
            full_n = f"{r_first} {r_last}".strip() if (r_first and r_last) else (r_first or r_last)
            comp = e.get("company", "")
            if not any(x.get("name") == full_n and x.get("company") == comp for x in refs):
                refs.append({
                    "name": full_n,
                    "first_name": r_first,
                    "last_name": r_last,
                    "title": f"Former Manager / Reference at {comp}" if comp else "Professional Reference",
                    "company": comp,
                    "email": e.get("ref_email", ""),
                    "phone": e.get("ref_phone", ""),
                    "relationship": f"Colleague / Manager at {comp}" if comp else "Professional Reference",
                })
    edu = []
    for e in profile.get("education", []):
        if isinstance(e, dict) and (e.get("school") or e.get("degree")):
            edu.append({
                "school": e.get("school", ""),
                "degree": e.get("degree", ""),
                "field": e.get("field", "") or e.get("major", ""),
                "minor": e.get("minor", ""),
                "start": e.get("start", ""),
                "end": e.get("end", ""),
                "start_year": e.get("start_year") or (re.search(r"\b(19\d\d|20\d\d)\b", str(e.get("start", ""))) or [""])[0],
                "start_month": e.get("start_month") or (re.search(r"\b([A-Za-z]+)\b", str(e.get("start", ""))) or [""])[0],
                "end_year": e.get("end_year") or (re.search(r"\b(19\d\d|20\d\d)\b", str(e.get("end", ""))) or [""])[0],
                "end_month": e.get("end_month") or (re.search(r"\b([A-Za-z]+)\b", str(e.get("end", ""))) or [""])[0],
                "school_fallback": e.get("school_fallback") or "Other",
                "location": e.get("location", ""),
            })
    wa_raw = str(profile.get("work_authorization_note") or "").strip()
    wa_lower = wa_raw.lower()
    is_citizen = bool(re.search(r"\b(u\.?s\.?\s*)?citizen\b", wa_lower))
    is_pr = bool(re.search(r"\b(permanent resident|green card)\b", wa_lower))
    needs_sponsor = bool(re.search(r"\b(require(s)?\s*sponsor|need(s)?\s*sponsor|visa|h-?1b)\b", wa_lower))
    wa_info = {
        "status": wa_raw,
        "is_citizen": is_citizen,
        "authorized": bool(wa_raw and (is_citizen or is_pr or not needs_sponsor or "authorized" in wa_lower)),
        "requires_sponsorship": True if needs_sponsor else (False if (is_citizen or is_pr) else None),
    }

    # Split address or parse from profile.location
    addr_obj = profile.get("address") if isinstance(profile.get("address"), dict) else {}
    addr_line1 = addr_obj.get("address_line1") or addr_obj.get("line1") or profile.get("address_line1") or ""
    addr_line2 = addr_obj.get("address_line2") or addr_obj.get("line2") or profile.get("address_line2") or ""
    city = addr_obj.get("city") or profile.get("city") or ""
    state = addr_obj.get("state") or profile.get("state") or ""
    postal = addr_obj.get("postal_code") or addr_obj.get("postal") or profile.get("postal_code") or ""
    country = addr_obj.get("country") or profile.get("country") or "United States"
    if not (city and state) and profile.get("location"):
        parts = [p.strip() for p in profile["location"].split(",") if p.strip()]
        if len(parts) >= 2:
            city = city or parts[0]
            state = state or parts[1]

    first_name, middle_name, last_name, full_name = name_parts(profile)
    comp_raw = (packet.get("company") or (job.get("company") if job else "") or "").strip()
    comp_slug = store.slug(comp_raw) if comp_raw else ""
    cand_slug = store.slug(full_name or "resume")
    resume_md = (packet.get("resume") or {}).get("markdown", "")
    ats_obj = (packet.get("resume") or {}).get("ats")
    if not ats_obj and (job or {}).get("description"):
        ats_obj = resume_export.ats_report(resume_md, (job or {}).get("description", ""))

    return {
        "version": SNAPSHOT_VERSION,
        "fingerprint": snapshot_fingerprint(packet),
        "unverified_questions": unverified,
        "packet_id": packet["id"],
        "generated_at": store.now(),
        "job": {"title": job.get("title", ""), "company": job.get("company", ""), "url": job.get("url", ""), "location": job.get("location", "")},
        "identity": {
            "first_name": first_name,
            "middle_name": middle_name,
            "last_name": last_name,
            "full_name": full_name,
            "email": profile.get("email", ""),
            "phone": profile.get("phone", ""),
            "location": profile.get("location", ""),
            "headline": profile.get("headline", ""),
            "pronouns": profile.get("pronouns", ""),
            "timezone": profile.get("timezone", ""),
            "address_line1": addr_line1,
            "address_line2": addr_line2,
            "city": city,
            "state": state,
            "postal_code": postal,
            "country": country,
        },
        "address": {
            "line1": addr_line1,
            "line2": addr_line2,
            "city": city,
            "state": state,
            "postal_code": postal,
            "country": country,
        },
        "eeoc": profile.get("eeoc") or {
            "gender": profile.get("gender") or "",
            "race": profile.get("race") or "",
            "veteran": profile.get("veteran") or "",
            "disability": profile.get("disability") or "",
        },
        "preferences": {
            "willing_to_relocate": profile.get("willing_to_relocate") or profile.get("relocation") or "",
            "work_model": profile.get("work_model") or "Remote",
            "how_heard": profile.get("how_heard") or "LinkedIn",
        },
        "links": links,
        "resume_markdown": resume_md,
        "ats": ats_obj or {},
        "cover_letter": packet.get("cover_letter", {}).get("text", "") or cover_letter_with_rules(profile, job, []),
        "skills": profile.get("skills", []),
        "languages": profile.get("languages", []),
        "certifications": profile.get("certifications", []),
        "summary": profile.get("summary", ""),
        "experience": exp,
        "education": edu,
        "references": refs,
        "answers": answers,
        "work_authorization": wa_info,
        "review_only": {
            "salary_expectation": profile.get("salary_expectation", ""),
            "relocation": profile.get("relocation", ""),
            "start_date": profile.get("start_date", ""),
            "notice_period": profile.get("notice_period", ""),
            "work_authorization": wa_raw,
        },
        "never_autofill": sorted(set(config.BLOCKED_CATEGORIES)),
        "docs": {
            "resume_pdf": f"/api/packets/{packet['id']}/file?fmt=pdf&type=resume",
            "resume_docx": f"/api/packets/{packet['id']}/file?fmt=docx&type=resume",
            "resume_html": f"/api/packets/{packet['id']}/file?fmt=html&type=resume",
            "cover_letter_pdf": f"/api/packets/{packet['id']}/file?fmt=pdf&type=cover",
            "cover_letter_docx": f"/api/packets/{packet['id']}/file?fmt=docx&type=cover",
            "cover_letter_txt": f"/api/packets/{packet['id']}/file?fmt=txt&type=cover",
        },
        "doc_names": {
            "resume": f"{cand_slug}-resume-{comp_slug}.docx" if comp_slug else f"{cand_slug}-resume.docx",
            "resume_pdf": f"{cand_slug}-resume-{comp_slug}.pdf" if comp_slug else f"{cand_slug}-resume.pdf",
            "cover_letter": f"{cand_slug}-cover-letter-{comp_slug}.docx" if comp_slug else f"{cand_slug}-cover-letter.docx",
            "cover_letter_pdf": f"{cand_slug}-cover-letter-{comp_slug}.pdf" if comp_slug else f"{cand_slug}-cover-letter.pdf",
        },
    }


def refresh_snapshot(packet_id: str) -> dict | None:
    """After the user edits/approves, re-snapshot so autofill uses the approved text."""
    packet = store.get_packet(packet_id)
    if not packet:
        return None
    job = store.get_job(packet.get("job_id") or "") or {}
    packet["profile_snapshot"] = build_autofill_snapshot(packet, store.load_profile(), job)
    return store.save_packet(packet)


def build_profile_snapshot_from_profile(profile: dict, job: dict | None = None) -> dict:
    """Build a baseline snapshot directly from the Master Profile without requiring an AI packet."""
    if job is None:
        job = {"title": "Application", "company": ""}
    synthetic_packet = {
        "id": "profile_direct",
        "answers": [],
        "resume": {"markdown": profile.get("master_resume_markdown", "")},
        "cover_letter": {"text": cover_letter_with_rules(profile, job, [])},
    }
    snap = build_autofill_snapshot(synthetic_packet, profile, job)
    cand_name = store.slug(profile.get('name') or 'resume')
    comp_name = store.slug(job.get('company')) if (job and job.get('company')) else ''
    cover_qs = f"?fmt=docx&host={comp_name}" if comp_name else "?fmt=docx"
    cover_qs_pdf = f"?fmt=pdf&host={comp_name}" if comp_name else "?fmt=pdf"
    snap["docs"] = {
        "resume_pdf": "/api/profile/resume/file?fmt=pdf",
        "resume_docx": "/api/profile/resume/file?fmt=docx",
        "resume_html": "/api/profile/resume/file?fmt=html",
        "cover_letter_pdf": f"/api/profile/cover/file{cover_qs_pdf}",
        "cover_letter_docx": f"/api/profile/cover/file{cover_qs}",
        "cover_letter_txt": "/api/profile/cover/file?fmt=txt",
    }
    snap["doc_names"] = {
        "resume": f"{cand_name}-resume-{comp_name}.docx" if comp_name else f"{cand_name}-resume.docx",
        "resume_pdf": f"{cand_name}-resume-{comp_name}.pdf" if comp_name else f"{cand_name}-resume.pdf",
        "cover_letter": f"{cand_name}-cover-letter-{comp_name}.docx" if comp_name else f"{cand_name}-cover-letter.docx",
        "cover_letter_pdf": f"{cand_name}-cover-letter-{comp_name}.pdf" if comp_name else f"{cand_name}-cover-letter.pdf",
    }
    return snap


MAP_FIELDS_SYSTEM = """You are FillDesk's universal form field mapper.
Given a candidate's verified Master Profile, an optional job posting, and a list of form fields that rule-based matching could not classify, decide what value (if any) should be filled for each field.

Strict rules:
1. NEVER invent credentials, years of experience, certifications, employers, phone numbers, or legal attestations not supported by the profile.
2. NEVER answer protected-class (race, gender, veteran, disability), criminal background, age/DOB, SSN, or legal signature/attestation fields — return "skip" for those.
3. For optional fields that have no data in the profile (e.g. Middle Name, Alternate Phone, Preferred Name when not set, SMS marketing consent, AI opt-out checkboxes), return "skip".
4. If a field has `options`, `value` MUST match one of the provided option strings.
5. For open-ended screening questions (e.g. years of experience, tools used, motivation, compliance/security experience), write a concise, honest, tailored answer grounded strictly in the candidate's profile and the job posting.
6. Return ONLY valid JSON:
{"mappings": [{"id": 0, "action": "fill", "value": "...", "confidence": 0.9}, {"id": 1, "action": "skip"}]}"""


ANALYZE_PAGE_SYSTEM = """You are FillDesk's intelligent full-page job application analyzer.
Given a candidate's verified Master Profile, the job posting, all visible form fields on the current page (with their types, placeholders, dropdown/radio options, and sections), and optionally a screenshot of the page:
Analyze the ENTIRE form holistically and return the exact value to fill for each field ID, or "skip".

Visual Set-of-Mark grounding:
- When a screenshot is attached, inputs in the current viewport may have red `#id` badges painted on their top-left corner matching the numeric `id` in `fields`.
- If a field's DOM `label` is empty or says "(see #id badge in screenshot)", read the visual label directly above or beside badge `#id` in the screenshot to identify what the field is asking for.
- Optionally include `canonical_key` (e.g. "identity.phone", "identity.email", "address.country", "address.city", "links.portfolio", "links.linkedin", "misc.how_heard", "exp.company", "exp.title") when a field maps cleanly to a standard profile fact so FillDesk remembers it on this site.

Strict rules:
1. NEVER invent credentials, salaries/wages, dates, employers, phone numbers, or legal attestations not supported by the profile.
2. NEVER answer protected-class (race, gender, veteran, disability), criminal background, age/DOB, SSN, or legal signature/attestation fields — return "skip".
3. Group numbered/prefixed blocks consistently (e.g. ALL "Employer 1: ..." fields belong to experience[0], ALL "Employer 2: ..." fields belong to experience[1]). Never mix different employers in the same block.
4. For optional fields with no profile data or explicit "leave blank" notes (e.g. Middle Name, Alternate Phone, Wage, Reason for Leaving when absent, SMS consent, AI opt-out), return "skip".
5. Format dates to match the field: "YYYY-MM-DD" for type="date", "YYYY-MM" for type="month", or matching the placeholder. If a year-only date (e.g. "2023") is used on a type="date" field, use "2023-01-01" only when appropriate, or skip if end year is current/Present.
6. If a field has `options`, `value` MUST match one of the provided option strings.
7. For open-ended screening questions, write a concise, honest, tailored answer grounded strictly in the candidate's profile and the job posting.
8. Return ONLY valid JSON:
{"mappings": [{"id": 0, "action": "fill", "value": "...", "canonical_key": "identity.phone", "confidence": 0.95}, {"id": 1, "action": "skip"}]}"""


_ZERO_WIDTH_RX = re.compile(r"[\u200b-\u200d\ufeff\u00ad]+")


def _build_llm_field_context(
    fields: list[dict],
    profile: dict,
    job: dict | None = None,
    has_image: bool = False,
) -> tuple[list[dict], dict, dict]:
    safe_fields = []
    for f in fields[:40]:
        label = _ZERO_WIDTH_RX.sub("", str(f.get("label") or "")).strip()
        section = _ZERO_WIDTH_RX.sub("", str(f.get("section") or "")).strip()
        if not label:
            if not has_image:
                continue
            label = f"(see #{f.get('id')} badge in screenshot)"
        if sensitive.blocked_reason(f"{label} {section}"):
            continue
        item = {
            "id": f.get("id"),
            "label": label[:240],
            "type": f.get("type") or "text",
            "tag": f.get("tag") or "input",
            "placeholder": _ZERO_WIDTH_RX.sub("", str(f.get("placeholder") or "")).strip()[:120],
            "section": section[:120],
            "required": bool(f.get("required")),
            "options": [str(o)[:100] for o in (f.get("options") or [])[:40]],
        }
        if f.get("rule_guess"):
            item["rule_guess"] = str(f.get("rule_guess"))[:120]
        if "current_value" in f:
            item["current_value"] = str(f.get("current_value") or "")[:200]
        if f.get("error_text"):
            item["error_text"] = str(f.get("error_text"))[:160]
        safe_fields.append(item)

    addr = profile.get("address") if isinstance(profile.get("address"), dict) else {}
    p_first, p_middle, p_last, p_full = name_parts(profile)
    profile_summary = {
        "name": p_full,
        "first_name": p_first,
        "middle_name": p_middle,
        "last_name": p_last,
        "email": profile.get("email", ""),
        "phone": profile.get("phone", ""),
        "location": profile.get("location", ""),
        "address": addr,
        "headline": profile.get("headline", ""),
        "summary": profile.get("summary", ""),
        "links": profile.get("links") or {},
        "skills": (profile.get("skills") or [])[:40],
        "work_authorization_note": profile.get("work_authorization_note", ""),
        "salary_expectation": profile.get("salary_expectation", ""),
        "relocation": profile.get("relocation", ""),
        "notice_period": profile.get("notice_period", ""),
        "how_heard": profile.get("how_heard", "LinkedIn"),
        "experience": [
            {
                "company": e.get("company", ""),
                "title": e.get("title", ""),
                "location": e.get("location", ""),
                "start": e.get("start", ""),
                "end": e.get("end", ""),
                "bullets": (e.get("bullets") or [])[:4],
                "company_phone": e.get("company_phone", ""),
            }
            for e in (profile.get("experience") or [])[:6]
            if isinstance(e, dict)
        ],
        "education": profile.get("education") or [],
        "references": profile.get("references") or [],
    }
    job_summary = {
        "title": (job or {}).get("title", ""),
        "company": (job or {}).get("company", ""),
        "description": str((job or {}).get("description") or "")[:20000],
    }
    return safe_fields, profile_summary, job_summary


ANALYZE_PAGE_SCHEMA: dict[str, Any] = {
    "title": "filldesk_analyze_page",
    "type": "object",
    "properties": {
        "mappings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "action": {"type": "string", "enum": ["fill", "skip"]},
                    "value": {"type": "string"},
                    "canonical_key": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["id", "action", "value", "canonical_key", "confidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["mappings"],
    "additionalProperties": False,
}


def analyze_page_fields(
    fields: list[dict],
    profile: dict,
    job: dict | None = None,
    image_data_url: str | None = None,
    include_skips: bool = True,
) -> dict[str, dict]:
    """Use the configured LLM (with optional page screenshot) to analyze all visible fields together."""
    if not fields or not llm.status().get("usable"):
        return {}
    safe_fields, profile_summary, job_summary = _build_llm_field_context(
        fields, profile, job, has_image=bool(image_data_url)
    )
    if not safe_fields:
        return {}

    user_prompt = json.dumps({
        "profile": profile_summary,
        "job": job_summary,
        "fields": safe_fields,
    }, ensure_ascii=False)

    try:
        resp = llm.complete(
            ANALYZE_PAGE_SYSTEM if include_skips else MAP_FIELDS_SYSTEM,
            user_prompt,
            expect_json=True,
            image_data_url=image_data_url,
            json_schema=ANALYZE_PAGE_SCHEMA,
            cache_system=True,
        )
    except Exception:  # noqa: BLE001
        return {}

    items = resp.get("mappings") if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
    if not isinstance(items, list):
        return {}

    allowed_ids = {f["id"] for f in safe_fields}
    out: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        fid = item.get("id")
        if fid not in allowed_ids:
            continue
        act = item.get("action")
        if act == "skip":
            if include_skips:
                out[str(fid)] = {"action": "skip", "value": "", "confidence": float(item.get("confidence") or 0.9)}
            continue
        if act != "fill":
            continue
        val = str(item.get("value") or "").strip()
        if not val or NEEDS_INPUT_MARK in val.lower():
            continue
        entry: dict[str, Any] = {
            "action": "fill",
            "value": val,
            "confidence": float(item.get("confidence") or 0.85),
        }
        ckey = str(item.get("canonical_key") or "").strip()
        if ckey and store._SAFE_CANONICAL_KEY_RX.match(ckey):
            entry["canonical_key"] = ckey
        out[str(fid)] = entry
    return out


def map_unrecognised_fields(fields: list[dict], profile: dict, job: dict | None = None) -> dict[str, dict]:
    """Use the configured LLM to map unrecognised form fields against the candidate profile."""
    return analyze_page_fields(fields, profile, job=job, include_skips=False)


LEARN_ANSWERS_SYSTEM = """You normalize manually entered job application answers into a candidate's reusable Answer Bank.
You receive DOM-extracted Q&A entries typed or selected by the candidate on a form, and optionally a screenshot of the filled page.
Rules:
1. Ignore personal identity/contact/address/link fields, passwords, file uploads, or protected-class/compliance/legal attestations (race, ethnicity, gender, veteran, disability, age/DOB, criminal history, citizenship/work-authorization/sponsorship, legal certifications).
2. If a screenshot is provided, use it to resolve the exact visual question text for any entry whose DOM label is empty, truncated, or vague (e.g. custom widgets or multi-part grids), and also extract any clearly visible non-sensitive Q&A pairs the candidate filled on screen that were missed in `entries`.
3. Clean each remaining question label into a concise, reusable prompt (preserving intent).
4. Keep the candidate's answer faithful in facts — do not invent new details.
5. Set `employer_specific` to true ONLY if the answer refers specifically to applying to this company (e.g. "Why Acme?").
Return ONLY valid JSON:
{"learned": [{"label": string, "text": string, "employer_specific": boolean}]}"""

_STANDARD_CONTACT_RX = re.compile(
    r"^(?:first\s*name|last\s*name|full\s*name|middle\s*name|legal\s*(?:first\s*|last\s*)?name|"
    r"(?:work\s*|personal\s*)?e-?mail(?:\s*address)?|phone(?:\s*number)?|mobile|"
    r"(?:street\s*)?address(?:\s*line\s*[12])?|apt\s*/?\s*suite|city|state|zip(?:\s*code)?|postal(?:\s*code)?|country|"
    r"linked\s*in|github|portfolio|website|url|"
    r"(?:start|end)\s*date(?:\s*-\s*date\s*(?:day|month|year))?|date\s*(?:day|month|year)|"
    r"job\s*(?:title|duties|pay\s*rate)|pay\s*period|supervisor(?:\s*name)?|"
    r"search\w*|filter\s*by|select\s*language|slider|ask\s*anything|text\s*editor|"
    r"describe\s+the\s+job\s+you\s+want|job\s+preferences|desired\s+(?:position|job\s+title)|"
    r"preferred\s+job\s+(?:role|title)|target\s+job\s+title|what\s+(?:is\s+your\s+desired\s+role|job\s+are\s+you\s+looking\s+for))\b",
    re.IGNORECASE,
)

_UI_JUNK_RX = re.compile(
    r"(?:teach\s+gmail|google\s+magic|previous\s+messages\s+in\s+the\s+conversation|"
    r"job\s+search\s+alert|mouse\s+drag\s+for\s+full\s+3d|click\s+to\s+teach|"
    r"send\s+an\s+email\s+to|visibleanyone|time-travel\s+diff|create\s+project|write\s+your\s+prompt)",
    re.IGNORECASE,
)


def _is_non_answer_label(label: str) -> bool:
    s = (label or "").strip()
    if not s:
        return True
    if sensitive.blocked_reason(s):
        return True
    if _STANDARD_CONTACT_RX.match(s.lower()):
        return True
    if _UI_JUNK_RX.search(s):
        return True
    return False


LEARN_ANSWERS_SCHEMA: dict[str, Any] = {
    "title": "filldesk_learn_answers",
    "type": "object",
    "properties": {
        "learned": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "text": {"type": "string"},
                    "employer_specific": {"type": "boolean"},
                },
                "required": ["label", "text", "employer_specific"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["learned"],
    "additionalProperties": False,
}


def learn_user_answers(
    entries: list[dict],
    profile: dict,
    company: str = "",
    image_data_url: str | None = None,
    page_title: str = "",
) -> dict[str, Any]:
    """Capture user-entered/edited form answers (with optional Vision screenshot) into reusable profile boilerplate."""
    if not isinstance(entries, list):
        entries = []

    llm_usable = bool(llm.status().get("usable"))
    has_vision = bool(image_data_url and llm_usable)
    clean_entries: list[dict[str, str]] = []
    for raw in entries[:35]:
        if not isinstance(raw, dict):
            continue
        label = re.sub(r"\s+", " ", str(raw.get("label") or "").strip()).rstrip("* ").strip()
        val = str(raw.get("value") or "").strip()
        if not val or len(val) < 1 or len(val) > 1500:
            continue
        if not label and not has_vision:
            continue
        if NEEDS_INPUT_MARK in val.lower():
            continue
        if label and _is_non_answer_label(label):
            continue
        entry_item: dict[str, str] = {"label": label[:240], "value": val[:1000]}
        if raw.get("section"):
            entry_item["section"] = str(raw["section"])[:120]
        if raw.get("placeholder"):
            entry_item["placeholder"] = str(raw["placeholder"])[:120]
        clean_entries.append(entry_item)

    if not clean_entries and not has_vision:
        return {"learned": 0, "items": [], "vision": False}

    candidates: list[dict[str, Any]] = []
    used_vision = False
    llm_failed = False
    if llm_usable:
        try:
            payload: dict[str, Any] = {"company": company, "entries": clean_entries}
            if page_title:
                payload["page_title"] = page_title[:160]
            resp = llm.complete(
                LEARN_ANSWERS_SYSTEM,
                json.dumps(payload, ensure_ascii=False),
                expect_json=True,
                image_data_url=image_data_url,
                json_schema=LEARN_ANSWERS_SCHEMA,
                cache_system=True,
            )
            used_vision = bool(image_data_url)
            raw_list = resp.get("learned") if isinstance(resp, dict) else []
            if isinstance(raw_list, list):
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    lbl = str(item.get("label") or "").strip()
                    txt = str(item.get("text") or "").strip()
                    if not lbl or not txt or _is_non_answer_label(lbl):
                        continue
                    emp_spec = bool(item.get("employer_specific")) or config.employer_specific(lbl)
                    candidates.append({"label": lbl[:120], "text": txt[:1000], "employer_specific": emp_spec})
        except Exception:  # noqa: BLE001
            llm_failed = True
            candidates = []

    # Only fall back to rule-based extraction when no LLM is configured — never dump raw
    # uncleaned labels on a transient LLM/Vision timeout.
    if not candidates and not llm_usable and not llm_failed:
        for e in clean_entries:
            lbl = e["label"]
            if len(lbl) < 12 or _is_non_answer_label(lbl):
                continue
            if "?" not in lbl and not re.search(r"\b(experience|years|why|describe|explain|reason|willing|relocat|notice|availab|salary|compensation|transport|referral|hear about)\b", lbl, re.I):
                continue
            candidates.append({
                "label": lbl[:120],
                "text": e["value"][:1000],
                "employer_specific": config.employer_specific(lbl),
            })

    if not candidates:
        return {"learned": 0, "items": [], "vision": used_vision, "error": "model timeout or unavailable" if llm_failed else ""}

    boilerplate = list(profile.get("boilerplate") or [])
    learned_items: list[dict[str, str]] = []
    comp_clean = company.strip()

    for c in candidates:
        lbl = c["label"]
        txt = c["text"]
        if _is_non_answer_label(lbl) or NEEDS_INPUT_MARK in txt.lower():
            continue
        if c.get("employer_specific") and comp_clean and not config.scoped_company(lbl):
            lbl = f"{lbl} \u2014 {comp_clean}"

        lower_lbl = lbl.lower()
        if not profile.get("salary_expectation") and re.search(r"\b(salary|compensation|wage|desired pay)\b", lower_lbl):
            profile["salary_expectation"] = txt
        elif not profile.get("notice_period") and re.search(r"\b(notice period|how much notice|when can you start|earliest start)\b", lower_lbl):
            profile["notice_period"] = txt
        elif not profile.get("relocation") and re.search(r"\b(relocat\w*|willing to move)\b", lower_lbl):
            profile["relocation"] = txt

        existing = next((b for b in boilerplate if isinstance(b, dict) and str(b.get("label") or "").strip().lower() == lower_lbl), None)
        if existing:
            if str(existing.get("text") or "").strip() == txt.strip():
                continue
            existing["text"] = txt
            existing.setdefault("source", "learned")
            learned_items.append({"id": existing.get("id", ""), "label": lbl, "text": txt, "source": existing.get("source", "learned")})
        else:
            entry_obj = {"id": store.new_id("ans"), "label": lbl, "text": txt, "source": "learned"}
            boilerplate.append(entry_obj)
            learned_items.append(entry_obj)

    if learned_items:
        profile["boilerplate"] = boilerplate
        store.save_profile(profile)
    return {"learned": len(learned_items), "items": learned_items, "vision": used_vision}


VERIFY_PAGE_SYSTEM = """You are FillDesk's post-fill visual and DOM verification agent.
Given the candidate's Master Profile, the job posting, fields that still look empty, left on a placeholder, or show a validation error (`error_text`), and optionally a screenshot of the filled page:
Identify only the fields that need a fix and return the exact corrected value grounded strictly in the profile.

Rules:
1. NEVER invent employers, dates, salaries/wages, phone numbers, or protected-class/legal attestations.
2. Check phone format errors (e.g. strip +1 / formatting), date format errors (`YYYY-MM-DD`, `MM/YYYY`, `YYYY`), or dropdowns still showing "Select One" / "Choose...".
3. If a field has `options`, `value` MUST match one of the provided option strings.
4. Only return corrections when confident the profile supports them. Never output "[NEEDS INPUT]".
5. Return ONLY valid JSON:
{"corrections": [{"id": 0, "value": "...", "reason": "short explanation"}]}"""


VERIFY_PAGE_SCHEMA: dict[str, Any] = {
    "title": "filldesk_verify_page",
    "type": "object",
    "properties": {
        "corrections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "value": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "value", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["corrections"],
    "additionalProperties": False,
}


def verify_filled_page(
    fields: list[dict],
    profile: dict,
    job: dict | None = None,
    image_data_url: str | None = None,
) -> dict[str, dict]:
    """Inspect post-fill empty/error fields (with optional screenshot) and propose grounded corrections."""
    if not fields or not llm.status().get("usable"):
        return {}
    safe_fields, profile_summary, job_summary = _build_llm_field_context(
        fields[:25], profile, job, has_image=bool(image_data_url)
    )
    if not safe_fields:
        return {}

    user_prompt = json.dumps({
        "profile": profile_summary,
        "job": job_summary,
        "fields_needing_attention": safe_fields,
    }, ensure_ascii=False)

    try:
        resp = llm.complete(
            VERIFY_PAGE_SYSTEM,
            user_prompt,
            expect_json=True,
            image_data_url=image_data_url,
            json_schema=VERIFY_PAGE_SCHEMA,
            cache_system=True,
        )
    except Exception:  # noqa: BLE001
        return {}

    items = resp.get("corrections") if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
    if not isinstance(items, list):
        return {}

    allowed_ids = {f["id"] for f in safe_fields}
    out: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        fid = item.get("id")
        if fid not in allowed_ids:
            continue
        val = str(item.get("value") or "").strip()
        if not val or NEEDS_INPUT_MARK in val.lower():
            continue
        out[str(fid)] = {
            "value": val,
            "reason": str(item.get("reason") or "post-fill verification fix")[:120],
        }
    return out
