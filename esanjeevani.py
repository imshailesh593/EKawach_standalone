"""eSanjeevani CHO/Doctor automation (Add Patient without ABHA + Save Consultation as Draft)."""
from pathlib import Path
import re
import time

ESANJEEVANI_URL = "https://esanjeevani.mohfw.gov.in/#/user/login"
# The eSanjeevani login is never stored in this code. It is saved in the Windows vault
# (vault.py) and the app remembers which saved account it is ("esanjeevani_user" in config.json).

DEFAULTS = {
    "first_name": "Vishal",
    "middle_name": "",
    "last_name": "",
    "age": "51",
    "gender": "Male",
    "mobile": "",
    "address": "Sanwali",
    "state": "Uttar Pradesh",
    "district": "Bulandshahr",
    "city": "Sikandrabad",
    "postal_code": "203205",
    "complaint": "Joint pain",
    "query": "Joint pain",
    "speciality": "General Medicine",
}


def _pick_mat_select(pg, fc_name, text):
    """Open an Angular Material <mat-select formcontrolname=...> and pick an option by exact/partial text."""
    sel = pg.locator(f"mat-select[formcontrolname='{fc_name}']").first
    sel.scroll_into_view_if_needed()
    sel.click()
    pg.wait_for_timeout(600)
    opt = pg.locator(".cdk-overlay-pane mat-option", has_text=text).first
    if not opt.count():
        # fallback to case-insensitive exact text match
        opt = pg.locator(f".cdk-overlay-pane mat-option:has-text('{text}')").first
    opt.scroll_into_view_if_needed()
    opt.click()
    pg.wait_for_timeout(600)


def login(pg, username, password, log):
    username = (username or "").strip()
    if not username or not password:
        raise RuntimeError("Enter the eSanjeevani username and password first.")
    for attempt in range(3):
        try:
            pg.goto(ESANJEEVANI_URL, wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(2500)
            cho = pg.locator("button:has-text('CHO/Doctor')")
            if cho.count():
                cho.first.click()
                pg.wait_for_timeout(600)
            pw_tab = pg.locator("button:has-text('Password')")
            if pw_tab.count():
                pw_tab.first.click()
                pg.wait_for_timeout(600)
            pg.locator("input[formcontrolname='username']").first.fill(username)
            pg.locator("input[formcontrolname='password']").first.fill(password)
            pg.locator("button:has-text('Login')").first.click()
            # The portal is a single-page app: the address changes without a page "load" event,
            # so wait on the address itself rather than on navigation.
            # (Page scripts are blocked by the portal's security policy, so poll pg.url.)
            for _ in range(120):
                if "/user/dashboard" in pg.url:
                    break
                pg.wait_for_timeout(500)
            else:
                shown = pg.locator("mat-error, .mat-mdc-snack-bar-label, .toast-message, .error").all_inner_texts()
                raise RuntimeError("the dashboard did not open" + (f" ({'; '.join(t.strip() for t in shown if t.strip())[:150]})" if shown else ""))
            pg.wait_for_timeout(1500)
            log("Logged in to eSanjeevani.")
            return
        except Exception as e:
            if attempt == 2:
                raise RuntimeError(f"eSanjeevani login failed: {e}")
            log("  eSanjeevani login slow - retrying...")


def open_add_patient_form(pg):
    pg.get_by_text("Patients", exact=True).first.click()
    pg.wait_for_timeout(600)
    pg.get_by_text("Add Patient", exact=True).first.click()
    pg.wait_for_timeout(1500)

    pg.locator("text=Create Now").first.click()
    pg.wait_for_timeout(1200)
    pg.locator("text=I don't have a Mobile Number or an Aadhaar Number at the Moment").first.click()
    pg.wait_for_timeout(1200)

    pg.locator("input[type=radio]").first.evaluate("e => e.click()")
    pg.wait_for_timeout(300)
    pg.locator("button:has-text('Next')").first.click()
    pg.wait_for_timeout(1200)

    pg.locator("input[type=radio]").first.evaluate("e => e.click()")
    pg.wait_for_timeout(300)
    pg.locator("button:has-text('Next')").first.click()
    pg.wait_for_selector("input[formcontrolname='firstName']", timeout=30000)
    pg.wait_for_timeout(800)


def fill_patient_details(pg, row):
    v = {**DEFAULTS, **{k: str(val).strip() for k, val in row.items() if val not in (None, "")}}
    if "firstName" in row and row["firstName"]:
        v["first_name"] = str(row["firstName"]).strip()

    pg.locator("input[formcontrolname='firstName']").first.fill(v["first_name"])
    if v["middle_name"]:
        pg.locator("input[formcontrolname='middleName']").first.fill(v["middle_name"])
    if v["last_name"]:
        pg.locator("input[formcontrolname='lastName']").first.fill(v["last_name"])

    pg.locator("input[formcontrolname='age']").first.fill(v["age"])
    pg.locator("input[formcontrolname='age']").first.press("Tab")
    pg.wait_for_timeout(400)

    gender = v["gender"].title() if v["gender"].lower() in ("male", "female", "others") else "Male"
    pg.locator(f"button:has-text('{gender}')").first.click()

    if v["mobile"]:
        pg.locator("input[formcontrolname='mobileNumber']").first.fill(v["mobile"])

    pg.locator("input[formcontrolname='addressLine1']").first.fill(v["address"])
    _pick_mat_select(pg, "stateCode", v["state"])
    _pick_mat_select(pg, "districtCode", v["district"])
    _pick_mat_select(pg, "cityCode", v["city"])
    pg.locator("input[formcontrolname='postalCode']").first.fill(v["postal_code"])

    # Do you have any disabilities? -> No
    pg.locator("input[type=radio]").first.evaluate("e => e.click()")
    pg.wait_for_timeout(400)
    return v


# Answers for the questions asked after a complaint is chosen. The Chief Complaints step is a
# separate embedded app (an iframe), so it must be driven through its frame, and its chips are
# clicked by script because a step header of the outer page sits on top of them.
JOINT_PAIN_ANSWERS = ["Few Weeks", "Knee", "Both Knees"]


def _complaint_frame(pg):
    return pg.frame_locator("iframe[src*='cdssv2']")


def _chip(fr, text):
    return fr.locator("div.chips").filter(has_text=re.compile(rf"^\s*{re.escape(text)}\s*$")).first


def _press(fr, text):
    button = fr.get_by_text(text, exact=True)
    if button.count():
        button.first.evaluate("e => e.click()")
        return True
    return False


def answer_complaint(pg, complaint, log):
    """Choose the chief complaint and answer the follow-up questions the portal asks."""
    fr = _complaint_frame(pg)
    first = _chip(fr, complaint)
    try:
        first.wait_for(timeout=45000)
    except Exception:
        raise RuntimeError(f"'{complaint}' is not one of the complaint choices on the portal.")
    first.evaluate("e => e.click()")
    pg.wait_for_timeout(800)
    _press(fr, "Save & Next")
    preferred = JOINT_PAIN_ANSWERS if complaint.lower() == "joint pain" else []
    for _ in range(30):
        pg.wait_for_timeout(1800)
        chips = [c.strip() for c in fr.locator("div.chips").evaluate_all("l => l.map(e => e.innerText)")]
        if not chips:
            return
        pick = (next((c for c in preferred if c in chips), None)
                or next((c for c in chips if c.lower().startswith("not applicable")), None)
                or chips[0])
        _chip(fr, pick).evaluate("e => e.click()")
        pg.wait_for_timeout(1000)
        _press(fr, "Save & Next")
    raise RuntimeError("The complaint questions did not finish.")


def fill_case_and_save_draft(pg, v, log):
    pg.locator("button:has-text('Save and create case')").first.click()
    pg.wait_for_timeout(3000)
    fill_case(pg, v, log)


def _active_textarea(pg):
    """The text box that can be typed in. Boxes of collapsed steps are 'inert' and refuse input."""
    boxes = pg.locator("textarea")
    for i in range(boxes.count()):
        if boxes.nth(i).evaluate("e => !e.closest('[inert]')"):
            return boxes.nth(i)
    return None


def fill_case(pg, v, log):
    # Is it a follow-up consultation? -> No
    no_radio = pg.locator("mat-radio-button:has-text('No') input[type=radio], input[type=radio][value='No']")
    if no_radio.count():
        no_radio.first.evaluate("e => e.click()")
        pg.wait_for_timeout(600)

    # 1. Chief Complaints (questions are asked inside the embedded app)
    answer_complaint(pg, v.get("complaint") or "Joint pain", log)

    # 6. Query
    # the Query step is collapsed until its header is opened
    pg.locator("mat-step-header", has_text="Query").first.evaluate("e => e.click()")
    pg.wait_for_timeout(1200)
    q_box = _active_textarea(pg)
    if q_box is None:
        raise RuntimeError("The Query box was not found on the case page.")
    if True:
        q_box.scroll_into_view_if_needed()
        q_box.fill(v.get("query") or v.get("complaint") or "Joint pain")
        pg.wait_for_timeout(400)

    # Preferred Speciality
    spec = pg.locator("mat-form-field", has_text="Preferred Specialty").locator("mat-select").first
    if not spec.count():
        raise RuntimeError("The 'Preferred Specialty' box was not found on the case page.")
    spec.scroll_into_view_if_needed()
    spec.evaluate("e => (e.querySelector('.mat-mdc-select-trigger') || e).click()")
    pg.wait_for_timeout(1200)
    wanted = v.get("speciality") or "General Medicine"
    opt = pg.locator(".cdk-overlay-pane mat-option", has_text=wanted).first
    if not opt.count():
        raise RuntimeError(f"The speciality '{wanted}' is not offered on the portal.")
    opt.evaluate("e => e.click()")
    pg.wait_for_timeout(1500)      # the Hub and Doctors lists load after this

    # Save as draft
    pg.locator("button:has-text('Save as draft')").first.click()
    # Wait for the portal's answer: the button goes away when the draft is saved,
    # or a validation message appears when something required is missing.
    saved = False
    for _ in range(24):
        pg.wait_for_timeout(500)
        errors = [t.strip() for t in pg.locator("mat-error:visible").all_inner_texts() if t.strip()]
        if errors:
            raise RuntimeError("eSanjeevani did not accept the draft: " + "; ".join(errors)[:200])
        if not pg.locator("button:visible:has-text('Save as draft')").count():
            saved = True
            break
    if saved:
        log(f"  Saved eSanjeevani draft for {v['first_name']} ({v['age']} {v['gender']}).")
    else:
        log(f"  Clicked 'Save as draft' for {v['first_name']} but could not confirm it saved - "
            f"please check the patient in eSanjeevani.")
