# FillDesk

A local job-application filler you can actually trust with your name.

You keep one accurate profile. For each job it drafts a **packet** — a tailored
resume, a cover letter, and answers to that employer's questions. You edit it and
approve it. Then a Chrome extension types *exactly what you approved* into the
application, field by field, in front of you, and stops. You read the page and
press Submit yourself.

It is deliberately not an auto-apply bot. Volume is the thing that makes AI
applications bad; the point here is fewer applications that are actually good,
with a human in the loop at the one step that matters.

```
┌──────────────┐   save job    ┌──────────────────┐   approved packet   ┌───────────────┐
│ Chrome tab    │ ────────────► │  local server     │ ◄───────────────── │  Chrome tab     │
│ job listing   │               │  127.0.0.1:8756   │   (typed into the  │  application    │
│ (you browsing)│ ◄──────────── │  dashboard + API  │ ───► form)         │  form           │
└──────────────┘   packet +     │  your data in ./  │   preview/fill     └───────────────┘
                  review        └──────────────────┘
                                     │  only outbound call:
                                     ▼
                             your chosen model provider
```

![The FillDesk panel reviewing an application: 8 fields to fill, 2 documents to attach, 8 it refuses](docs/img/refusals.png)

*The extension panel, mid-review, on the sample form that ships with the app. Green =
will fill, amber = verify, red = **you must answer, and this tool will not touch it**.
The persona is the invented demo one and nothing is sent anywhere.*

---

## What it refuses to do

These are hard-coded, tested from both sides (Python and JavaScript), and **not
user-configurable**:

![Sample application form with the FillDesk panel beside it](docs/img/review-panel.png)

*The panel's count line reads `8 to fill · 2 uploads · 8 you answer`. On a real portal
those eight red rows are the whole argument for review-first: they are the questions
where an autofiller destroys your application, or worse, your credibility.*

| Never | Why |
|---|---|
| Press **Submit** / Apply / Finish / Send | A wrong application sent at 3×/s is worse than none. There is no `.submit(` anywhere in the extension; a test asserts it. |
| Answer **race, ethnicity, gender, religion, sexual orientation** | Protected-class self-identification. An autofilled wrong answer is a legal problem, not a formatting problem. |
| Answer **disability / accommodation** | Same, plus it can follow you. |
| Answer **veteran / protected-veteran status** | Same. |
| Answer **work authorization, citizenship, visa sponsorship** | The single most damaging thing to get wrong, and the one auto-fillers get wrong. |
| Answer **age / date of birth**, **arrests or convictions**, **health, marital status** | Same category of harm. |
| Sign or attest anything ("I certify that…", signature fields) | You certify. Not a script. |
| Type anything you did not approve | Unapproved packets return HTTP 423 to the extension; answers containing `[NEEDS INPUT]` are never typed. |
| Touch passwords, card numbers, SSN / tax IDs | Those plus "search" boxes and captcha widgets are excluded outright. |
| Upload your data anywhere | The only outbound network call is the model call you configure. Everything else is loopback. |

Fields it *can* answer but always flags amber: salary, relocation/work model,
start date, notice period, clearances, references.

## What it does well

- **One profile, every application.** Identity, address, links, work history (including company phone & references), education, skills, and your own reusable answers, stored locally in `./data/`.
- **1-Click Tailor & Fill.** Scrapes the job posting on screen, tailors your resume and cover letter, computes honest **ATS keyword coverage**, and fills the application form — or use **Profile Fill** to fill straight from your Master Profile.
- **AI-First Full-Page Analyzer + Vision Verifier.** When an LLM is configured (including multimodal vision models), FillDesk evaluates the entire visible form together (preventing compound-prefix misclassifications like `Employer 1: Start Date`), verifies post-fill validation errors visually and via DOM, and self-corrects missed fields.
- **Self-Learning Answer Memory.** Answers you type or edit manually on a form are normalized into your reusable Answer Bank (`boilerplate`) when you advance pages or save the job, so you do not answer the same screening question twice.
- **Shadow DOM & Iframe-Aware.** Pierces open Shadow DOM web components (ADP, Salesforce LWC, Workday widgets) and coordinates across iframes while filtering out hidden cookie-consent banners.
- **Honest keyword coverage.** Shows the percentage of posting terms covered by your resume plus top matched and missing keywords, instead of inventing a proprietary ATS score.
- **Works with no API key.** Rule-based packets: template cover letter, your saved answers matched by intent, and skeletons where it would otherwise guess.
- **Watchable autofill.** Fields highlight green (filled), amber (verify), red (you must answer). Multi-page forms get `Next page` — never `Submit`.
- **Review one field at a time.** Switch on `Ask per field` in the panel and it stops at every field: `Y` fills, `N` leaves it to you, `A` fills the rest, `Esc` stops. **Undo what FillDesk typed** clears what it wrote.
- **Compliance claims are stripped out of drafts.** Every drafted resume, cover letter, and answer is scanned sentence by sentence; unverified status/compliance claims are replaced with `[NEEDS INPUT]`, and the dashboard shows you what was removed and why.
- **Imports, not re-typing.** `tools/import_skills.py` for a skills list, `tools/import_linkedin.py` for your own **LinkedIn data export**, and `POST /api/profile/resume` for PDF/DOCX resume ingestion.
- **Local-first.** Your resume, address, work history, and API token live only in `./data/` (gitignored). Delete that folder and this tool has nothing.

---

### Rewrite what you wrote, without adding to it

Every answer field has **Polish with AI**: you write the honest clumsy sentence, the
model restates it professionally. It is a style-only operation and the rewrite is
diffed against everything you have already put in writing, so a rewrite that
introduces a figure, an employer, a tool or a legal-status claim is **refused** and
your words are kept — with the refused version shown, so you can take the wording and
fix the invented part yourself.

A rewrite always lands as *unverified*, which means the extension cannot type it until
you read it and tick the box again. On the profile tab, the rewrite is only placed in
the box: saving stays your decision.

## Installation & Setup

**Requirements:**
- **Python 3.10+** (standard library only — zero `pip install` dependencies)
- **Google Chrome** or any Chromium-based browser (Brave, Edge, Arc)
- *Optional:* `poppler-utils` (`pdftotext`) for cleaner PDF resume parsing; Node.js 18+ only if you want to run JavaScript tests

### 1. Clone and start the local server
Copy the repository URL from the green **Code** button on GitHub (or download the ZIP), then run:
```bash
git clone <repository-url>
cd FillDesk
./run.sh --open
```
This starts the local backend on **`http://127.0.0.1:8756`**, opens the dashboard in your browser, and prints your local **extension token** in the terminal (also viewable in Dashboard → **Settings**). Keep that terminal running while applying (or install it as a user service).

### 2. Install the Chrome extension
1. Open `chrome://extensions` in your browser.
2. Enable **Developer mode** (toggle in the top-right corner).
3. Click **Load unpacked** and select the `extension/` folder inside `FillDesk/`.
4. Click the **FillDesk** toolbar icon → paste the **token** from step 1 → click **Save connection**.
5. *(Tip)* Whenever you update the repo and click Reload (↺) on `chrome://extensions`, refresh any already-open job tabs (`F5`) so the updated content script attaches.

### 3. Add your profile & optional AI model
1. Open the dashboard (`http://127.0.0.1:8756`) → **Profile**:
   - Upload your PDF/DOCX resume (or paste Markdown) to populate your experience, skills, and education, then review every field and add your full street address and optional references.
   - Add answers to common questions under **Your reusable answers** (FillDesk also learns new answers automatically as you fill forms).
2. *(Optional, recommended)* Go to **Settings → Writing model** and pick your provider:
   - **OpenAI / OpenAI-compatible** (OpenAI, OpenRouter, vLLM, LM Studio, Groq, etc. — vision-capable models unlock screenshot-assisted form analysis & post-fill verification)
   - **Anthropic**, **Gemini**, or local **Ollama** (`llama3.1`, etc.)
   - Click **Test model** → **Save settings**. Without a key, FillDesk runs 100% offline in rule-based mode.

Full step-by-step walkthrough: **[QUICKSTART.md](QUICKSTART.md)**

## Try it on your own resume first

Before the extension touches anything, see what this tool makes of your real
resume and exactly what it would type, refuse and leave alone:

```bash
python3 tools/dry_run.py --resume ~/resumes/me.pdf
python3 tools/dry_run.py --resume me.docx --posting a_real_posting.txt --company Acme --title "Systems Engineer"
```

It reads the file, drafts profile fields from it (contact details, links, roles,
dates, bullets), builds a packet, runs the **real** field matcher over a sample
application form, and writes `reports/dry-run-<stamp>.md` with every decision
itemised: filled / attached / flagged-for-you / left-alone / refused, and what it
**could not** work out. Your existing profile is backed up first and the report
prints the restore command. No job site is contacted; with no model key nothing
leaves the machine at all.

PDF reading uses `pdftotext` when poppler is installed and falls back to a
built-in reader. Either way, if a PDF has no usable text layer (a scan, or
subsetted CID fonts) it says so instead of pasting garbage into your profile.

## How to use it (Daily loop)

On any job posting or application portal, the floating **FillDesk** panel mounts automatically (or click the toolbar icon → **Open panel on this page**):

- **Tailor & Fill**: Scrapes the job posting + live form questions, tailors your resume and cover letter, displays your **ATS keyword coverage %**, runs the AI full-page analyzer, types approved fields, attaches resume/cover letter documents, and verifies empty/error fields.
- **Profile Fill**: Fills directly from your Master Profile without re-tailoring the resume.
- **Preview**: Highlights planned fields (`green` = fill, `amber` = verify, `red` = blocked/manual) before typing anything.
- **Save job**: Saves the listing so you can review/edit the full packet in the dashboard (`http://127.0.0.1:8756`) before approving.
- **Ask per field**: Prompts `Y` (fill), `N` (skip), `A` (fill rest), `Esc` (stop) on every field.
- **Next page**: Advances multi-page forms (never clicks Submit). Also captures any manual edits you typed into your reusable Answer Bank.

```
browse a listing → Tailor & Fill (or Save job → Build packet → Approve → Profile Fill)
     → review highlighted fields → answer any red/compliance fields yourself
     → you press Submit
```

Shortcuts: `Ctrl+Shift+F` fill, `Ctrl+Shift+S` save job (customizable at `chrome://extensions/shortcuts`).

## Layout

```
server/            stdlib-only backend
  app.py           HTTP server, routing, CORS + token gate, multipart uploads
  packet.py        packet builder: LLM path + rule-based path, question extraction
  sensitive.py     the compliance wall (mirrored in extension/matcher.js)
  llm.py           openai-compatible / anthropic / gemini / ollama / none
  store.py         profile, jobs, packets, event stats in ./data
  resume_parse.py  DOCX + best-effort PDF text extraction
  resume_export.py markdown → ATS DOCX, print-to-PDF HTML, keyword coverage
web/               dashboard (vanilla JS): profile, jobs, packet review, settings
  preview.html     a sample application form to test the extension against
extension/         Chrome MV3
  matcher.js       pure field-classifier — unit tested in Node, no DOM
  content.js       form scanning, value injection, uploads, panel UI
  background.js    token-carrying proxy to localhost + all-frames broadcast
  popup.html/js    connection, packet picker, page actions
tools/
  seed_demo.py     demo profile + two jobs
  dry_run.py       your resume in, a review report out — no browser, no job site
  use_pi_model.py  developer shortcut: adopt a locally configured endpoint
  simulate.mjs     browser-free dry run of the matcher on preview.html
  make_icons.py    generates the extension icons
tests/             90 checks: API, rules, resume ingestion, compliance parity, matcher behaviour
data/              your data (gitignored): profile.json, jobs/, packets/, api_token
```

## How the matching works

`content.js` builds a descriptor per control: label (via `label[for]`, `aria-label`,
`aria-labelledby`, wrapping label, preceding sibling, container text), section
heading, name/id/placeholder/`autocomplete`, options, radio group context, date
hint. Compliance is decided **first**, on the whole signal, so a loose rule can
never claim an EEO field. Then:

1. A **sentence** on the form is treated as an employer question and matched against
   your approved answers (exact text, then intent, then token overlap ≥ 0.6).
2. Otherwise **structural rules** map it to your profile (identity, address, links,
   documents, employment history, education, review-flagged fields).
3. Otherwise it is **left alone with a reason** — visible in the panel and in
   `data/events.jsonl`.

Two rules exist purely to stop confident nonsense:

- employment start/end dates need *employment context* (a section heading or
  employer/title neighbours), so "Earliest start date" cannot be filled with your
  first job's start date;
- nothing is typed for a question whose approved answer still contains
  `[NEEDS INPUT]`.

Writing into the page uses the framework-safe path: native setter where available,
React `_valueTracker` reset, then `input` + `change` + `blur`, because React and
Angular otherwise silently discard a direct `.value =` assignment. Selects match an
option by normalised text and refuse to guess between "3-5 years" and "5+ years".
File inputs are filled by fetching the approved document through the service
worker and assigning a `DataTransfer` (works on most, not all, uploaders).

## Storage & API

Everything is JSON in `./data`. Loopback-only by default; the extension must send
`x-filldesk-token` (copied from Settings) so a random web page cannot read your
profile off `127.0.0.1:8756`.

Main endpoints: `GET/PUT /api/profile`, `POST /api/profile/resume`, `GET|POST /api/jobs`, `POST /api/jobs/capture`, `POST /api/packets`, `PUT /api/packets/<id>`, `POST /api/packets/<id>/approve`, `GET /api/packets/<id>/file?fmt=docx|html|txt`, `GET /api/packets/<id>/ats`, `POST /api/autofill/prepare_and_fill`, `POST /api/autofill/analyze_page`, `POST /api/autofill/verify_page`, `POST /api/autofill/learn_answers`, `POST /api/autofill/map_fields`, `GET /api/autofill/snapshot` (423 until approved), `POST /api/events`, `GET/PUT /api/settings`, `GET /api/status`.

## Verify

```bash
./tests.sh                 # full Python + Node test suite (no browser needed)
pytest                     # all Python API, extension, resume, and PII-history tests
node tools/simulate.mjs    # what would be filled, uploaded, refused on preview.html
python3 tools/dry_run.py --resume your_resume.pdf   # the whole pipeline, on your real resume
```

## Honest limitations

Read this before trusting it with your job search.

- **It is only as good as your profile.** Garbage in, confidently worded garbage out.
- **ATS coverage is uneven and I cannot promise otherwise.** Greenhouse, Lever,
  Workable, Ashby and plain HTML forms are the easy cases; Workday, SuccessFactors,
  Taleo and iCIMS fight you with shadow DOM, iframes and lazy sections. Use
  **Preview** on a real form first — it shows exactly what would be filled before
  anything is typed. The panel's "unrecognised" count is the honest number.
- **File upload injection works on most uploaders, not all.** Some re-validate
  through their own XHR and will reject a synthetic file. It tells you when it fails.
- **PDF resume extraction is best-effort.** With poppler's `pdftotext` installed it
  handles most real resumes; without it, complex layouts lose their column order.
  No text layer (a scan) means pasting the text instead. Either way the tool refuses
  to ingest text it cannot read as language, and `tools/dry_run.py` shows you
  everything it got wrong **before** you rely on it.
- **Model output still needs your eyes.** The prompt forbids inventing employers,
  dates, metrics and credentials, and gaps come back as `[NEEDS INPUT]`, but a model
  can still word something you would not. Approval is yours.
- **Job boards' terms of service.** This reads the page you already have open and
  saves it to your own machine — like a clipper. It does not crawl, does not
  automate LinkedIn's Easy Apply, and does not log in as you. Automated bulk apply
  violates most boards' terms and gets accounts flagged; that is also why this tool
  has no "apply to 200 jobs" button.
- **Detection.** A well-tailored, human-reviewed application typed at human speed and
  submitted by you is not the thing ATSs flag; bot-speed bulk submission is. Nobody
  can promise how a specific ATS will treat AI-assisted text — including the vendors
  that claim to.
- **No accounts, no sync, no mobile app.** One machine. `data/` is the whole state,
  so `tar czf` it and copy it over.
- **Unpacked extension only, for now.** Loading `extension/` takes two minutes and
  needs Developer mode, which is fine for a technical user and a wall for everyone
  else. A store-listed build is a packaging decision, not a code change.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Popup says *cannot reach http://127.0.0.1:8756* | `./run.sh` is not running, or the port differs. Set the server URL in the popup. |
| Extension says *missing or wrong X-FillDesk-Token* | Dashboard → Settings → copy token → paste into the popup → Save connection. |
| Nothing happens on the page | Reload the tab after installing the extension. Content scripts do not attach to tabs opened before installation. |
| Panel does not appear | It only mounts on pages that look like applications/ATS hosts. Use the popup's **Fill application** — it works anywhere. |
| Fields go in and then vanish | A framework re-render. Check the browser console; report the host and the field label — this is the classic autofill failure. |
| Upload refuses the file | Attach it by hand. The panel logs why. |
| Packet says *no employer questions found* | They were not in the saved text. On the live form, press **Save job** again (it re-scans the visible form), or paste the questions into the job's description. |
| A compliance field looks filled | It never is. Press Preview; red outline = untouched and yours. |

## Making it better

The durable moat in this category is not the model, it is field-mapping coverage
with tests. Highest-value next steps:

1. A per-ATS fixture suite: save the DOM of each form you actually hit into
   `tests/fixtures/`, extend the matcher tests, and watch the unrecognised count fall.
2. Per-host adapters for the hostile ones (Workday shadow DOM, SuccessFactors
   iframes) rather than more generic heuristics.
3. Interview prep from the same packet, since the material is already there.
4. Follow-up drafting (thank-yous, recruiter replies) from `data/jobs` status.

## Your data

Your data stays in `./data` on this machine. The token in `data/api_token` guards
that API; treat it like a password and never enable `FILLDESK_OPEN_API` on a shared
machine. Notes, research and drafts you keep beside the code are yours: nothing is
uploaded, and `tests/test_no_personal_data.py` scans git history for strings from
your local profile so personal data cannot ride along when you publish.

The one place your text leaves the machine is the model endpoint **you** configure —
your provider's privacy terms apply there, and no key works without you typing it.

## License, Support & Issues

FillDesk is **free and open-source** under the **MIT License** — see [LICENSE.md](LICENSE.md) and [TERMS.md](TERMS.md).

> **You are responsible for every answer, document, and application submission made
> using FillDesk, and you should review each one before you press Submit.**

Found a bug, an unrecognised field on a job portal, or want to suggest a feature?
Open a ticket in the **Issues** tab at the top of this GitHub repository *(please do not paste your real name, address, phone, resume, or API keys in public issues)*.
