# eKavach CBAC Auto-Filler

**A Windows app that takes the repetitive typing out of eKavach health screening forms.** It signs in to the portal, opens each pending patient, enters the answers you have given it, and keeps a record of every entry.

> **Accuracy is your responsibility.** The app types what it is given; it does not assess patients. Questions without a recorded answer use the defaults, which are mostly "No". Enter each patient's real answers and readings, and check them before submitting. This is an independent tool, not an official government product.

## What it does

- Fills CBAC forms from the Pending CBAC List.
- Takes different answers for each patient from a CSV file.
- Enters NCD examination readings.
- Adds patients and saves draft consultations on eSanjeevani.
- Has a review mode that stops before submitting.
- Keeps a local history of entries.
- Stores saved logins encrypted with Windows' own protection.
- Installs signed updates.

## Install

You need 64-bit Windows 10 or 11, with Google Chrome or Microsoft Edge.

1. Download the installer from [Releases](https://github.com/imshailesh593/EKawach_standalone/releases/latest).
2. Open **License / About**, copy your Machine ID and send it to the vendor for a licence key.
3. Enter your portal login, turn on the review option and set **Max patients** to 1.
4. Check that first patient in the portal before doing more.

## Run from source

```bash
pip install -r requirements.txt
python ekavach_filler.py
```

A trial run for one patient, without submitting:

```bash
python ekavach_filler.py --cli --dry-run --max 1
```

## Answers for each patient

Copy `patients_example.csv`, fill in one row per patient and load it in the app. Empty cells use the defaults, so fill in every answer you have. `exam_example.csv` shows the format for examination readings.

Patient files are sensitive. Keep them off shared drives, and never add them to this repository.

## More help

[DOCUMENTATION.md](DOCUMENTATION.md) covers every setting, licensing, updates, troubleshooting and security.

## Built with

Python, Playwright, SQLite, openpyxl and Inno Setup.

---

Built by [Maveric InfoTech](https://mavericinfotech.in).
