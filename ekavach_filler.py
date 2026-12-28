"""
eKavach CBAC Auto-Filler
------------------------
Logs in to eKavach, opens NCD > NCD Enrollment feature > Pending CBAC List,
and fills the CBAC form for each pending patient (dropdowns, checkboxes and
Yes/No radio buttons), then optionally submits.

Run the GUI:      python ekavach_filler.py
Headless dry run: python ekavach_filler.py --cli --dry-run --max 1
"""
import argparse
import csv
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

import esanjeevani
import history
import licensing
import updater
import vault

BASE = licensing.user_dir()          # writable per-user data folder (config, screenshots)
CONFIG_FILE = BASE / "config.json"
TASKS = ["1. CBAC form  (Pending CBAC List)",
         "2. Full Screening  (NCD Screening - complete remaining steps)",
         "3. Full Screening + CBAC  (Pending CBAC -> NCD Screening)",
         "4. eSanjeevani  (Add Patient + Save as Draft)"]
LOGIN_URL = "https://ekavach.nhm.up.gov.in/imtecho-ui/"
BROWSER_NAMES = {"chrome": "Google Chrome", "msedge": "Microsoft Edge"}
BROWSER_CHOICES = {"Automatic (Chrome, else Edge)": "auto", "Google Chrome": "chrome", "Microsoft Edge": "msedge"}

# Examination tabs opened after Personal History is saved. ALL values come from the CSV - never invented.
#   num    : number inputs {column: (min, max)}      radios : Yes/No questions (default No when the tab is used)
#   checks : tick-boxes (ticked only if the CSV says yes)   status : CSV column holding the clinical status
_S2 = ("SUSPECTED", "NO_ABNORMALITY")
_S3 = ("SUSPECTED", "CONFIRMED", "NO_ABNORMALITY")
NORMAL_EXAM_DEFAULTS = {
    "fasting": "82",
    "pp": "82",
    "random": "82",
    "glucoseDone": "no",
    "sys": "120",
    "dia": "80",
    "hr": "72",
    "height": "160",
    "weight": "58",
    "copd": "0",
}
CLINICAL = [
    {"label": "Hypertension", "pane": "hypertension-main", "dto": "hypertensionDto", "ok": _S2,
     "num": {"systolicBloodPressure": (40, 300), "diastolicBloodPressure": (20, 200), "heartRate": (20, 250)},
     "radios": [], "checks": [], "status": "hypertensionStatus",
     "required": ["systolicBloodPressure", "diastolicBloodPressure", "heartRate", "hypertensionStatus"]},
    {"label": "Diabetes", "pane": "diabetes-main", "dto": "diabetesDto", "ok": _S2,
     "num": {"fastingBloodSugar": (20, 800), "postPrandialBloodSugar": (20, 800),
             "bloodSugar": (20, 800), "hba1c": (0, 100)},
     "radios": [], "checks": [], "status": "diabetesStatus", "required": ["bloodSugar", "diabetesStatus"]},
    {"label": "Oral", "pane": "oral-main", "dto": "oralDto", "ok": _S3, "num": {},
     "radios": ["anyIssuesInMouth"], "checks": ["restrictedMouthOpening"], "status": "oralStatus",
     "required": ["oralStatus"]},
    {"label": "Breast", "pane": "breast-main", "dto": "breastDto", "ok": _S3, "num": {}, "radios": [],
     "checks": ["sizeChange", "colorChange", "painInBreast", "nippleNotOnSameLevel", "anyRetractionOfNipple",
                "lymphadenopathy", "dischargeFromNipple"],
     "status": "breastStatus", "required": ["breastStatus"]},
    {"label": "Cervical", "pane": "cervical-main", "dto": "cervicalDto", "ok": _S3, "num": {},
     "radios": ["excessiveBleedingDuringPeriods", "bleedingBetweenPeriods", "postmenopausalBleeding",
                "bleedingAfterIntercourse", "excessiveSmellingVaginalDischarge", "trainedViaExamination",
                "excessiveDischarge"],
     "checks": [], "status": "cervicalStatus", "required": ["cervicalStatus"]},
    {"label": "COPD", "pane": "copd-main", "dto": "copdDto", "ok": (), "num": {}, "radios": ["cough"],
     "checks": [], "status": None, "extra": ["copdSeverity"], "required": ["copdSeverity"]},
]


ORDER = ["Personal History", "Hypertension", "Diabetes", "Oral", "Breast", "Cervical", "COPD"]


def norm_status(v):
    low = str(v).strip().lower().replace("_", " ")
    if "suspect" in low:
        return "SUSPECTED"
    if "confirm" in low:
        return "CONFIRMED"
    if "no abnormal" in low or low in ("normal", "no", "none", "nad"):
        return "NO_ABNORMALITY"
    return None


# Yes/No questions on the form (radio `name` attribute). Default answer = No.
RADIO_FIELDS = [
    "consumeAlcoholDaily", "bpDiabetesHeartHistory",
    # Early detection
    "shortnessOfBreath", "coughingMoreThan2Weeks", "fever2weeks", "weightLoss",
    "nightSweats", "currentlyTakingAntiTBDrugs", "AnyoneInFamilyCurrentTB",
    "historyOfTb", "bloodInSputum", "recurrentUlceration", "recurrentTingling",
    "cloudyVision", "difficultyInReading", "eyePain", "eyeRedness",
    "difficultyInHearing", "fitsHistory", "difficultyInOpeningMouth",
    "anyMouthUlcers", "anyMouthGrowth", "anyPatch", "voiceToneChange",
    "painInChewing", "skinDiscoloration", "thickenedSkin", "nodulesOnSkin",
    "sensationLossPalm", "clawingOfFingers", "tinglingOrNumbness",
    "inabilityToCloseEyelid", "difficultyWalking", "difficultyHoldingObjects",
    # Occupational exposure
    "cropResidue", "garbageLeaves", "workingInIndustry",
]

# Dropdowns: name -> default option *value*. "" = leave untouched.
SELECT_DEFAULTS = {
    "mobileOwner": "",              # SELF | FAMILY_MEMBER | OTHER
    "educationStatus": "",          # e.g. string:701 (Illiterate)
    "insuranceScheme": "false",     # true = Yes, false = No
    "smokeOrConsumeGutka": "NEVER", # NEVER | IN_PAST | DAILY
    "waist": "FIRST",               # FIRST = lowest bucket (gender-specific list); or LT90 | 91TO100 | GT100 | LT80 | 81TO90 | GT90
    "physicalActivity150Min": "ATLEAST_150",  # ATLEAST_150 | LESS_THAN_150
}

DEFAULT_CONFIG = {
    "username": "",
    "password": "",
    "review_before_submit": False,
    "max_patients": 5,
    "cooldown_sec": 3,
    "headless": False,
    "browser": "auto",
    "batch": {},
    "defaults": {
        "radio": "no",
        "selects": SELECT_DEFAULTS,
        "issues_none": True,
        "address1": "",
        "address2": "",
    },
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.exists():
        user = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def to_bool_str(v):
    return "true" if str(v).strip().lower() in ("yes", "y", "true", "1") else "false"


def load_overrides(csv_path):
    """CSV with column `ekavach_id` plus any field names (radio / select names).
    Returns {ekavach_id: {field: value}} in file order (dict preserves order)."""
    rows = {}
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            eid = (r.get("ekavach_id") or "").strip()
            if eid:
                rows[eid] = {k: v.strip() for k, v in r.items()
                             if k != "ekavach_id" and v is not None and v.strip() != ""}
    return rows


class Runner:
    def __init__(self, cfg, log, overrides=None, dry_run=False, confirm=None, stop=None):
        self.cfg, self.log = cfg, log
        self.overrides = overrides or {}
        self.dry_run = dry_run
        self.confirm = confirm          # callable(patient_label) -> "submit" | "skip" | "stop"
        self.stop = stop or threading.Event()
        self.pg = None
        self.run_records = []

    def _cooldown(self, extra=0):
        secs = max(0.0, float(self.cfg.get("cooldown_sec", 3) or 0) + extra)
        if secs > 0 and not self.stop.is_set():
            self.log(f"  Cooling down {secs:g}s...")
            self.stop.wait(secs)

    # ---- navigation -------------------------------------------------------
    def login(self):
        pg = self.pg
        for attempt in range(3):  # the portal is sometimes slow / resets connections
            try:
                pg.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
                pg.wait_for_selector("[data-test=username]", timeout=60000)
                break
            except Exception:
                if attempt == 2:
                    raise RuntimeError("Could not reach the eKavach login page. Check your internet connection.")
                self.log("  Portal slow - retrying…")
        for attempt in range(3):
            pg.fill("[data-test=username]", self.cfg["username"])
            pg.fill("[data-test=password]", self.cfg["password"])
            pg.click("[data-test=login-btn]")
            try:
                pg.wait_for_url("**/dashboard/**", timeout=90000)   # the portal is sometimes very slow after the login call
                break
            except PWTimeout:
                try:
                    page_text = pg.inner_text("body").lower()
                except Exception:
                    page_text = ""
                if "something went wrong" in page_text or "retry after" in page_text:
                    if attempt == 2:
                        raise RuntimeError("The eKavach portal is having trouble right now (it says 'Something went "
                                           "wrong, retry after some time'). Your password is probably fine - "
                                           "please try again in a few minutes.")
                    self.log("  Portal is having trouble - waiting 30 s and retrying the login…")
                    pg.wait_for_timeout(30000)
                    pg.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
                    pg.wait_for_selector("[data-test=username]", timeout=60000)
                    continue
                raise RuntimeError("Login failed - check username/password.")
        pg.wait_for_timeout(2500)
        self.log("Logged in.")

    def open_pending_list(self, tab="Pending CBAC List", wait_sel="button:visible:has-text('Fill CBAC')"):
        for attempt in range(3):  # the portal menu is sometimes not ready when clicked
            try:
                return self._open_list_once(tab, wait_sel)
            except Exception as e:
                if attempt == 2:
                    raise
                self.log("  Portal menu not ready - retrying…")
                self.pg.goto(LOGIN_URL + "techo/dashboard/webtasks", wait_until="domcontentloaded")
                self.pg.wait_for_timeout(4000)

    def _open_list_once(self, tab, wait_sel):
        pg = self.pg
        if "/ncd/members" not in pg.url:
            pg.get_by_text("NCD", exact=True).first.click(timeout=60000)
            pg.wait_for_timeout(1000)
            pg.get_by_text("NCD Reports").first.click(timeout=60000)
            pg.wait_for_timeout(1000)
            pg.get_by_text("NCD Enrollment feature").first.click(timeout=60000)
            pg.wait_for_timeout(5000)
        pg.mouse.move(900, 500)  # close the flyout menu
        pg.wait_for_timeout(800)
        link = pg.locator("a:visible", has_text=tab).first
        link.click(timeout=60000)
        # Wait for the list to load, but stop early if the tab itself says the list is empty,
        # e.g. "Pending CBAC List (0)": there is nothing to wait for.
        for waited in range(180):
            if pg.locator(wait_sel).count():
                break
            if waited >= 12:
                try:
                    if re.search(r"\(\s*0\s*\)", link.inner_text(timeout=2000)):
                        self.log(f"  '{tab}' is empty - no patients are waiting there.")
                        break
                except Exception:
                    pass
            pg.wait_for_timeout(500)
        else:
            raise PWTimeout(f"The '{tab}' list did not load.")
        pg.wait_for_timeout(500)

    def search_list(self, query):
        """Search the current NCD list (Pending CBAC or NCD Screening) by Ekavach ID or Family ID."""
        q = (query or "").strip()
        if not q:
            return
        by = "familyId" if (q.upper().startswith("FM") or "/" in q) else "memberId"
        self.log(f"Searching list by {'Family ID' if by == 'familyId' else 'Ekavach ID'}: {q}")
        self.pg.locator(f"input[name=search][value={by}]").first.evaluate("e => e.click()")
        self.pg.wait_for_timeout(400)
        self.pg.locator("input[name=searchString]").first.fill(q)
        self.pg.locator("button.search-filter").first.evaluate("e => e.click()")
        self.pg.wait_for_timeout(2500)

    def pending_rows(self):
        """[(ekavach_id, patient_name)] for visible rows in the pending tab."""
        return self.pg.evaluate("""()=>[...document.querySelectorAll('tbody tr')]
            .filter(r=>r.offsetParent && /Fill CBAC/.test(r.innerText))
            .map(r=>{const c=r.querySelectorAll('td');
                const off=/^\\d+$/.test(c[0].innerText.trim())?1:0;
                return [c[1+off].innerText.trim(), c[0+off].innerText.trim()]})""")

    def click_fill(self, eid):
        row = self.pg.locator("tbody tr:visible", has_text=eid).first
        row.locator("button:has-text('Fill CBAC')").click()
        self.pg.wait_for_selector("select[name=insuranceScheme], input[name=cbacScore], input[type=radio]", timeout=90000)
        self.pg.wait_for_timeout(1500)

    # ---- form filling -----------------------------------------------------
    def rec(self, eid, name, status, score="", msg="", answers=None, task_type=""):
        self.run_records.append({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "task": task_type,
            "eid": eid,
            "name": name,
            "status": status,
            "score": str(score),
            "msg": msg,
        })
        try:
            history.add(self.cfg.get("username", ""), eid, name, status, score, msg, answers)
        except Exception as e:  # history must never break a run
            self.log(f"  (could not write history: {e})")

    def export_run_excel(self):
        if not self.run_records:
            return None
        reports_dir = BASE / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        out = reports_dir / f"ekavach_report_{time.strftime('%Y-%m-%d_%H-%M-%S')}.xlsx"
        try:
            import openpyxl
            from openpyxl.styles import Font, PatternFill
        except Exception as e:
            self.log(f"Could not export Excel proof (openpyxl missing: {e})")
            return None

        wb = openpyxl.Workbook()
        hdr_font = Font(bold=True, color="FFFFFF")
        hdr_fill = PatternFill("solid", fgColor="1F4E78")

        def write_sheet(ws, headers, rows):
            ws.append(headers)
            for cell in ws[1]:
                cell.font = hdr_font
                cell.fill = hdr_fill
            for r in rows:
                ws.append(r)
            for col in ws.columns:
                w = max((len(str(c.value or "")) for c in col), default=10)
                ws.column_dimensions[col[0].column_letter].width = min(w + 3, 60)

        cbac = [r for r in self.run_records if r["task"] == "CBAC"]
        ncd = [r for r in self.run_records if r["task"] == "NCD Screening"]
        esanj = [r for r in self.run_records if r["task"] == "eSanjeevani"]

        ws_sum = wb.active
        ws_sum.title = "Summary"
        def counts(recs):
            sub = sum(1 for r in recs if r["status"] == "Submitted")
            fail = sum(1 for r in recs if r["status"] in ("Failed", "Error"))
            skip = sum(1 for r in recs if r["status"] == "Skipped")
            dry = sum(1 for r in recs if r["status"] == "Dry run")
            return sub, fail, skip, dry

        c_sub, c_fail, c_skip, c_dry = counts(cbac)
        n_sub, n_fail, n_skip, n_dry = counts(ncd)
        e_sub, e_fail, e_skip, e_dry = counts(esanj)
        sum_rows = [
            ["Generated At", time.strftime("%Y-%m-%d %H:%M:%S")],
            ["Portal User", self.cfg.get("username", "")],
            ["Task", self.cfg.get("task", "cbac")],
            ["Search ID", self.cfg.get("search_id", "") or "-"],
            ["CBAC - Submitted", c_sub],
            ["CBAC - Failed/Error", c_fail],
            ["CBAC - Skipped", c_skip],
            ["CBAC - Dry run", c_dry],
            ["NCD Screening - Submitted", n_sub],
            ["NCD Screening - Failed/Error", n_fail],
            ["NCD Screening - Skipped", n_skip],
            ["NCD Screening - Dry run", n_dry],
            ["eSanjeevani - Submitted", e_sub],
            ["eSanjeevani - Failed/Error", e_fail],
            ["eSanjeevani - Dry run", e_dry],
            ["Total Entries", len(self.run_records)],
        ]
        write_sheet(ws_sum, ["Metric", "Value"], sum_rows)

        if cbac:
            ws_c = wb.create_sheet("CBAC")
            write_sheet(
                ws_c,
                ["S.No", "Timestamp", "Ekavach ID", "Patient Name", "Status", "CBAC Score", "Notes / Error"],
                [[i, r["ts"], r["eid"], r["name"], r["status"], r["score"], r["msg"]] for i, r in enumerate(cbac, 1)],
            )
        if ncd:
            ws_n = wb.create_sheet("NCD Screening")
            write_sheet(
                ws_n,
                ["S.No", "Timestamp", "Ekavach ID", "Patient Name", "Status", "BMI", "Steps / Notes"],
                [[i, r["ts"], r["eid"], r["name"], r["status"], r["score"], r["msg"]] for i, r in enumerate(ncd, 1)],
            )
        if esanj:
            ws_e = wb.create_sheet("eSanjeevani")
            write_sheet(
                ws_e,
                ["S.No", "Timestamp", "Reference / ID", "Patient Name", "Status", "Complaint", "Details / Error"],
                [[i, r["ts"], r["eid"], r["name"], r["status"], r["score"], r["msg"]] for i, r in enumerate(esanj, 1)],
            )

        wb.save(out)
        self.log(f"Excel proof saved: {out}")
        return out

    def fill_form(self, eid):
        pg, d = self.pg, self.cfg["defaults"]
        ov = self.overrides.get(eid, {})
        answers = {}

        # selects
        for name, default in d["selects"].items():
            val = ov.get(name, default)
            if val == "":
                continue
            sel = pg.locator(f"select[name={name}]")
            if not sel.count():
                continue
            first_sel = sel.first
            if not first_sel.is_visible():
                continue
            answers[name] = val
            if val.upper() == "FIRST":  # first real option (e.g. waist differs by gender)
                if first_sel.locator("option").count() > 1:
                    val = first_sel.locator("option").nth(1).get_attribute("value")
                    first_sel.select_option(value=val, timeout=3000)
                continue
            try:
                first_sel.select_option(value=val, timeout=3000)
            except Exception:  # allow the visible label too ("Never", "Yes", ...)
                try:
                    first_sel.select_option(label=val, timeout=3000)
                except Exception:
                    pass

        # Auto-fill any other required/visible dropdowns not explicitly configured (e.g. Mental Health PHQ-2)
        explicitly_skipped = [k for k, v in d["selects"].items() if ov.get(k, v) == ""]
        extra_selects = pg.evaluate("""([skip, ov]) => {
            const skipSet = new Set(skip);
            const filled = {};
            for (const e of document.querySelectorAll('select')) {
                const name = e.getAttribute('name') || '';
                const model = (e.getAttribute('ng-model') || '').split('.').pop();
                const key = name || model;
                if (!key) continue;
                const isReq = e.required || e.hasAttribute('required') || e.classList.contains('ng-invalid');
                if (skipSet.has(name) && !isReq) continue;
                if (!e.offsetParent && !isReq) continue;
                if (e.selectedIndex > 0 && e.value) continue;
                if (e.options.length <= 1) continue;
                const want = (ov[name] ?? ov[model] ?? '').trim();
                let idx = 1;
                if (want) {
                    const found = [...e.options].findIndex((o, k) => k > 0 && (o.value === want || o.text.trim().toLowerCase() === want.toLowerCase()));
                    if (found > 0) idx = found;
                }
                e.selectedIndex = idx;
                e.dispatchEvent(new Event('change', {bubbles: true}));
                try { if (window.jQuery) window.jQuery(e).trigger('chosen:updated'); } catch (_) {}
                filled[key] = e.options[idx].text.trim();
            }
            return filled;
        }""", [explicitly_skipped, ov])
        answers.update(extra_selects)

        # "Do you have any of the following problems?" -> None
        if d.get("issues_none", True):
            box = pg.locator("input[type=checkbox][ng-model='ncdmd.cbac.issues.none']")
            if box.count() and not box.first.is_checked():
                box.first.evaluate("e => e.click()")  # styled label overlays the real input
                if not box.first.is_checked():
                    raise RuntimeError("could not tick 'None' checkbox")

        # text fields
        for key, model in (("address1", "ncdmd.cbac.address1"), ("address2", "ncdmd.cbac.address2")):
            v = ov.get(key, d.get(key, ""))
            if v:
                loc = pg.locator(f"input[ng-model='{model}']")
                if loc.count() and loc.first.is_visible():
                    loc.first.fill(v)

        # radios
        default_radio = to_bool_str(d.get("radio", "no"))
        # Discover every Yes/No group actually on the page (female patients get extra breast /
        # gynae questions; the form may add more later), not just the known list.
        page_radios = pg.evaluate("()=>[...new Set([...document.querySelectorAll('input[type=radio]')]"
                                  ".map(r=>r.name).filter(n=>n))]")
        for name in list(dict.fromkeys(RADIO_FIELDS + page_radios)):
            if name not in page_radios:
                continue  # question not shown for this patient
            val = to_bool_str(ov[name]) if name in ov else default_radio
            answers[name] = "Yes" if val == "true" else "No"
            alts = ("true", "yes", "1") if val == "true" else ("false", "no", "0")
            r = None
            for cand in alts:
                loc = pg.locator(f"input[type=radio][name='{name}'][value='{cand}']")
                if loc.count():
                    r = loc.first
                    break
            if r is None:
                continue
            r.evaluate("e => e.click()")  # DOM click: immune to overlapping labels
            if not r.is_checked():
                raise RuntimeError(f"could not set radio '{name}'")

        # Safety net: refuse to submit if any visible Yes/No group is still unanswered.
        missing = pg.evaluate("""()=>{const g={};document.querySelectorAll('input[type=radio]').forEach(r=>{
            if(!r.name||!r.offsetParent)return; g[r.name]=g[r.name]||r.checked; if(r.checked)g[r.name]=true});
            return Object.keys(g).filter(k=>!g[k])}""")
        if missing:
            raise RuntimeError("unanswered questions: " + ", ".join(missing))
        pg.wait_for_timeout(400)
        score_loc = pg.locator("input[name=cbacScore]")
        score = score_loc.first.input_value() if score_loc.count() else ""
        return score, answers

    def submit(self, eid):
        pg = self.pg
        pg.locator("button:has-text('Submit')").first.click()
        try:
            pg.wait_for_url("**/ncd/members*", timeout=60000)
            return True
        except PWTimeout:
            return False


    # ---- task 2: Personal history + examination (NCD Screening list) ------------
    def load_all_rows(self, max_rounds=60, want=()):
        """The NCD Screening list loads 10 more patients each time you scroll to its end - keep scrolling until
        no new rows appear, so patients beyond the first 10 are not missed."""
        pg, last = self.pg, -1
        cnt = "()=>[...document.querySelectorAll('tbody tr')].filter(r=>r.offsetParent&&r.querySelector('button.dropdown-toggle')).length"
        stable = 0
        for _ in range(max_rounds):
            n = pg.evaluate(cnt)
            if want and all(pg.locator("tbody tr:visible", has_text=w).count() for w in want):
                return n   # the patient(s) you chose are on screen - no need to load the rest
            stable = stable + 1 if n == last else 0
            if stable >= 2:
                break
            last = n
            pg.evaluate("()=>{for(const e of document.querySelectorAll('*')){if(e.scrollHeight>e.clientHeight+20"
                        "&&getComputedStyle(e).overflowY!='visible')e.scrollTop=e.scrollHeight}"
                        "window.scrollTo(0,document.body.scrollHeight)}")
            pg.wait_for_timeout(2000)
        return last

    def scroll_more(self):
        """Scroll the NCD Screening list to its end once; True if new rows appeared."""
        pg = self.pg
        cnt = "()=>[...document.querySelectorAll('tbody tr')].filter(r=>r.offsetParent&&r.querySelector('button.dropdown-toggle')).length"
        before = pg.evaluate(cnt)
        for _ in range(3):
            if self.stop.is_set():
                return False
            pg.evaluate("()=>{for(const e of document.querySelectorAll('*')){if(e.scrollHeight>e.clientHeight+20"
                        "&&getComputedStyle(e).overflowY!='visible')e.scrollTop=e.scrollHeight}"
                        "window.scrollTo(0,document.body.scrollHeight)}")
            for _ in range(8):
                if self.stop.is_set():
                    return False
                pg.wait_for_timeout(300)
                if pg.evaluate(cnt) > before:
                    return True
        return False

    def screening_rows(self):
        """[(ekavach_id, name)] of NCD Screening rows whose CBAC is done and Examine button is enabled."""
        return self.pg.evaluate("""()=>[...document.querySelectorAll('tbody tr')]
            .filter(r=>{
                if(!r.offsetParent || !r.querySelector('button.dropdown-toggle:not(.disabled)')) return false;
                const c=r.querySelectorAll('td');
                if(c.length>10 && c[9].innerText.trim().toUpperCase()!=='YES') return false;
                return true;
            })
            .map(r=>{const c=r.querySelectorAll('td');
                const off=/^\\d+$/.test(c[0].innerText.trim())?1:0;
                return [c[1+off].innerText.trim(), c[0+off].innerText.trim()]})""")

    def open_exam_tab(self, eid):
        pg = self.pg
        row = pg.locator("tbody tr:visible", has_text=eid).first
        row.locator("button.dropdown-toggle").click()
        pg.wait_for_timeout(500)
        with pg.context.expect_page(timeout=90000) as info:
            row.locator("a.dropdown-item", has_text="Perform Screening").first.evaluate("e => e.click()")
        tab = info.value
        tab.set_default_timeout(90000)
        tab.wait_for_function("()=>!!(document.querySelector('.nav-tabs a.active')||document.querySelector('.nav-tabs li.active'))",
                              timeout=45000)
        try:  # wait until the patient summary (right-hand panel) has loaded
            tab.wait_for_function("()=>/Score/.test(document.body.innerText)", timeout=60000)
        except Exception:
            pass
        tab.wait_for_timeout(4000)  # let the portal settle on its current step
        self._avail = set(tab.evaluate("()=>[...document.querySelectorAll('.nav-tabs a')].filter(a=>a.offsetParent).map(a=>a.innerText.trim())"))
        return tab

    def fill_exam(self, tab, eid):
        d, ov = self.cfg["defaults"], self.overrides.get(eid, {})
        answers = {}
        # measurements must be supplied - they are never invented
        if "height" not in ov or "weight" not in ov:  # no CSV values: read what the portal has recorded
            got = tab.evaluate(r"""()=>{const t=document.body.innerText;
                const h=t.match(/Height\s+([\d.]+)\s*cms/i), w=t.match(/Weight\s+([\d.]+)\s*kg/i);
                return [h?h[1]:'', w?w[1]:'']}""")
            ov = self.overrides.setdefault(eid, {})
            if got[0] and got[1]:
                ov["height"], ov["weight"] = got
                self.log(f"  Using height {got[0]} cm / weight {got[1]} kg recorded on the portal")
            elif ov.get("_batch_height") and ov.get("_batch_weight"):
                ov["height"], ov["weight"] = ov["_batch_height"], ov["_batch_weight"]
                b = self.cfg.get("batch") or {}
                src = "batch" if (b.get("enabled") and b.get("height") and b.get("weight")) else "normal default"
                self.log(f"  Portal has no height/weight - using {src} values {ov['height']} cm / {ov['weight']} kg")
            else:
                ov["height"], ov["weight"] = NORMAL_EXAM_DEFAULTS["height"], NORMAL_EXAM_DEFAULTS["weight"]
                self.log(f"  Portal has no height/weight - using normal default values {ov['height']} cm / {ov['weight']} kg")
        try:
            h, w = float(ov.get("height", "")), float(ov.get("weight", ""))
        except ValueError:
            raise RuntimeError("invalid height/weight")
        if not (60 <= h <= 250 and 10 <= w <= 150):
            raise RuntimeError(f"height {h} / weight {w} outside the form's allowed range (60-250 cm, 10-150 kg)")
        # Health Infrastructure (hidden 'chosen' select): first real option unless the CSV names one
        sel = tab.locator("select[ng-model='ncdmd.member.cbac.referredFromInstitute']")
        want = ov.get("healthInfrastructure", "") or self.cfg.get("health_infra", "")
        try:  # options are loaded asynchronously
            sel.evaluate("e => new Promise(res => { const t = setInterval(() => { if (e.options.length > 1) "
                         "{ clearInterval(t); res(true) } }, 200); setTimeout(() => { clearInterval(t); res(false) }, 60000) })")
        except Exception:
            pass
        picked = sel.evaluate("""(e, want) => {
            let i = [...e.options].findIndex((o, k) => k > 0 && (!want || o.text.trim() === want));
            if (i < 1) return null;
            e.selectedIndex = i; e.dispatchEvent(new Event('change', {bubbles: true}));
            return e.options[i].text.trim()}""", want)
        if not picked:
            raise RuntimeError("could not choose Health Infrastructure")
        answers["healthInfrastructure"] = picked
        # Personal history radios (default No, overridable by column name)
        default_radio = to_bool_str(d.get("radio", "no"))
        names = tab.evaluate("()=>[...new Set([...document.querySelectorAll('input[type=radio]')]"
                             ".filter(r=>r.offsetParent).map(r=>r.name).filter(n=>n))]")
        for name in names:
            val = to_bool_str(ov[name]) if name in ov else default_radio
            answers[name] = "Yes" if val == "true" else "No"
            r = tab.locator(f"input[type=radio][name='{name}'][value='{val}']")
            r.evaluate("e => e.click()")
            if not r.is_checked():
                raise RuntimeError(f"could not set radio '{name}'")
        tab.fill("input[name=height]", str(ov["height"]))
        tab.fill("input[name=weight]", str(ov["weight"]))
        answers["height"], answers["weight"] = ov["height"], ov["weight"]
        tab.wait_for_timeout(500)
        bmi = tab.evaluate("()=>{const i=document.querySelector('input[name=bmi]')||"
                           "[...document.querySelectorAll('input')].find(x=>x.offsetParent&&x.readOnly&&x.type=='text'&&!x.placeholder);"
                           "return i?i.value:''}")
        answers["bmi_shown"] = bmi
        return bmi, answers

    def save_exam(self, tab):
        """Click Save & Continue. Returns (ok, message)."""
        self.close_popups(tab)
        tab.locator("button:visible:has-text('Save & Continue')").first.click()
        tab.wait_for_timeout(4000)
        invalid = tab.evaluate("()=>[...document.querySelectorAll('.is-invalid')].filter(e=>e.offsetParent).length")
        toast = tab.evaluate("()=>[...document.querySelectorAll('.toast, .toast-message, [class*=toast]')]"
                             ".map(e=>e.innerText.trim()).filter(Boolean).join(' | ')")
        if invalid:
            return False, f"{invalid} field(s) still invalid"
        return True, toast or "Saved (no validation errors)"


    # ---- Hypertension / Diabetes / Oral / Breast / Cervical tabs --------------
    @staticmethod
    def _keys(sp):
        return list(sp["num"]) + sp["radios"] + sp["checks"] + sp.get("extra", []) + ([sp["status"]] if sp["status"] else [])

    def active_clinical(self, eid):
        ov = self.overrides.get(eid, {})
        avail = getattr(self, "_avail", None)   # tabs this patient actually has (males have no Breast/Cervical)
        return [sp for sp in CLINICAL if any(k in ov for k in self._keys(sp))
                and (avail is None or sp["label"] in avail)]

    def check_clinical(self, eid):
        """Validate CSV data for the tabs BEFORE anything is saved. Returns a list of problems."""
        ov, problems = self.overrides.get(eid, {}), []
        for sp in self.active_clinical(eid):
            miss = [k for k in sp["required"] if k not in ov]
            if miss:
                problems.append(f"{sp['label']}: CSV is missing {', '.join(miss)}")
            for k, (lo, hi) in sp["num"].items():
                if k in ov:
                    try:
                        if not lo <= float(ov[k]) <= hi:
                            problems.append(f"{sp['label']}: {k}={ov[k]} outside {lo}-{hi}")
                    except ValueError:
                        problems.append(f"{sp['label']}: {k}='{ov[k]}' is not a number")
            if sp["status"] and sp["status"] in ov and norm_status(ov[sp["status"]]) not in sp["ok"]:
                nice = " / ".join(x.replace("_", " ").title() for x in sp["ok"])
                problems.append(f"{sp['label']}: {sp['status']} must be one of: {nice}")
        return problems

    def fill_pane(self, tab, sp, eid):
        ans, invalid = self._fill_pane_once(tab, sp, eid)
        if invalid:  # the page sometimes lags behind the click: wait and try once more
            tab.wait_for_timeout(2000)
            ans, invalid = self._fill_pane_once(tab, sp, eid)
        return ans, invalid

    def _fill_pane_once(self, tab, sp, eid):
        """Fill one tab's fields (works even while the tab is hidden). Returns (answers, invalid_field_names)."""
        ov = self.overrides.get(eid, {})
        vals = {k: str(ov[k]) for k in sp["num"] if k in ov}
        yn = {k: to_bool_str(ov.get(k, "no")) for k in sp["radios"]}
        cb = {k: to_bool_str(ov.get(k, "no")) == "true" for k in sp["checks"]}
        status = norm_status(ov[sp["status"]]) if sp["status"] else None
        sev = str(ov.get("copdSeverity", "")).strip() if sp["dto"] == "copdDto" else ""
        if sev and not sev.startswith("number:"):
            sev = "number:" + sev
        want = ov.get("healthInfrastructure", "") or self.cfg.get("health_infra", "")
        try:  # the Health Infrastructure list loads a moment after the tab opens - wait for it
            tab.evaluate("(p)=>new Promise(res=>{const t=setInterval(()=>{const e=document.querySelector('#'+p+' select[name=hospital]');"
                         "if(e&&e.options.length>1){clearInterval(t);res(1)}},300);setTimeout(()=>{clearInterval(t);res(0)},60000)})", sp["pane"])
        except Exception:
            pass
        rdk = to_bool_str(ov.get("isRdk", "yes")) if sp["dto"] == "diabetesDto" else ""
        tab.evaluate("""([dto, vals, yn, cb, status, want, rdk, sev]) => {
            const fire = (e, t) => e.dispatchEvent(new Event(t, {bubbles: true}));
            const q = m => document.querySelector(`[ng-model='${dto}.${m}']`);
            const need = m => { const e = q(m); if (!e) throw new Error('field not found: ' + m); return e };
            const pick = (e, f) => { const i = [...e.options].findIndex((o, k) => k > 0 && f(o));
                if (i < 1) throw new Error('option not found'); e.selectedIndex = i; fire(e, 'change'); };
            pick(need('referredFromInstitute'), o => !want || o.text.trim() === want);   // Health Infrastructure first
            if (rdk) { const r = document.querySelector(`input[type=radio][ng-model='${dto}.isRdk'][value='${rdk}']`);
                       if (r) r.click(); }                                              // Yes/No before the numbers
            for (const [k, v] of Object.entries(vals)) { const e = need(k); e.value = v; fire(e, 'input'); fire(e, 'change'); }
            for (const [k, v] of Object.entries(yn)) {
                const r = document.querySelector(`input[type=radio][ng-model='${dto}.${k}'][value='${v}']`);
                if (!r) throw new Error('radio not found: ' + k); r.click(); }
            for (const [k, v] of Object.entries(cb)) { const e = need(k); if (e.checked !== v) e.click(); }
            if (status) pick(need('status'), o => o.value === status);
            if (sev) pick(need('score'), o => o.value === sev);
        }""", [sp["dto"], vals, yn, cb, status, want, rdk, sev])
        tab.wait_for_timeout(500)
        if self.close_popups(tab):
            tab.wait_for_timeout(600)
        # fields the portal has locked (tab not reached yet) are ignored; they are enabled once the step is active
        invalid = tab.evaluate("(p)=>[...document.querySelectorAll('#'+p+' input.ng-invalid, #'+p+' select.ng-invalid')]"
                               ".filter(e=>!e.disabled).map(e=>e.name||e.getAttribute('ng-model'))", sp["pane"])
        L = sp["label"]
        ans = {f"{L}.{k}": v for k, v in vals.items()}
        ans.update({f"{L}.{k}": ("Yes" if v == "true" else "No") for k, v in yn.items()})
        ans.update({f"{L}.{k}": ("Yes" if v else "No") for k, v in cb.items()})
        if status:
            ans[f"{L}.status"] = status
        if sev:
            ans[f"{L}.dyspnoeaSeverity"] = sev
        if rdk:
            ans[f"{L}.bloodGlucoseTestDone"] = "Yes" if rdk == "true" else "No"
        return ans, invalid

    @staticmethod
    def close_popups(tab):
        """Close the portal's informational pop-up ('Information for Patient ...') that can cover the Save button."""
        try:
            return tab.evaluate(r"""()=>{let n=0;for(const m of document.querySelectorAll('.modal')){
                if(!m.classList.contains('in')||/confirm/i.test(m.innerText))continue;
                const b=[...m.querySelectorAll('button')].find(x=>/^\s*(close|ok)\s*$/i.test(x.innerText));
                if(b){b.click();n++}}return n}""")
        except Exception:
            return 0

    def active_tab(self, tab):
        # the portal puts 'active' on the <a> for some patients and on the <li> for others
        return tab.evaluate("()=>{const a=document.querySelector('.nav-tabs a.active')||"
                            "document.querySelector('.nav-tabs li.active a')||document.querySelector('.nav-tabs li.active');"
                            "return a?a.innerText.trim():''}")

    def wait_active_change(self, tab, cur, timeout=25):
        end = time.time() + timeout
        while time.time() < end:
            now = self.active_tab(tab)
            if now and now != cur:
                return now
            tab.wait_for_timeout(500)
        return cur

    def todo_tabs(self, eid, cur):
        """CSV-supplied tabs that still need doing, given the portal's current step."""
        i0 = ORDER.index(cur) if cur in ORDER else 0
        todo, skipped = [], []
        for sp in self.active_clinical(eid):
            (todo if ORDER.index(sp["label"]) >= i0 else skipped).append(sp["label"])
        return todo, skipped

    def dry_exam(self, tab, eid):
        """Dry run: fill what the portal currently shows (and the supplied later tabs, hidden). Saves nothing."""
        answers, bmi = {}, ""
        cur = self.active_tab(tab)
        self.log(f"  Portal is at step: {cur}")
        todo, skipped = self.todo_tabs(eid, cur)
        for l in skipped:
            self.log(f"  {l}: already recorded in the portal - would be skipped")
        if cur == "Personal History":
            bmi, a = self.fill_exam(tab, eid)
            answers.update(a)
            self.log(f"  Personal history filled (BMI {bmi})")
        for sp in self.active_clinical(eid):
            if sp["label"] in skipped:
                continue
            ans, invalid = self.fill_pane(tab, sp, eid)
            answers.update(ans)
            self.log(f"  {sp['label']} tab: filled, invalid fields: {invalid or 'none'}")
            if invalid:
                raise RuntimeError(f"{sp['label']}: fields still invalid: {invalid}")
        return bmi, answers

    def drive_exam(self, tab, eid):
        """Resumable: complete each unfinished step the portal asks for, in its own order.
        Returns (ok, message, answers, bmi)."""
        answers, parts, bmi = {}, [], ""
        cur = self.active_tab(tab)
        pending, skipped = self.todo_tabs(eid, cur)
        for l in skipped:
            parts.append(f"{l} already recorded")
            self.log(f"  {l}: already recorded in the portal - skipped")

        def result(ok, extra=""):
            return ok, "; ".join(parts + ([extra] if extra else [])), answers, bmi

        for _ in range(10):
            cur = self.active_tab(tab)
            if cur not in ORDER and any("saved" in x for x in parts):
                # the portal closed the examination (returned to the patient list) = all its steps are complete;
                # steps it never offered (e.g. Oral already screened earlier) are simply not needed
                left = ", ".join(pending)
                return result(True, f"portal finished the examination" + (f" ({left} not needed)" if left else ""))
            if cur == "Personal History":
                bmi, a = self.fill_exam(tab, eid)
                answers.update(a)
                self.log(f"  Personal history filled (BMI {bmi})")
                ok, msg = self.save_exam(tab)
                if not ok:
                    return result(False, f"Personal History FAILED: {msg}")
                parts.append("Personal history saved")
                self.log("  Personal history saved")
                if self.wait_active_change(tab, cur) == cur:
                    return result(False, "portal did not move on after Personal History")
                continue
            if not pending:
                if not self.active_clinical(eid):
                    return result(False, f"stopped at {cur}: no readings supplied for the remaining steps "
                                         f"(add them in a CSV to complete)")
                break
            sp = next((x for x in CLINICAL if x["label"] == cur), None)
            if sp is None or sp["label"] not in pending:
                # no data for this step (e.g. Breast/Cervical): try to jump to the next step we do have data for
                tab.evaluate("(l)=>{const a=[...document.querySelectorAll('.nav-tabs a')].find(x=>x.innerText.trim()===l);"
                             " if(a) a.click()}", pending[0])
                tab.wait_for_timeout(1500)
                if self.active_tab(tab) == pending[0]:
                    self.log(f"  {cur}: no data supplied - moved on to {pending[0]}")
                    continue
                why = "not automated" if sp is None else "no readings supplied - fill Batch readings or a CSV"
                return result(False, f"stopped at {cur} ({why}); still to do: {', '.join(pending)}")
            ans, invalid = self.fill_pane(tab, sp, eid)
            answers.update(ans)
            if invalid:
                return result(False, f"{cur} FAILED: invalid fields {invalid}")
            # the Diabetes 'button' is a <div class="btn"> with ng-click, so match any visible .btn / button
            btn = tab.locator(f"#{sp['pane']} button:visible, #{sp['pane']} .btn:visible").filter(
                has_text=re.compile("save|submit|continue", re.I))
            if not btn.count():
                return result(False, f"{cur} FAILED: save button not found")
            self.close_popups(tab)
            btn.first.click()
            tab.wait_for_timeout(1500)
            yes = tab.locator(".modal:visible button:has-text('Yes'), .bootbox:visible button:has-text('Yes')")
            if yes.count():  # portal's "Confirm action" pop-up (e.g. BP checked 3 times) - values come from the user's CSV
                self.log(f"  Confirm pop-up: {' '.join(tab.locator('.modal:visible').first.inner_text().split())[:90]} -> Yes")
                yes.first.click()
            tab.wait_for_timeout(2000)
            bad = tab.evaluate("(p)=>[...document.querySelectorAll('#'+p+' .is-invalid')].filter(e=>e.offsetParent).length",
                               sp["pane"])
            if bad:
                return result(False, f"{cur} FAILED: {bad} field(s) invalid")
            parts.append(f"{cur} saved")
            self.log(f"  {cur} saved")
            pending.remove(cur)
            if pending:
                self.wait_active_change(tab, cur)
        if pending:
            return result(False, f"incomplete; still to do: {', '.join(pending)}")
        return result(True)

    def apply_batch(self, eid):
        """Apply normal default readings (and operator-entered batch readings when enabled) where the CSV has no value."""
        b = self.cfg.get("batch") or {}
        use_batch = bool(b.get("enabled"))

        def val(k):
            v = b.get(k) if use_batch else ""
            return str(v).strip() if v not in (None, "") else NORMAL_EXAM_DEFAULTS[k]

        ov = self.overrides.setdefault(eid, {})
        no = "No Abnormality Detected"
        vals = {
            "anyIssuesInMouth": "no", "restrictedMouthOpening": "no", "oralStatus": no,
            "cough": "no", "copdSeverity": val("copd"), "breastStatus": no, "cervicalStatus": no,
            "fastingBloodSugar": val("fasting"), "postPrandialBloodSugar": val("pp"),
            "bloodSugar": val("random"), "isRdk": val("glucoseDone"), "diabetesStatus": no,
            "systolicBloodPressure": val("sys"), "diastolicBloodPressure": val("dia"),
            "heartRate": val("hr"), "hypertensionStatus": no,
        }
        for k in ("sizeChange", "colorChange", "painInBreast", "nippleNotOnSameLevel", "anyRetractionOfNipple",
                  "lymphadenopathy", "dischargeFromNipple", "excessiveBleedingDuringPeriods", "bleedingBetweenPeriods",
                  "postmenopausalBleeding", "bleedingAfterIntercourse", "excessiveSmellingVaginalDischarge",
                  "trainedViaExamination", "excessiveDischarge"):
            vals[k] = "no"
        # height/weight: used only if the portal has none recorded for the patient
        ov.setdefault("_batch_height", val("height"))
        ov.setdefault("_batch_weight", val("weight"))
        for k, v in vals.items():
            if v not in (None, "") and k not in ov:
                ov[k] = str(v)

    def run_exam(self):
        done, failed = [], []
        limit = int(self.cfg.get("max_patients") or 0) or 10**9
        search_id = (self.cfg.get("search_id") or "").strip()
        self.open_pending_list("NCD Screening", "button.dropdown-toggle:visible")
        self.pg.wait_for_timeout(3000)  # let the list finish rendering
        if search_id:
            self.search_list(search_id)
        if self.overrides:   # only your chosen patients -> load just until they show
            self.load_all_rows(want=list(self.overrides))
        eligible = dict(self.screening_rows())
        total = self.pg.evaluate("()=>[...document.querySelectorAll('tbody tr')].filter(r=>r.offsetParent&&r.querySelector('button.dropdown-toggle')).length")
        self.log(f"NCD Screening list: {total} patient(s) shown, {len(eligible)} can be examined "
                 f"(the rest have a greyed-out Examine button = already examined).")
        if not eligible and not self.overrides and not search_id:
            self.log("None of the first patients is waiting - scrolling down the list for more...")
        elif not eligible:
            self.log("Nothing to do: no matching patient in this account's NCD Screening list is waiting for examination.")
        def lazy_candidates():
            # no CSV: work through the list as it loads (10 more patients appear each time we scroll), instead of
            # loading all ~600 first. Stops as soon as Max patients is reached.
            seen = set()
            scrolls = 0
            cnt_js = "()=>[...document.querySelectorAll('tbody tr')].filter(r=>r.offsetParent&&r.querySelector('button.dropdown-toggle')).length"
            while not self.stop.is_set():
                fresh = [r for r in self.screening_rows() if r[0] not in seen]
                if fresh:
                    seen.add(fresh[0][0])
                    eligible[fresh[0][0]] = fresh[0][1]
                    yield fresh[0][0]
                    continue
                if not self.scroll_more():
                    if not seen and not self.stop.is_set():
                        n = self.pg.evaluate(cnt_js)
                        self.log(f"Reached end of list ({n} patients) - no patients waiting for examination.")
                    return
                scrolls += 1
                if scrolls % 5 == 0:
                    n = self.pg.evaluate(cnt_js)
                    self.log(f"  Scanned {n} patients so far, still looking for waiting patients...")

        for eid in (list(self.overrides) or lazy_candidates()):
            if len(done) >= limit or self.stop.is_set():
                break
            if eid not in eligible:
                self.log(f"{eid}: not in the NCD Screening list (or already examined) - skipped.")
                self.rec(eid, "", "Skipped", "", "Not available for examination", task_type="NCD Screening")
                continue
            name = eligible[eid]
            label = f"{name} ({eid})"
            self.log(f"Opening examination form: {label}")
            tab, bmi, answers = None, "", {}
            try:
                self.apply_batch(eid)
                self._avail = None
                problems = self.check_clinical(eid)
                if problems:
                    raise RuntimeError("; ".join(problems))
                tab = self.open_exam_tab(eid)
                if self.dry_run:
                    bmi, answers = self.dry_exam(tab, eid)
                    shot = BASE / f"dryrun_exam_{eid}.png"
                    tab.screenshot(path=str(shot))
                    self.log(f"  DRY RUN - not saved. Screenshot: {shot.name}")
                    self.rec(eid, name, "Dry run", bmi, "Examination filled, not saved", answers, task_type="NCD Screening")
                    done.append(eid)
                    continue
                action = "submit"
                if self.cfg.get("review_before_submit") and self.confirm:
                    action = self.confirm(label)
                if action == "stop":
                    self.log("Stopped by user.")
                    break
                if action == "skip":
                    self.log("  Skipped (not saved).")
                    self.rec(eid, name, "Skipped", "", "Skipped at review", task_type="NCD Screening")
                    continue
                ok, msg, answers, bmi = self.drive_exam(tab, eid)
                if ok:
                    self.log(f"  Done. {msg}")
                    self.rec(eid, name, "Submitted", bmi, msg, answers, task_type="NCD Screening")
                    done.append(eid)
                else:
                    self.log(f"  Not completed: {msg}")
                    self.rec(eid, name, "Failed", bmi, msg, answers, task_type="NCD Screening")
                    failed.append(eid)
            except Exception as e:
                self.log(f"  ERROR for {label}: {e}")
                self.rec(eid, name, "Error", bmi, str(e).splitlines()[0][:200], answers, task_type="NCD Screening")
                failed.append(eid)
                self._cooldown(extra=5)
            else:
                if len(done) < limit and not self.stop.is_set():
                    self._cooldown()
            finally:
                if tab:
                    try:
                        tab.close()
                    except Exception:
                        pass
        self.log(f"Finished. Saved/filled: {len(done)}, failed: {len(failed)}.")
        return done, failed

    # ---- main loop --------------------------------------------------------
    def run_cbac(self):
        done, failed = [], []
        skip = set()
        limit = int(self.cfg.get("max_patients") or 0) or 10**9
        search_id = (self.cfg.get("search_id") or "").strip()
        targets = list(self.overrides) if self.overrides else None
        while len(done) < limit and not self.stop.is_set():
            self.open_pending_list()
            if search_id:
                self.search_list(search_id)
            rows = [r for r in self.pending_rows() if r[0] not in skip]
            if targets is not None:
                rows = [r for r in rows if r[0] in targets and r[0] not in done]
            if not rows:
                self.log("No more matching pending patients.")
                break
            eid, name = rows[0]
            label = f"{name} ({eid})"
            self.log(f"Opening form: {label}")
            score, answers = "", {}
            try:
                self.click_fill(eid)
                score, answers = self.fill_form(eid)
                self.log(f"  Filled. CBAC score on form = {score}")
                if self.dry_run:
                    shot = BASE / f"dryrun_{eid}.png"
                    self.pg.screenshot(path=str(shot), full_page=True)
                    self.log(f"  DRY RUN - not submitted. Screenshot: {shot.name}")
                    self.rec(eid, name, "Dry run", score, "Filled, not submitted", answers, task_type="CBAC")
                    skip.add(eid)
                    done.append(eid)
                    continue
                action = "submit"
                if self.cfg.get("review_before_submit") and self.confirm:
                    action = self.confirm(label)
                if action == "stop":
                    self.log("Stopped by user.")
                    break
                if action == "skip":
                    self.log("  Skipped (not submitted).")
                    self.rec(eid, name, "Skipped", score, "Skipped at review", answers, task_type="CBAC")
                    skip.add(eid)
                    continue
                if self.submit(eid):
                    self.log("  Submitted OK.")
                    self.rec(eid, name, "Submitted", score, "", answers, task_type="CBAC")
                    done.append(eid)
                else:
                    self.log("  Submit did not complete (validation error?). Skipping.")
                    self.rec(eid, name, "Failed", score, "Submit did not complete", answers, task_type="CBAC")
                    failed.append(eid)
                    skip.add(eid)
            except Exception as e:  # keep going with the next patient
                self.log(f"  ERROR for {label}: {e}")
                self.rec(eid, name, "Error", score, str(e).splitlines()[0][:200], answers, task_type="CBAC")
                failed.append(eid)
                skip.add(eid)
                self._cooldown(extra=5)
                continue
            if len(done) < limit and not self.stop.is_set():
                self._cooldown()
        self.log(f"CBAC finished. Submitted/filled: {len(done)}, failed: {len(failed)}.")
        return done, failed

    def run_esanjeevani(self):
        done, failed = [], []
        limit = int(self.cfg.get("max_patients") or 0) or 10**9
        rows = list(self.overrides.values()) if self.overrides else [dict(esanjeevani.DEFAULTS)]
        esanjeevani.login(self.pg, self.cfg["username"], self.cfg["password"], self.log)
        for idx, row in enumerate(rows[:limit], 1):
            if self.stop.is_set():
                break
            name = (row.get("first_name") or row.get("firstName") or esanjeevani.DEFAULTS["first_name"]).strip()
            eid = (row.get("ekavach_id") or f"ESJ-{idx}").strip()
            self.log(f"eSanjeevani [{idx}]: adding patient {name}...")
            try:
                esanjeevani.open_add_patient_form(self.pg)
                v = esanjeevani.fill_patient_details(self.pg, row)
                if self.dry_run:
                    shot = BASE / f"dryrun_esanjeevani_{name}.png"
                    self.pg.screenshot(path=str(shot), full_page=True)
                    self.log(f"  DRY RUN - not saved. Screenshot: {shot.name}")
                    self.rec(eid, name, "Dry run", v["complaint"], "Add Patient filled, not saved", v, task_type="eSanjeevani")
                    done.append(eid)
                else:
                    esanjeevani.fill_case_and_save_draft(self.pg, v, self.log)
                    self.rec(eid, name, "Submitted", v["complaint"], f"Draft saved ({v['speciality']})", v, task_type="eSanjeevani")
                    done.append(eid)
            except Exception as e:
                self.log(f"  ERROR for {name}: {e}")
                self.rec(eid, name, "Error", "", str(e).splitlines()[0][:200], task_type="eSanjeevani")
                failed.append(eid)
                self._cooldown(extra=5)
                continue
            if idx < min(len(rows), limit) and not self.stop.is_set():
                self._cooldown()
        self.log(f"eSanjeevani finished. Saved/filled: {len(done)}, failed: {len(failed)}.")
        return done, failed

    def run(self):
        ok, msg, _ = licensing.status()
        if not ok:
            raise RuntimeError(f"{msg} Open the License window and enter a valid key.")
        done, failed = [], []
        with sync_playwright() as p:
            browser = None
            want = self.cfg.get("browser", "auto")
            order = ("chrome", "msedge") if want not in ("chrome", "msedge") else (want,)
            for ch in order:
                try:
                    browser = p.chromium.launch(channel=ch, headless=self.cfg.get("headless", False))
                    self.log(f"Using browser: {BROWSER_NAMES[ch]}")
                    break
                except Exception:
                    continue
            if browser is None:
                if want in ("chrome", "msedge"):
                    raise RuntimeError(f"{BROWSER_NAMES[want]} could not be started - is it installed? "
                                       f"Pick another browser (or 'Automatic') in the Browser box.")
                raise RuntimeError("Neither Google Chrome nor Microsoft Edge could be started.")
            self.pg = browser.new_page(viewport={"width": 1600, "height": 900})
            self.pg.set_default_timeout(90000)
            try:
                task = self.cfg.get("task", "cbac")
                if task == "esanjeevani":
                    return self.run_esanjeevani()
                self.login()
                if task == "exam":
                    return self.run_exam()
                if task == "full":
                    d1, f1 = self.run_cbac()
                    d2, f2 = ([], []) if self.stop.is_set() else self.run_exam()
                    return d1 + d2, f1 + f2
                return self.run_cbac()
            except PWTimeout:
                raise RuntimeError("The eKavach portal is responding very slowly - a page did not load within the "
                                   "waiting time (up to 90 s). Nothing was lost; please try again in a few minutes.")
            finally:
                self.export_run_excel()
                browser.close()


# ---------------------------------------------------------------------------
def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    cfg = load_config()
    root = tk.Tk()
    root.title(f"eKavach CBAC Auto-Filler  v{licensing.APP_VERSION}")
    root.geometry("720x560")

    frm = ttk.Frame(root, padding=10)
    frm.pack(fill="both", expand=True)

    def row(label, widget, r):
        ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=3)
        widget.grid(row=r, column=1, sticky="ew", pady=3, padx=6)

    last = vault.last_user()
    user_v, pw_v = tk.StringVar(value=last), tk.StringVar(value=vault.get_password(last) if last else "")
    remember_v = tk.BooleanVar(value=True)
    max_v = tk.StringVar(value=str(cfg["max_patients"]))
    review_v = tk.BooleanVar(value=cfg["review_before_submit"])
    dry_v = tk.BooleanVar(value=False)
    csv_v = tk.StringVar()

    acct_row = ttk.Frame(frm)
    user_cb = ttk.Combobox(acct_row, textvariable=user_v, values=vault.usernames())
    user_cb.pack(side="left", fill="x", expand=True)

    def on_pick(*_):
        pw_v.set(vault.get_password(user_v.get()))

    def del_account():
        u = user_v.get().strip()
        if u in vault.usernames() and messagebox.askyesno("Delete", f"Delete saved login '{u}'?"):
            vault.delete(u)
            user_cb.config(values=vault.usernames())
            user_v.set("")
            pw_v.set("")

    user_cb.bind("<<ComboboxSelected>>", on_pick)
    user_cb.bind("<FocusOut>", on_pick)
    ttk.Button(acct_row, text="Delete saved", command=del_account).pack(side="left", padx=4)
    row("Username (saved logins)", acct_row, 0)
    pw_row = ttk.Frame(frm)
    pw_e = ttk.Entry(pw_row, textvariable=pw_v, show="*")
    pw_e.pack(side="left", fill="x", expand=True)
    ttk.Checkbutton(pw_row, text="Remember (encrypted)", variable=remember_v).pack(side="left", padx=6)
    row("Password", pw_row, 1)
    infra_v = tk.StringVar(value=cfg.get("health_infra", ""))
    ir = ttk.Frame(frm)
    ttk.Entry(ir, textvariable=infra_v).pack(side="left", fill="x", expand=True)
    ttk.Label(ir, text="   Browser:").pack(side="left")
    saved_b = next((k for k, v in BROWSER_CHOICES.items() if v == cfg.get("browser", "auto")), list(BROWSER_CHOICES)[0])
    browser_v = tk.StringVar(value=saved_b)
    ttk.Combobox(ir, textvariable=browser_v, values=list(BROWSER_CHOICES), state="readonly", width=26).pack(side="left", padx=4)
    row("Health infrastructure name", ir, 2)
    task_v = tk.StringVar(value=TASKS[0])
    cool_v = tk.StringVar(value=str(cfg.get("cooldown_sec", 3)))
    mt = ttk.Frame(frm)
    ttk.Entry(mt, textvariable=max_v, width=6).pack(side="left")
    ttk.Label(mt, text="  Cooldown (s):").pack(side="left")
    ttk.Entry(mt, textvariable=cool_v, width=5).pack(side="left", padx=2)
    ttk.Label(mt, text="  Task:").pack(side="left")
    task_cb = ttk.Combobox(mt, textvariable=task_v, values=TASKS, state="readonly", width=44)
    task_cb.pack(side="left", padx=4)

    def on_task_pick(*_):
        esj_user = load_config().get("esanjeevani_user", "")
        if task_v.get() == TASKS[3]:
            if esj_user:
                user_v.set(esj_user)
                pw_v.set(vault.get_password(esj_user))
            else:
                user_v.set("")
                pw_v.set("")      # type the eSanjeevani login once; it is remembered
        elif esj_user and user_v.get().strip() == esj_user:
            others = [x for x in vault.usernames() if x != esj_user]
            if others:
                user_v.set(others[0])
                pw_v.set(vault.get_password(others[0]))

    task_cb.bind("<<ComboboxSelected>>", on_task_pick)
    row("Max patients (0 = all)", mt, 3)
    csv_row = ttk.Frame(frm)
    ttk.Entry(csv_row, textvariable=csv_v).pack(side="left", fill="x", expand=True)
    ttk.Button(csv_row, text="Browse…", command=lambda: csv_v.set(
        filedialog.askopenfilename(filetypes=[("CSV", "*.csv")]) or csv_v.get())).pack(side="left", padx=4)
    row("Patient answers CSV (optional)", csv_row, 4)
    search_v = tk.StringVar(value=cfg.get("search_id", ""))
    sr_row = ttk.Frame(frm)
    ttk.Entry(sr_row, textvariable=search_v).pack(side="left", fill="x", expand=True)
    ttk.Label(sr_row, text="  (e.g. A330048463N or FM/2023/...)", foreground="#555").pack(side="left")
    row("Search Ekavach / Family ID", sr_row, 5)
    chk_row = ttk.Frame(frm)
    ttk.Checkbutton(chk_row, text="Pause to review before submitting", variable=review_v).pack(side="left")
    ttk.Checkbutton(chk_row, text="Dry run (fill + screenshot, never submit)", variable=dry_v).pack(side="left", padx=14)
    chk_row.grid(row=6, column=1, sticky="w")
    frm.columnconfigure(1, weight=1)

    logbox = scrolledtext.ScrolledText(frm, height=18, state="disabled")
    logbox.grid(row=8, column=0, columnspan=2, sticky="nsew", pady=8)
    frm.rowconfigure(8, weight=1)

    def log(msg):
        def _w():
            logbox.configure(state="normal")
            logbox.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
            logbox.see("end")
            logbox.configure(state="disabled")
        root.after(0, _w)

    lic_lbl = ttk.Label(frm)
    lic_lbl.grid(row=9, column=0, columnspan=2, sticky="w")

    def refresh_license():
        ok, msg, _ = licensing.status()
        lic_lbl.config(text=f"License: {msg}   |   Installed in: {licensing.install_dir()}",
                       foreground="#1a7f37" if ok else "#c62828")
        start_btn.config(state="normal" if ok else "disabled")
        return ok

    def license_window():
        w = tk.Toplevel(root)
        w.title("License & About")
        w.geometry("640x420")
        w.transient(root)
        f = ttk.Frame(w, padding=12)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=f"eKavach CBAC Auto-Filler  v{licensing.APP_VERSION}",
                  font=("Segoe UI", 11, "bold")).pack(anchor="w")

        def info(label, value, folder=None):
            r = ttk.Frame(f)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=label, width=16).pack(side="left")
            e = ttk.Entry(r)
            e.insert(0, str(value))
            e.config(state="readonly")
            e.pack(side="left", fill="x", expand=True)
            if folder:
                ttk.Button(r, text="Open", command=lambda: os.startfile(folder)).pack(side="left", padx=4)
            else:
                ttk.Button(r, text="Copy", command=lambda: (root.clipboard_clear(),
                           root.clipboard_append(str(value)))).pack(side="left", padx=4)

        info("Install folder", licensing.install_dir(), licensing.install_dir())
        info("Data folder", licensing.user_dir(), licensing.user_dir())
        info("Machine ID", licensing.machine_id())
        status_l = ttk.Label(f, wraplength=600)
        status_l.pack(anchor="w", pady=8)
        ttk.Label(f, text="Paste licence key:").pack(anchor="w")
        key_t = tk.Text(f, height=6, wrap="char")
        key_t.pack(fill="x")

        def show():
            ok, msg, _ = licensing.status()
            status_l.config(text=f"Status: {msg}", foreground="#1a7f37" if ok else "#c62828")

        def do_activate():
            ok, msg = licensing.activate(key_t.get("1.0", "end"))
            if not ok:
                messagebox.showerror("Activation failed", msg, parent=w)
            show()
            refresh_license()

        ttk.Button(f, text="Activate", command=do_activate).pack(anchor="w", pady=6)
        ttk.Label(f, text="To buy/renew a licence, send your Machine ID to the vendor.",
                  foreground="#666").pack(anchor="w")
        show()

    def admin_window():
        from tkinter import simpledialog
        if not history.pin_is_set():
            pin = simpledialog.askstring("Admin", "First use: create an admin PIN (4+ characters):",
                                         show="*", parent=root)
            if not pin or len(pin) < 4:
                return
            history.set_pin(pin)
        else:
            pin = simpledialog.askstring("Admin", "Enter admin PIN:", show="*", parent=root)
            if pin is None:
                return
            if not history.check_pin(pin):
                return messagebox.showerror("Admin", "Wrong PIN.")
        w = tk.Toplevel(root)
        w.title("Admin - submission history")
        w.geometry("1100x560")
        top = ttk.Frame(w, padding=8)
        top.pack(fill="x")
        stat_v, find_v = tk.StringVar(value="All"), tk.StringVar()
        ttk.Label(top, text="Status:").pack(side="left")
        ttk.Combobox(top, textvariable=stat_v, width=11, state="readonly",
                     values=["All", "Submitted", "Failed", "Error", "Skipped", "Dry run"]).pack(side="left", padx=4)
        ttk.Label(top, text="Search:").pack(side="left", padx=(10, 0))
        ttk.Entry(top, textvariable=find_v, width=24).pack(side="left", padx=4)
        sum_l = ttk.Label(top)
        sum_l.pack(side="right")
        cols = ("Time", "Ekavach ID", "Patient", "Status", "Score", "Portal user", "Details")
        tree = ttk.Treeview(w, columns=cols, show="headings")
        for c_, wd in zip(cols, (140, 120, 170, 85, 55, 120, 380)):
            tree.heading(c_, text=c_)
            tree.column(c_, width=wd, anchor="w")
        sb = ttk.Scrollbar(w, command=tree.yview)
        tree.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True, padx=8)
        data = {}

        def refresh(*_):
            tree.delete(*tree.get_children())
            data.clear()
            for r in history.rows(stat_v.get(), find_v.get().strip()):
                iid = tree.insert("", "end", values=(r[1], r[3], r[4], r[5], r[6], r[2], r[7]))
                data[iid] = r
            s_ = history.summary()
            sum_l.config(text="   ".join(f"{k}: {v}" for k, v in s_.items()) or "No entries yet")

        def show_answers(_=None):
            sel = tree.selection()
            if not sel:
                return
            r = data[sel[0]]
            a = json.loads(r[8] or "{}")
            d = tk.Toplevel(w)
            d.title(f"Answers - {r[4]} ({r[3]})")
            t = scrolledtext.ScrolledText(d, width=60, height=30)
            t.pack(fill="both", expand=True)
            t.insert("end", f"{r[1]}  |  {r[5]}  |  score {r[6]}\n\n" +
                     "\n".join(f"{k:32} {v}" for k, v in a.items()))
            t.config(state="disabled")

        def export():
            f = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                             initialfile="ekavach_history.csv", parent=w)
            if f:
                history.export_csv(f)
                messagebox.showinfo("Export", f"Saved to {f}", parent=w)

        def clear_all():
            if messagebox.askyesno("Clear", "Permanently delete ALL history?", parent=w):
                history.clear()
                refresh()

        tree.bind("<Double-1>", show_answers)
        stat_v.trace_add("write", refresh)
        find_v.trace_add("write", refresh)
        bar = ttk.Frame(w, padding=8)
        bar.pack(fill="x")
        for t_, cmd in (("Refresh", refresh), ("View answers", show_answers),
                        ("Export CSV", export), ("Clear history", clear_all)):
            ttk.Button(bar, text=t_, command=cmd).pack(side="left", padx=4)
        ttk.Label(bar, text="Double-click a row to see the answers that were entered.",
                  foreground="#666").pack(side="left", padx=10)
        refresh()

    def do_update(m):
        mandatory = bool(m.get("mandatory"))
        msg = (f"Version {m['version']} is available (you have {licensing.APP_VERSION}).\n\n"
               f"{m.get('notes', '')}\n\n")
        if mandatory:
            messagebox.showinfo("Update required", msg + "This update is required and will install now.")
            go = True
        else:
            go = messagebox.askyesno("Update available", msg + "Install now? The app will close and restart.")
        if not go:
            return
        log(f"Downloading update {m['version']}…")

        def _dl():
            try:
                last = [-10]

                def prog(pct):
                    if pct >= last[0] + 10:
                        last[0] = pct
                        log(f"  download {pct}%")

                path = updater.download(m, prog)
                log("Update verified. Installing and restarting…")
                updater.apply(path)
                root.after(1500, root.destroy)
            except Exception as e:
                log(f"Update failed: {e}")
                if mandatory:
                    root.after(0, lambda: start_btn.config(state="disabled"))
                    log("This update is mandatory - Start is disabled until it installs.")

        threading.Thread(target=_dl, daemon=True).start()

    def check_updates(manual=False):
        if manual and str(stop_btn["state"]) == "normal":
            return messagebox.showinfo("Updates", "Stop the current run before updating.")

        def _chk():
            try:
                m = updater.check(load_config())
                if m:
                    root.after(0, lambda: do_update(m))
                elif manual:
                    log(f"You are on the latest version ({licensing.APP_VERSION}).")
            except Exception as e:
                if manual:
                    log(f"Update check failed: {e}")

        threading.Thread(target=_chk, daemon=True).start()

    def batch_window():
        w = tk.Toplevel(root)
        w.title("Batch readings (Task 2)")
        w.transient(root)
        f = ttk.Frame(w, padding=12)
        f.pack(fill="both", expand=True)
        b = load_config().get("batch") or {}
        ttk.Label(f, wraplength=430, text="Normal default values are used automatically in Task 2 when no CSV is "
                  "provided. Tick 'Use these batch readings in Task 2' below if you want to override those defaults "
                  "with custom values. Height/weight are used only for patients whose portal shows N.A.").grid(row=0, column=0, columnspan=2, sticky="w")
        v = {k: tk.StringVar(value=b.get(k) or NORMAL_EXAM_DEFAULTS[k]) for k in
             ("fasting", "pp", "random", "sys", "dia", "hr", "height", "weight")}
        labels = (("fasting", "Fasting blood sugar"), ("pp", "Post-prandial sugar"), ("random", "Random sugar"),
                  ("sys", "Systolic BP"), ("dia", "Diastolic BP"), ("hr", "Heart rate"),
                  ("height", "Height cm (only if portal has none)"), ("weight", "Weight kg (only if portal has none)"))
        for i, (k, lab) in enumerate(labels, start=1):
            ttk.Label(f, text=lab).grid(row=i, column=0, sticky="w", pady=2)
            ttk.Entry(f, textvariable=v[k], width=12).grid(row=i, column=1, sticky="w")
        gd = tk.StringVar(value=b.get("glucoseDone", "no"))
        ttk.Label(f, text="'Blood glucose test done?' answer").grid(row=9, column=0, sticky="w", pady=2)
        ttk.Combobox(f, textvariable=gd, values=["yes", "no"], state="readonly", width=9).grid(row=9, column=1, sticky="w")
        ttk.Label(f, text="The sugar values above are always entered (the portal requires Random even when the "
                  "answer is No). Oral: no issues, mouth opening not ticked. Breast/Cervical: all No / nothing ticked. "
                  "COPD: cough No, 'Dyspnoea only with strenuous exercise'. All statuses 'No Abnormality Detected'. "
                  "HbA1c left empty.", wraplength=430, foreground="#555").grid(row=10, column=0, columnspan=2, sticky="w", pady=6)
        en = tk.BooleanVar(value=b.get("enabled", False))
        ttk.Checkbutton(f, text="Use these batch readings in Task 2", variable=en).grid(row=11, column=0, columnspan=2, sticky="w")

        def save():
            def num(x, lo, hi):
                return x.replace(".", "", 1).isdigit() and lo <= float(x) <= hi
            if en.get() and not all(num(v[k].get().strip(), 20, 800) for k in ("fasting", "pp", "random")):
                return messagebox.showerror("Batch readings", "Fasting, post-prandial and random must be numbers (20-800).", parent=w)
            hw = [v["height"].get().strip(), v["weight"].get().strip()]
            if any(hw) and not (num(hw[0], 60, 250) and num(hw[1], 10, 150)):
                return messagebox.showerror("Batch readings", "Height must be 60-250 cm and weight 10-150 kg (or leave both empty).", parent=w)
            c = load_config()
            c["batch"] = {"enabled": en.get(), "attested": True, "glucoseDone": gd.get(), "copd": "0",
                          **{k: v[k].get().strip() for k in v}}
            save_config(c)
            w.destroy()
            log("Batch readings saved" + (" and ENABLED for Task 2." if en.get() else " (disabled)."))

        ttk.Button(f, text="Save", command=save).grid(row=12, column=0, pady=10, sticky="w")

    stop_evt = threading.Event()
    decision = {"v": None}
    decision_evt = threading.Event()

    btns = ttk.Frame(frm)
    btns.grid(row=7, column=0, columnspan=2, sticky="ew")
    start_btn = ttk.Button(btns, text="Start")
    stop_btn = ttk.Button(btns, text="Stop", state="disabled")
    ok_btn = ttk.Button(btns, text="Submit this form", state="disabled")
    skip_btn = ttk.Button(btns, text="Skip", state="disabled")
    def open_reports_folder():
        d = BASE / "reports"
        d.mkdir(parents=True, exist_ok=True)
        os.startfile(str(d))

    lic_btn = ttk.Button(btns, text="License / About", command=lambda: license_window())
    admin_btn = ttk.Button(btns, text="Admin", command=admin_window)
    reports_btn = ttk.Button(btns, text="Reports", command=open_reports_folder)
    upd_btn = ttk.Button(btns, text="Check for updates", command=lambda: check_updates(True))
    batch_btn = ttk.Button(btns, text="Batch readings", command=batch_window)
    for b in (start_btn, ok_btn, skip_btn, stop_btn, batch_btn, reports_btn, lic_btn, admin_btn, upd_btn):
        b.pack(side="left", padx=4)

    def decide(v):
        decision["v"] = v
        ok_btn.config(state="disabled")
        skip_btn.config(state="disabled")
        decision_evt.set()

    ok_btn.config(command=lambda: decide("submit"))
    skip_btn.config(command=lambda: decide("skip"))

    def confirm(label):
        decision_evt.clear()
        root.after(0, lambda: (ok_btn.config(state="normal"), skip_btn.config(state="normal")))
        log(f"  >> Check the browser window for {label}, then press 'Submit this form' or 'Skip'.")
        while not decision_evt.wait(0.3):
            if stop_evt.is_set():
                return "stop"
        return decision["v"]

    def worker(c, overrides):
        try:
            Runner(c, log, overrides, dry_run=dry_v.get(), confirm=confirm, stop=stop_evt).run()
        except Exception as e:
            log(f"FATAL: {e}")
        finally:
            root.after(0, lambda: (start_btn.config(state="normal"), stop_btn.config(state="disabled")))

    def start():
        c = load_config()
        c.update(username=user_v.get().strip(), password=pw_v.get(), health_infra=infra_v.get().strip(),
                 search_id=search_v.get().strip(),
                 review_before_submit=review_v.get(), browser=BROWSER_CHOICES.get(browser_v.get(), "auto"))
        try:
            c["max_patients"] = int(max_v.get() or 0)
        except ValueError:
            return messagebox.showerror("Error", "Max patients must be a number")
        try:
            c["cooldown_sec"] = max(0.0, float(cool_v.get() or 0))
        except ValueError:
            return messagebox.showerror("Error", "Cooldown (s) must be a number")
        if not c["username"] or not c["password"]:
            return messagebox.showerror("Error", "Enter username and password")
        if task_v.get() == TASKS[3]:
            c["esanjeevani_user"] = c["username"]      # remember which saved login is eSanjeevani
        save_config({**c, "password": ""})   # never store the password in config.json
        if remember_v.get():
            vault.save(c["username"], c["password"])
            user_cb.config(values=vault.usernames())
        overrides = load_overrides(csv_v.get()) if csv_v.get() else None
        c["task"] = ("esanjeevani" if task_v.get() == TASKS[3]
                     else ("full" if task_v.get() == TASKS[2]
                           else ("exam" if task_v.get() == TASKS[1] else "cbac")))
        stop_evt.clear()
        start_btn.config(state="disabled")
        stop_btn.config(state="normal")
        threading.Thread(target=worker, args=(c, overrides), daemon=True).start()

    start_btn.config(command=start)
    stop_btn.config(command=lambda: (stop_evt.set(), log("Stopping after current step…")))
    if not refresh_license():
        root.after(300, license_window)
    root.after(2000, check_updates)   # silent background check at launch
    root.mainloop()


def run_cli(args):
    for stream in (sys.stdout, sys.stderr):      # patient names can be in Hindi etc.
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    cfg = load_config()
    if args.user:
        cfg["username"] = args.user
    if args.password:
        cfg["password"] = args.password
    elif cfg["username"] and not cfg["password"]:
        cfg["password"] = vault.get_password(cfg["username"])
    if args.task == "esanjeevani" and not args.user:
        # eSanjeevani is a different account from eKavach (same as picking the task in the window)
        cfg["username"] = cfg.get("esanjeevani_user", "")
        cfg["password"] = vault.get_password(cfg["username"]) if cfg["username"] else ""
        if not cfg["password"]:
            raise SystemExit("No saved eSanjeevani login. Use the window once, or pass --user and --password.")
    cfg["task"] = args.task
    if getattr(args, "search_id", None):
        cfg["search_id"] = args.search_id
    if getattr(args, "cooldown", None) is not None:
        cfg["cooldown_sec"] = max(0.0, args.cooldown)
    if getattr(args, "browser", None):
        cfg["browser"] = args.browser
    cfg["max_patients"] = args.max
    cfg["headless"] = args.headless
    cfg["review_before_submit"] = False
    ov = load_overrides(args.csv) if args.csv else None
    Runner(cfg, print, ov, dry_run=args.dry_run).run()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--cli", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--max", type=int, default=1)
    ap.add_argument("--csv")
    ap.add_argument("--task", choices=["cbac", "exam", "full", "esanjeevani"], default="cbac")
    ap.add_argument("--search-id")
    ap.add_argument("--cooldown", type=float)
    ap.add_argument("--user")
    ap.add_argument("--password")
    ap.add_argument("--browser", choices=["auto", "chrome", "msedge"])
    a = ap.parse_args()
    run_cli(a) if a.cli else run_gui()
