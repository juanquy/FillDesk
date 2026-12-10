"""Real-DOM Headless Chrome E2E tests against anonymized ATS HTML fixtures.

Verifies the real `extension/matcher.js` + `extension/datepicker.js` + `extension/content.js`
pipeline inside headless Chrome (no Playwright or third-party dependencies required):
  1. Material-UI / FullStack Connect card form:
     - Zero-width space (`&#8203;`) notchedOutline legends do not corrupt labels
     - Visual-geometry fallback resolves Phone, Portfolio URL, LinkedIn URL, Resume/CV
     - `accept=".pdf"` automatically fetches & attaches `.pdf` (`application/pdf`) rather than `.docx`
  2. JazzHR (`applytojob.com`) two-mode hidden resume uploader:
     - Walks past hidden ancestors to click `#resumator-choose-upload`
     - Reveals `#resumator-resume-upload-wrapper` and attaches the resume file

Run: python3 tests/test_ats_e2e.py
"""
from __future__ import annotations

import base64
import html as html_mod
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXT = ROOT / "extension"


def find_browser() -> str | None:
    for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return None


FAKE_PDF_B64 = base64.b64encode(b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF\n").decode("ascii")
FAKE_DOCX_B64 = base64.b64encode(b"PK\x03\x04fake-docx-bytes").decode("ascii")

MOCK_SNAPSHOT = {
    "version": 3,
    "fingerprint": "e2e-synthetic-fp",
    "packet_id": "pkt_e2e_1",
    "identity": {
        "first_name": "Alex",
        "last_name": "Rivera",
        "full_name": "Alex Rivera",
        "email": "alex.rivera@example.com",
        "phone": "555-019-2834",
        "location": "Austin, TX",
        "city": "Austin",
        "state": "TX",
        "postal_code": "78701",
        "country": "United States",
    },
    "address": {
        "line1": "100 Congress Ave",
        "line2": "",
        "city": "Austin",
        "state": "TX",
        "postal_code": "78701",
        "country": "United States",
    },
    "links": {
        "linkedin": "https://www.linkedin.com/in/alexrivera",
        "github": "https://github.com/alexrivera",
        "portfolio": "https://alexrivera.example",
    },
    "preferences": {
        "willing_to_relocate": "Yes",
        "work_model": "Remote",
        "how_heard": "LinkedIn",
    },
    "experience": [
        {
            "company": "Northbridge Cloud",
            "title": "Senior Systems Engineer",
            "location": "Austin, TX",
            "start": "2022-01",
            "end": "Present",
            "bullets": ["Automated multi-region Kubernetes upgrades."],
        }
    ],
    "education": [
        {"school": "State University", "degree": "BS Computer Science", "end": "2019"}
    ],
    "skills": ["Microsoft 365 & Cloud Administration", "Kubernetes", "Terraform", "Python"],
    "answers": [],
    "docs": {
        "resume_pdf": "/api/packets/pkt_e2e_1/file?fmt=pdf&type=resume",
        "resume_docx": "/api/packets/pkt_e2e_1/file?fmt=docx&type=resume",
        "cover_letter_pdf": "/api/packets/pkt_e2e_1/file?fmt=pdf&type=cover",
        "cover_letter_docx": "/api/packets/pkt_e2e_1/file?fmt=docx&type=cover",
    },
    "doc_names": {
        "resume": "alex-rivera-resume-acme.docx",
        "resume_pdf": "alex-rivera-resume-acme.pdf",
        "cover_letter": "alex-rivera-cover-letter-acme.docx",
        "cover_letter_pdf": "alex-rivera-cover-letter-acme.pdf",
    },
}


def chrome_shim_script() -> str:
    return f"""
<script>
window.__E2E_REQUESTED_FILES = [];
window.__E2E_PREPARE_PAYLOADS = [];
window.__E2E_LISTENERS = [];
window.chrome = {{
  runtime: {{
    id: 'filldesk-e2e-test',
    lastError: null,
    getManifest: () => ({{ version: '0.2.0-e2e' }}),
    onMessage: {{
      addListener: (fn) => {{ window.__E2E_LISTENERS.push(fn); }}
    }},
    sendMessage: (msg, cb) => {{
      const reply = (res) => {{ if (typeof cb === 'function') setTimeout(() => cb(res), 5); }};
      if (!msg) return reply({{ ok: false }});
      if (msg.type === 'get-config') return reply({{ ok: true, server: 'http://127.0.0.1:8756', token: 'e2e-token' }});
      if (msg.type === 'get-packet') return reply({{ ok: true, packet_id: 'pkt_e2e_1' }});
      if (msg.type === 'check-vision-permission') return reply({{ ok: true, granted: false }});
      if (msg.type === 'broadcast-external') return reply({{ ok: true, results: [] }});
      if (msg.type === 'file') {{
        window.__E2E_REQUESTED_FILES.push(msg.path || '');
        const isPdf = String(msg.path || '').includes('fmt=pdf');
        return reply({{ ok: true, base64: isPdf ? '{FAKE_PDF_B64}' : '{FAKE_DOCX_B64}', size: 42 }});
      }}
      if (msg.type === 'api') {{
        const p = String(msg.path || '');
        if (p.startsWith('/api/status')) return reply({{ ok: true, data: {{ llm: {{ provider: 'none' }}, jobs: 1, profile: {{ score: 90 }} }} }});
        if (p.startsWith('/api/settings')) return reply({{ ok: true, data: {{ autofill: {{ ai_fallback: false, auto_learn: false }} }} }});
        if (p.startsWith('/api/autofill/field_memory')) return reply({{ ok: true, data: {{ host: location.hostname, mappings: {{}} }} }});
        if (p.startsWith('/api/autofill/latest')) return reply({{ ok: true, data: {{ packets: [{{ id: 'pkt_e2e_1', company: 'Acme', title: 'Platform Engineer' }}] }} }});
        if (p.startsWith('/api/autofill/snapshot')) return reply({{ ok: true, data: {json.dumps(MOCK_SNAPSHOT)} }});
        if (p.startsWith('/api/autofill/prepare_and_fill')) {{
          window.__E2E_PREPARE_PAYLOADS.push(msg.body || {{}});
          return reply({{ ok: true, data: {{ job_id: 'job_e2e_1', packet_id: 'pkt_e2e_1', title: (msg.body && msg.body.title) || 'Role', company: 'CareCo', snapshot: {json.dumps(MOCK_SNAPSHOT)}, ats: {{ coverage_percent: 82 }} }} }});
        }}
        if (p.startsWith('/api/autofill/report')) return reply({{ ok: true, data: {{ ok: true }} }});
        return reply({{ ok: true, data: {{}} }});
      }}
      reply({{ ok: true }});
    }}
  }},
  storage: {{
    local: {{
      get: (_k, cb) => {{ if (typeof cb === 'function') cb({{}}); return Promise.resolve({{}}); }},
      set: (_v, cb) => {{ if (typeof cb === 'function') cb(); return Promise.resolve(); }},
    }},
    onChanged: {{ addListener: () => {{}} }}
  }}
}};
</script>
"""


MUI_FIXTURE_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Apply — Platform Engineer (Remote)</title>
  <style>
    body { font-family: sans-serif; background: #161b22; color: #e6edf3; padding: 24px; }
    .card { background: #1e2530; border-radius: 8px; padding: 14px 16px; margin-bottom: 14px; max-width: 560px; }
    .card-label { font-size: 14px; margin: 0 0 8px 0; }
    .mui-wrap { position: relative; }
    .mui-input { width: 100%; padding: 10px 12px; background: #161b22; color: #fff; border: 1px solid #444; box-sizing: border-box; }
    .MuiOutlinedInput-notchedOutline { position: absolute; inset: 0; pointer-events: none; border: 1px solid #444; }
    .sr-file { display: none; }
  </style>
</head>
<body>
  <h1>Platform Engineer — Remote</h1>
  <form id="apply-form">
    <div class="card">
      <p class="card-label">First Name*</p>
      <div class="mui-wrap">
        <input id=":r0:" type="text" class="mui-input" placeholder="Enter">
        <fieldset aria-hidden="true" class="MuiOutlinedInput-notchedOutline"><legend><span>&#8203;</span></legend></fieldset>
      </div>
    </div>
    <div class="card">
      <p class="card-label">Last Name*</p>
      <div class="mui-wrap">
        <input id=":r1:" type="text" class="mui-input" placeholder="Enter">
        <fieldset aria-hidden="true" class="MuiOutlinedInput-notchedOutline"><legend><span>&#8203;</span></legend></fieldset>
      </div>
    </div>
    <div class="card">
      <p class="card-label">Email*</p>
      <div class="mui-wrap">
        <input id=":r2:" type="text" class="mui-input" placeholder="Enter">
        <fieldset aria-hidden="true" class="MuiOutlinedInput-notchedOutline"><legend><span>&#8203;</span></legend></fieldset>
      </div>
    </div>
    <div class="card">
      <p class="card-label">Resume/CV*</p>
      <div class="mui-wrap">
        <input id=":r3:" type="text" readonly class="mui-input" value="No file chosen">
        <input id=":r3f:" type="file" accept=".pdf" class="sr-file">
        <fieldset aria-hidden="true" class="MuiOutlinedInput-notchedOutline"><legend><span>&#8203;</span></legend></fieldset>
      </div>
      <div class="helper">Accepted file types: PDF only</div>
    </div>
    <div class="card">
      <p class="card-label">LinkedIn URL*</p>
      <div class="mui-wrap">
        <input id=":r4:" type="text" class="mui-input" placeholder="Enter">
        <fieldset aria-hidden="true" class="MuiOutlinedInput-notchedOutline"><legend><span>&#8203;</span></legend></fieldset>
      </div>
    </div>
    <div class="card">
      <p class="card-label">Portfolio URL</p>
      <div class="mui-wrap">
        <input id=":r5:" type="text" class="mui-input" placeholder="Enter">
        <fieldset aria-hidden="true" class="MuiOutlinedInput-notchedOutline"><legend><span>&#8203;</span></legend></fieldset>
      </div>
    </div>
    <div class="card">
      <p class="card-label">Phone*</p>
      <div class="mui-wrap">
        <input id=":r6:" type="text" class="mui-input" placeholder="Enter">
        <fieldset aria-hidden="true" class="MuiOutlinedInput-notchedOutline"><legend><span>&#8203;</span></legend></fieldset>
      </div>
    </div>
  </form>
  <pre id="__e2e_report"></pre>
  __SHIM__
  <script src="/ext/matcher.js"></script>
  <script src="/ext/datepicker.js"></script>
  <script src="/ext/content.js"></script>
  <script>
    setTimeout(async () => {
      const fn = window.__E2E_LISTENERS[0];
      if (fn) {
        await new Promise((resolve) => fn({ type: 'run' }, {}, resolve));
      }
      const fInput = document.getElementById(':r3f:');
      const attached = fInput && fInput.files && fInput.files[0];
      const report = {
        first: document.getElementById(':r0:').value,
        last: document.getElementById(':r1:').value,
        email: document.getElementById(':r2:').value,
        linkedin: document.getElementById(':r4:').value,
        portfolio: document.getElementById(':r5:').value,
        phone: document.getElementById(':r6:').value,
        file_name: attached ? attached.name : '',
        file_type: attached ? attached.type : '',
        requested_files: window.__E2E_REQUESTED_FILES,
      };
      document.getElementById('__e2e_report').textContent = JSON.stringify(report);
    }, 350);
  </script>
</body>
</html>
"""


JAZZHR_FIXTURE_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Apply for Systems Engineer — Acme</title>
  <style>
    body { font-family: sans-serif; padding: 24px; }
    .none { display: none; }
    .field { margin-bottom: 12px; }
  </style>
</head>
<body>
  <h1>Systems Engineer Application</h1>
  <form id="jazz-form">
    <div class="field">
      <label for="resumator-firstname-value">First Name *</label>
      <input id="resumator-firstname-value" name="resumator-firstname-value" type="text">
    </div>
    <div class="field">
      <label for="resumator-lastname-value">Last Name *</label>
      <input id="resumator-lastname-value" name="resumator-lastname-value" type="text">
    </div>
    <div class="field">
      <label for="resumator-email-value">Email *</label>
      <input id="resumator-email-value" name="resumator-email-value" type="email">
    </div>
    <div class="field">
      <label for="resumator-phone-value">Phone *</label>
      <input id="resumator-phone-value" name="resumator-phone-value" type="tel">
    </div>
    <div class="field" id="resumator-resume-container">
      <label>Resume *</label>
      <div class="resumator-resume-options">
        <a href="#" id="resumator-choose-upload">Attach Resume</a>
        <span> or </span>
        <a href="#" id="resumator-choose-paste">Paste Resume</a>
      </div>
      <div id="resumator-resume-upload-wrapper" class="none">
        <input id="resumator-resume-value" name="resumator-resume-value" type="file" accept=".pdf,.doc,.docx">
      </div>
    </div>
  </form>
  <pre id="__e2e_report"></pre>
  <script>
    document.getElementById('resumator-choose-upload').addEventListener('click', (e) => {
      e.preventDefault();
      document.getElementById('resumator-resume-upload-wrapper').classList.remove('none');
    });
  </script>
  __SHIM__
  <script src="/ext/matcher.js"></script>
  <script src="/ext/datepicker.js"></script>
  <script src="/ext/content.js"></script>
  <script>
    setTimeout(async () => {
      const fn = window.__E2E_LISTENERS[0];
      if (fn) {
        await new Promise((resolve) => fn({ type: 'run' }, {}, resolve));
      }
      const fInput = document.getElementById('resumator-resume-value');
      const attached = fInput && fInput.files && fInput.files[0];
      const wrapper = document.getElementById('resumator-resume-upload-wrapper');
      const report = {
        first: document.getElementById('resumator-firstname-value').value,
        last: document.getElementById('resumator-lastname-value').value,
        email: document.getElementById('resumator-email-value').value,
        phone: document.getElementById('resumator-phone-value').value,
        wrapper_revealed: !wrapper.classList.contains('none'),
        file_name: attached ? attached.name : '',
        file_type: attached ? attached.type : '',
        requested_files: window.__E2E_REQUESTED_FILES,
      };
      document.getElementById('__e2e_report').textContent = JSON.stringify(report);
    }, 350);
  </script>
</body>
</html>
"""


SUBMITTED_FIXTURE_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Application Submitted</title>
</head>
<body>
  <header>
    <div class="search-row">
      <input id="kw" type="text" placeholder="Keyword, Title, Skills">
      <select id="cat"><option>All Categories</option><option>Support</option></select>
      <select id="st"><option>All States</option><option>TX</option></select>
      <button type="button" id="go"><svg width="10" height="10"></svg></button>
      <a href="#" id="adv">Advanced</a>
    </div>
  </header>
  <main>
    <h1>Microsoft System Administrator - SME (Applied)</h1>
    <p>Type: Contract-to-Hire</p>
    <p>Reference ID: JN-000000-00000</p>
    <h3><a href="/careers/apply?job=1">Systems Engineer</a></h3>
    <h3><a href="/careers/apply?job=2">PACS Admin</a></h3>
  </main>
  <pre id="__e2e_report"></pre>
  __SHIM__
  <script src="/ext/matcher.js"></script>
  <script src="/ext/datepicker.js"></script>
  <script src="/ext/content.js"></script>
  <script>
    setTimeout(async () => {
      const fn = window.__E2E_LISTENERS[0];
      let status = null, counts = null;
      if (fn) {
        status = await new Promise((resolve) => fn({ type: 'status' }, {}, resolve));
        const scan = await new Promise((resolve) => fn({ type: 'scan' }, {}, resolve));
        counts = scan && scan.counts;
        await new Promise((resolve) => fn({ type: 'run' }, {}, resolve));
      }
      document.getElementById('__e2e_report').textContent = JSON.stringify({
        app_like: status ? status.appLike : null,
        fill: counts ? (counts.fill || 0) : null,
        submitted: counts ? !!counts.submitted : null,
        kw: document.getElementById('kw').value,
      });
    }, 350);
  </script>
</body>
</html>
"""


GREENHOUSE_COMBINED_FIXTURE_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Job Application for Senior IT Systems Engineer at ExampleCo</title>
</head>
<body>
  <main class="main font-secondary job-post">
    <h1>Senior IT Systems Engineer</h1>
    <div class="job__description body">
      <p>About ExampleCo: We build reliable clinical infrastructure for global research teams.</p>
      <h3>Responsibilities</h3>
      <ul>
        <li>Administer Linux and Windows server fleets, Entra ID, Intune, and Terraform automation.</li>
        <li>Maintain zero-trust networking, endpoint compliance, and Kubernetes observability stacks.</li>
        <li>Partner with engineering and security teams on incident response and SOC 2 audits.</li>
      </ul>
      <h3>Requirements</h3>
      <ul>
        <li>5+ years of experience in systems engineering, cloud infrastructure, and Python/Bash scripting.</li>
        <li>Hands-on experience with AWS, Azure, Okta/Entra SSO, and MDM fleet management.</li>
      </ul>
    </div>
    <div class="application--container">
      <h2>Apply for this job</h2>
      <form id="gh-form">
        <label for="first_name">First Name*</label><input id="first_name" type="text">
        <label for="last_name">Last Name*</label><input id="last_name" type="text">
        <label for="email">Email*</label><input id="email" type="email">
        <label for="phone">Phone*</label><input id="phone" type="tel">
        <label for="linkedin">LinkedIn Profile</label><input id="linkedin" type="url">
        <label for="country">Country*</label>
        <select id="country"><option>United States</option><option>Canada</option></select>
      </form>
    </div>
  </main>
  <pre id="__e2e_report"></pre>
  __SHIM__
  <script src="/ext/matcher.js"></script>
  <script src="/ext/datepicker.js"></script>
  <script src="/ext/content.js"></script>
  <script>
    setTimeout(async () => {
      const fn = window.__E2E_LISTENERS[0];
      if (fn) {
        await new Promise((resolve) => fn({ type: 'tailor' }, {}, resolve));
      }
      const p = window.__E2E_PREPARE_PAYLOADS[0] || null;
      document.getElementById('__e2e_report').textContent = JSON.stringify({
        prepared_count: window.__E2E_PREPARE_PAYLOADS.length,
        title: p ? p.title : '',
        desc_len: p && p.description ? p.description.length : 0,
        has_resp: p && p.description ? /Responsibilities/i.test(p.description) : false,
        has_req: p && p.description ? /Requirements/i.test(p.description) : false,
        has_form_noise: p && p.description ? /Apply for this job/i.test(p.description) : false,
      });
    }, 350);
  </script>
</body>
</html>
"""


WORKDAY_SKILLS_FIXTURE_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Apply — Systems Engineer (Workday)</title>
  <style>
    body { font-family: sans-serif; padding: 24px; }
    .wd-prompt { border: 1px solid #999; max-width: 360px; padding: 8px; }
    .chip { display: inline-block; background: #eef; padding: 3px 8px; margin: 2px; border-radius: 12px; }
    [role="option"] { padding: 6px; cursor: pointer; }
  </style>
</head>
<body>
  <h1>My Experience</h1>
  <form id="wd-form">
    <div data-automation-id="formField-skills">
      <h3>Skills</h3>
      <label for="wd-skills">Type to Add Skills</label>
      <div id="selected-skills"></div>
      <div class="wd-prompt" data-automation-id="multiselectInputContainer">
        <input id="wd-skills" type="text" placeholder="Search" role="combobox" aria-haspopup="listbox" aria-controls="wd-skill-list">
        <div id="wd-skill-list" role="listbox" data-automation-id="promptList">
          <div role="option">No Items.</div>
        </div>
      </div>
    </div>
  </form>
  <pre id="__e2e_report"></pre>
  <script>
    const TAXONOMY = ['Microsoft 365', 'Cloud Administration', 'Kubernetes', 'Terraform', 'Python'];
    const input = document.getElementById('wd-skills');
    const list = document.getElementById('wd-skill-list');
    const selected = [];
    function renderList(q) {
      const ql = String(q || '').trim().toLowerCase();
      list.innerHTML = '';
      if (!ql || ql.includes(',')) {
        const d = document.createElement('div');
        d.setAttribute('role', 'option');
        d.textContent = 'No Items.';
        list.appendChild(d);
        return;
      }
      const hits = TAXONOMY.filter((s) => s.toLowerCase().includes(ql));
      if (!hits.length) {
        const d = document.createElement('div');
        d.setAttribute('role', 'option');
        d.textContent = 'No Items.';
        list.appendChild(d);
        return;
      }
      for (const h of hits) {
        const opt = document.createElement('div');
        opt.setAttribute('role', 'option');
        opt.setAttribute('data-automation-id', 'promptOption');
        opt.textContent = h;
        opt.addEventListener('click', () => {
          if (!selected.includes(h)) {
            selected.push(h);
            const chip = document.createElement('span');
            chip.className = 'chip';
            chip.textContent = h;
            document.getElementById('selected-skills').appendChild(chip);
          }
        });
        list.appendChild(opt);
      }
    }
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') renderList(input.value);
    });
    input.addEventListener('input', () => renderList(input.value));
  </script>
  __SHIM__
  <script src="/ext/matcher.js"></script>
  <script src="/ext/datepicker.js"></script>
  <script src="/ext/content.js"></script>
  <script>
    setTimeout(async () => {
      const fn = window.__E2E_LISTENERS[0];
      if (fn) {
        await new Promise((resolve) => fn({ type: 'run' }, {}, resolve));
      }
      document.getElementById('__e2e_report').textContent = JSON.stringify({
        selected,
        search_leftover: document.getElementById('wd-skills').value,
      });
    }, 350);
  </script>
</body>
</html>
"""


class FixtureHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/apply/mui-connect":
            body = MUI_FIXTURE_HTML.replace("__SHIM__", chrome_shim_script()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/apply/jazzhr":
            body = JAZZHR_FIXTURE_HTML.replace("__SHIM__", chrome_shim_script()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/careers/jobapplication-submitted":
            body = SUBMITTED_FIXTURE_HTML.replace("__SHIM__", chrome_shim_script()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/careaccess/jobs/4464514009":
            body = GREENHOUSE_COMBINED_FIXTURE_HTML.replace("__SHIM__", chrome_shim_script()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/apply/workday-skills":
            body = WORKDAY_SKILLS_FIXTURE_HTML.replace("__SHIM__", chrome_shim_script()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/ext/"):
            name = path[len("/ext/"):]
            if name in ("matcher.js", "datepicker.js", "content.js"):
                body = (EXT / name).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
                return
        self.send_response(404)
        self.end_headers()


class AtsFixtureE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = find_browser()
        if not cls.browser:
            raise unittest.SkipTest("no Chromium/Chrome browser installed")
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "httpd"):
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def _run_fixture(self, route: str) -> dict:
        tmp = Path(tempfile.mkdtemp(prefix="filldesk_e2e_"))
        try:
            url = f"http://127.0.0.1:{self.port}{route}"
            env = {**os.environ, "DISPLAY": ""}
            proc = subprocess.run(
                [
                    self.browser,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--user-data-dir=" + str(tmp / "profile"),
                    "--window-size=1280,1400",
                    "--virtual-time-budget=6000",
                    "--dump-dom",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
            dom = proc.stdout
            m = re.search(r'<pre id="__e2e_report">(.*?)</pre>', dom, re.S)
            self.assertIsNotNone(m, f"E2E report missing in rendered DOM (rc={proc.returncode}, stderr={proc.stderr[:400]})")
            raw = html_mod.unescape(m.group(1).strip())
            self.assertTrue(raw, "E2E report pre was empty")
            return json.loads(raw)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_mui_connect_resolves_visual_labels_and_uploads_pdf(self):
        rep = self._run_fixture("/apply/mui-connect")
        self.assertEqual(rep["first"], "Alex")
        self.assertEqual(rep["last"], "Rivera")
        self.assertEqual(rep["email"], "alex.rivera@example.com")
        self.assertEqual(rep["linkedin"], "https://www.linkedin.com/in/alexrivera")
        self.assertEqual(rep["portfolio"], "https://alexrivera.example")
        self.assertEqual(re.sub(r"\D", "", rep["phone"]), "5550192834")
        self.assertEqual(rep["file_name"], "alex-rivera-resume-acme.pdf")
        self.assertEqual(rep["file_type"], "application/pdf")
        self.assertTrue(any("fmt=pdf" in p for p in rep["requested_files"]), rep["requested_files"])

    def test_jazzhr_reveals_hidden_uploader_and_attaches_resume(self):
        rep = self._run_fixture("/apply/jazzhr")
        self.assertEqual(rep["first"], "Alex")
        self.assertEqual(rep["last"], "Rivera")
        self.assertEqual(rep["email"], "alex.rivera@example.com")
        self.assertEqual(re.sub(r"\D", "", rep["phone"]), "5550192834")
        self.assertTrue(rep["wrapper_revealed"], "hidden #resumator-resume-upload-wrapper was not revealed")
        self.assertTrue(rep["file_name"].startswith("alex-rivera-resume-acme."), rep)
        self.assertTrue(len(rep["requested_files"]) >= 1, rep)

    def test_submitted_confirmation_page_fills_nothing_and_skips_search_bar(self):
        rep = self._run_fixture("/careers/jobapplication-submitted")
        self.assertEqual(rep["kw"], "", "FillDesk typed into the site's job-search box")
        self.assertEqual(rep["fill"], 0, rep)
        self.assertFalse(rep["app_like"], "a post-submit confirmation page was treated as an application")
        self.assertTrue(rep["submitted"], rep)

    def test_greenhouse_combined_page_tailors_full_description(self):
        rep = self._run_fixture("/careaccess/jobs/4464514009")
        self.assertEqual(rep["prepared_count"], 1, "Tailor was blocked on combined job+form page")
        self.assertEqual(rep["title"], "Senior IT Systems Engineer")
        self.assertGreater(rep["desc_len"], 450, "Description was truncated by TEXT_LIMIT")
        self.assertTrue(rep["has_resp"])
        self.assertTrue(rep["has_req"])
        self.assertFalse(rep["has_form_noise"], "mainText should prefer .job__description over form container")

    def test_workday_multi_skill_prompt_adds_individual_chips(self):
        rep = self._run_fixture("/apply/workday-skills")
        self.assertIn("Kubernetes", rep["selected"])
        self.assertIn("Terraform", rep["selected"])
        self.assertIn("Python", rep["selected"])
        self.assertIn("Microsoft 365", rep["selected"])
        self.assertEqual(rep["search_leftover"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
