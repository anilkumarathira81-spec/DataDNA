import hashlib
import io
import math
import os
import re
import sqlite3
from datetime import datetime
from xml.sax.saxutils import escape

import streamlit as st
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datadna.db")

EDIT_SOFTWARE = ["photoshop", "lightroom", "gimp", "canva", "snapseed",
                 "picsart", "pixlr", "facetune", "paint", "editor"]


def clean(value):
    """Remove junk/padding characters from text values."""
    if isinstance(value, bytes):
        value = value.decode("latin-1", errors="ignore")
    if isinstance(value, str):
        return "".join(ch for ch in value if 32 <= ord(ch) < 127).strip()
    return value


def read_metadata(img):
    exif = img.getexif()
    meta, gps = {}, {}

    for k, v in exif.items():
        name = TAGS.get(k)
        if name and name not in ("ExifOffset", "GPSInfo"):
            meta[name] = v
    for k, v in exif.get_ifd(0x8769).items():
        name = TAGS.get(k)
        if name:
            meta[name] = v
    for k, v in exif.get_ifd(0x8825).items():
        gps[GPSTAGS.get(k, str(k))] = v

    # keep only readable values (hide raw bytes) and clean the text
    cleaned = {}
    for name, v in meta.items():
        if isinstance(v, bytes):
            continue
        cleaned[name] = clean(v)
    return cleaned, gps


def to_decimal(dms, ref):
    try:
        d, m, s = [float(x) for x in dms]
    except Exception:
        return None
    if any(math.isnan(x) for x in (d, m, s)):
        return None
    value = d + m / 60 + s / 3600
    if clean(ref) in ("S", "W"):
        value = -value
    return value


def get_location(gps):
    if "GPSLatitude" not in gps or "GPSLongitude" not in gps:
        return None
    lat = to_decimal(gps["GPSLatitude"], gps.get("GPSLatitudeRef", ""))
    lon = to_decimal(gps["GPSLongitude"], gps.get("GPSLongitudeRef", ""))
    if lat is None or lon is None:
        return None
    return lat, lon


def parse_date(text):
    try:
        return datetime.strptime(str(text), "%Y:%m:%d %H:%M:%S")
    except Exception:
        return None


def analyse(meta, filename):
    """Return (score, reasons). Rules give an indication, not proof."""
    score, reasons = 100, []

    if not meta:
        score -= 40
        reasons.append("No EXIF metadata found (screenshot, chat app copy, or metadata removed).")
    else:
        if not meta.get("Make") and not meta.get("Model"):
            score -= 15
            reasons.append("Camera make and model are missing.")
        if not meta.get("DateTimeOriginal"):
            score -= 15
            reasons.append("Original capture date is missing.")
        software = str(meta.get("Software", "")).lower()
        if any(word in software for word in EDIT_SOFTWARE):
            score -= 40
            reasons.append(f"Editing software found: {meta.get('Software')}.")
        original = parse_date(meta.get("DateTimeOriginal"))
        modified = parse_date(meta.get("DateTime"))
        if original and modified and modified > original:
            score -= 20
            reasons.append("Modified date is later than the capture date.")

    if re.search(r"-WA\d+", filename or ""):
        score -= 10
        reasons.append("File name looks like a WhatsApp copy.")

    return max(score, 0), reasons


def explain(meta, location):
    if not meta:
        return "This file has no camera data, so its origin cannot be confirmed from metadata."
    device = " ".join(x for x in [str(meta.get("Make", "")), str(meta.get("Model", ""))] if x).strip()
    text = "This photo"
    if device:
        text += f" was taken on a {device}"
    if meta.get("DateTimeOriginal"):
        text += f" on {meta['DateTimeOriginal']}"
    if meta.get("Software"):
        text += f", with software: {meta['Software']}"
    text += "."
    if location:
        text += " It contains GPS location data."
    return text


def get_verdict(score):
    if score >= 80:
        return "Looks original"
    if score >= 50:
        return "Origin cannot be fully verified"
    return "Likely edited or stripped"


# ---------- Chain of custody (SQLite) ----------
def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS custody_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, examiner TEXT, "
        "file_name TEXT, sha256 TEXT, score INTEGER, verdict TEXT, checked_at TEXT)"
    )
    con.commit()
    con.close()


def log_check(case_id, examiner, file_name, sha, score, verdict):
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT INTO custody_log (case_id, examiner, file_name, sha256, score, verdict, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (case_id, examiner, file_name, sha, score, verdict,
         datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    con.commit()
    con.close()


def get_log(case_id=None, file_name=None):
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    query, params = "SELECT * FROM custody_log", []
    conditions = []
    if case_id:
        conditions.append("case_id = ?")
        params.append(case_id)
    if file_name:
        conditions.append("file_name = ?")
        params.append(file_name)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id DESC"
    rows = [dict(r) for r in con.execute(query, params).fetchall()]
    con.close()
    return rows


# ---------- PDF report ----------
def build_report(info):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=2 * cm, rightMargin=2 * cm,
                            topMargin=2 * cm, bottomMargin=2 * cm)
    styles = getSampleStyleSheet()
    body = styles["BodyText"]
    small = styles["BodyText"].clone("small")
    small.fontSize = 8
    small.leading = 10

    def p(text, style=body):
        return Paragraph(escape(str(text)), style)

    def grid(rows, widths):
        t = Table([[p(a), p(b, small if len(str(b)) > 60 else body)] for a, b in rows], colWidths=widths)
        t.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        return t

    story = [
        Paragraph("DataDNA - Forensic Metadata Report", styles["Title"]),
        Spacer(1, 8),
        grid([
            ("Case ID", info["case_id"]),
            ("Examiner", info["examiner"] or "-"),
            ("Report date", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ], [4 * cm, 13 * cm]),
        Spacer(1, 12),
        Paragraph("1. File details", styles["Heading2"]),
        grid([
            ("File name", info["file_name"]),
            ("Format", info["format"]),
            ("Size in pixels", info["pixels"]),
            ("File size", info["file_size"]),
            ("SHA-256 hash", info["sha256"]),
        ], [4 * cm, 13 * cm]),
        Spacer(1, 12),
        Paragraph("2. Tamper analysis", styles["Heading2"]),
        p(f"Authenticity score: {info['score']} / 100"),
        p(f"Result: {info['verdict']}"),
    ]
    reasons = info["reasons"] or ["No tampering signs found."]
    for r in reasons:
        story.append(p("- " + r))
    story += [
        Spacer(1, 6),
        Paragraph("3. Explanation", styles["Heading2"]),
        p(info["explanation"]),
        Spacer(1, 6),
        Paragraph("4. Location", styles["Heading2"]),
        p(info["location"]),
        Spacer(1, 6),
        Paragraph("5. Metadata found", styles["Heading2"]),
    ]
    if info["meta"]:
        rows = [(k, str(v)[:150]) for k, v in info["meta"].items()]
        story.append(grid(rows, [6 * cm, 11 * cm]))
    else:
        story.append(p("No metadata found in this file."))
    story += [
        Spacer(1, 12),
        Paragraph("6. Chain of custody", styles["Heading2"]),
    ]
    if info["history"]:
        rows = [(h["checked_at"], f"{h['case_id']} | {h['sha256'][:16]}... | score {h['score']}")
                for h in info["history"]]
        story.append(grid(rows, [5 * cm, 12 * cm]))
    else:
        story.append(p("This file has not been saved to the custody log yet."))
    story += [
        Spacer(1, 12),
        Paragraph("Note: this report is an indication based on metadata. Metadata can be removed "
                  "or faked, so it is not final proof on its own.", small),
    ]
    doc.build(story)
    return buf.getvalue()


init_db()

st.title("DataDNA")
st.caption("Metadata analysis tool for digital forensics")

case_id = st.text_input("Case ID", value="CASE-001")
examiner = st.text_input("Examiner name (optional)")
file = st.file_uploader("Upload a photo", type=["jpg", "jpeg", "png"])

if file:
    data = file.getvalue()
    img = Image.open(file)
    meta, gps = read_metadata(img)
    location = get_location(gps)
    score, reasons = analyse(meta, file.name)
    sha = hashlib.sha256(data).hexdigest()
    verdict = get_verdict(score)

    st.subheader("File details")
    st.write(f"**File name**: {file.name}")
    st.write(f"**Format**: {img.format}")
    st.write(f"**Size in pixels**: {img.width} x {img.height}")
    st.write(f"**File size**: {len(data) / 1024:.1f} KB")

    st.subheader("SHA-256 hash")
    st.code(sha)

    st.subheader("Tamper score")
    st.metric("Authenticity score", f"{score} / 100")
    st.write(f"**Result**: {verdict}")
    if reasons:
        for r in reasons:
            st.write(f"- {r}")
    else:
        st.write("- No tampering signs found.")
    st.caption("This is an indication, not final proof. Metadata can be removed or faked.")

    st.subheader("Explanation")
    st.write(explain(meta, location))

    st.subheader("Location")
    if location:
        lat, lon = location
        st.write(f"Latitude {lat:.6f}, Longitude {lon:.6f}")
        st.markdown(f"[Open in Google Maps](https://www.google.com/maps?q={lat},{lon})")
    else:
        st.write("No GPS location in this file.")

    st.subheader("Metadata")
    if not meta:
        st.warning("No metadata found. It may have been removed.")
    else:
        for name, value in meta.items():
            text = str(value)
            if len(text) > 120:
                text = text[:120] + "..."
            st.write(f"**{name}**: {text}")

    st.subheader("Chain of custody")
    earlier = get_log(case_id, file.name)
    if earlier and any(r["sha256"] == sha for r in earlier):
        st.success("Hash matches an earlier record, so the file is unchanged since it was first logged.")
    elif earlier:
        st.error("A file with this name was logged earlier with a DIFFERENT hash. It may have been changed.")
    else:
        st.info("This file is not in the log for this case yet.")

    if st.button("Save to chain-of-custody log"):
        log_check(case_id, examiner, file.name, sha, score, verdict)
        st.success("Saved to the log.")

    history = get_log(case_id)
    if history:
        st.write(f"Log for {case_id}:")
        st.dataframe(history)

    st.subheader("Report")
    loc_text = f"Latitude {location[0]:.6f}, Longitude {location[1]:.6f}" if location else "No GPS location in this file."
    pdf_bytes = build_report({
        "case_id": case_id, "examiner": examiner, "file_name": file.name,
        "format": img.format, "pixels": f"{img.width} x {img.height}",
        "file_size": f"{len(data) / 1024:.1f} KB", "sha256": sha, "score": score,
        "verdict": verdict, "reasons": reasons, "explanation": explain(meta, location),
        "location": loc_text, "meta": meta, "history": get_log(case_id, file.name),
    })
    safe_case = re.sub(r"[^A-Za-z0-9_-]", "_", case_id) or "case"
    st.download_button("Download PDF report", data=pdf_bytes,
                       file_name=f"DataDNA_Report_{safe_case}.pdf", mime="application/pdf")