"""
Renders the user's own resume (resume/template.yaml) as a one-page PDF plus a
.docx twin, laid out for applicant tracking systems first: one column, no
tables, standard section names, and every position as its own block of
title / company and location / dates on separate lines, so Workday and other
parsers fill each field cleanly. A promotion inside one employer ("earlier"
positions) becomes its own position with the same company. If a version runs
long, type and spacing shrink a step at a time.
"""
import copy
import os
from typing import Dict

import yaml
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer

from .db import HOME

TEMPLATE = os.path.join(HOME, "resume", "template.yaml")
INK, NAVY, GRAY = HexColor("#1A1A1A"), HexColor("#1F3A5F"), HexColor("#555555")
MARGIN_X, MARGIN_TOP = 30, 24      # + the frame's 6pt padding = 36pt / 30pt
_FONTS = None


def _fonts():
    """Calibri when the system has it (Windows), Helvetica otherwise."""
    global _FONTS
    if _FONTS:
        return _FONTS
    folder = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    files = {"Cal": "calibri.ttf", "Cal-B": "calibrib.ttf", "Cal-I": "calibrii.ttf"}
    try:
        for name, f in files.items():
            pdfmetrics.registerFont(TTFont(name, os.path.join(folder, f)))
        from reportlab.pdfbase.pdfmetrics import registerFontFamily
        registerFontFamily("Cal", normal="Cal", bold="Cal-B", italic="Cal-I", boldItalic="Cal-B")
        _FONTS = ("Cal", "Cal-B", "Cal-I")
    except Exception:
        _FONTS = ("Helvetica", "Helvetica-Bold", "Helvetica-Oblique")
    return _FONTS


def load(path: str = TEMPLATE) -> Dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _esc(s: str) -> str:
    s = (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return s.replace("  |  ", "&nbsp;&nbsp;|&nbsp;&nbsp;")   # Word's spaced separators


def positions(d: Dict) -> list:
    """Every position as its own entry, newest first. An employer's later
    titles (a promotion, newest first) come before the main entry and repeat
    the company, so parsers see each title as its own job."""
    out = []
    for e in d["experience"]:
        for p in e.get("later") or []:
            out.append({"title": p["title"], "company": e["company"], "location": e.get("location", ""),
                        "dates": p["dates"], "bullets": p.get("bullets") or []})
        out.append({"title": e["title"], "company": e["company"], "location": e.get("location", ""),
                    "dates": e["dates"], "bullets": e["bullets"]})
    return out


def _company_line(p: Dict) -> str:
    return ", ".join(x for x in (p["company"], p["location"]) if x)


def _story(d: Dict, scale: float):
    reg, bold, ital = _fonts()
    body = 9.5 * scale
    st = {
        "name": ParagraphStyle("n", fontName=bold, fontSize=19 * scale, leading=22 * scale,
                               alignment=TA_CENTER, textColor=NAVY),
        "head": ParagraphStyle("h", fontName=bold, fontSize=body, leading=body * 1.25,
                               alignment=TA_CENTER, textColor=INK),
        "contact": ParagraphStyle("c", fontName=reg, fontSize=9 * scale, leading=11 * scale,
                                  alignment=TA_CENTER, textColor=INK),
        "sec": ParagraphStyle("s", fontName=bold, fontSize=10 * scale, leading=12 * scale,
                              textColor=NAVY, spaceBefore=5 * scale),
        "body": ParagraphStyle("b", fontName=reg, fontSize=body, leading=body * 1.2, textColor=INK),
        "date": ParagraphStyle("d", fontName=ital, fontSize=body, leading=body * 1.2, textColor=GRAY),
    }
    st["bullet"] = ParagraphStyle("u", parent=st["body"], leftIndent=15, bulletIndent=5,
                                  bulletFontName=reg, bulletFontSize=body)

    def section(title):
        return [Paragraph(_esc(title), st["sec"]),
                HRFlowable(width="100%", thickness=0.7, color=NAVY, spaceBefore=1, spaceAfter=3 * scale)]

    def labelled(rows):
        return [Paragraph(f"<b>{_esc(r['label'])}{'' if r['label'].endswith(':') else ':'}</b> {_esc(r['text'])}"
                          if r.get("text") else f"<b>{_esc(r['label'])}</b>", st["body"]) for r in rows]

    out = [Paragraph(_esc(d["name"]), st["name"]), Spacer(1, 1),
           Paragraph(_esc(d["headline"]), st["head"]),
           Paragraph(_esc(d["contact"]), st["contact"])]
    out += section("SUMMARY") + [Paragraph(_esc(d["summary"]), st["body"])]
    out += section("SKILLS") + labelled(d["skills"])
    out += section("EXPERIENCE")
    for i, p in enumerate(positions(d)):
        if i:
            out.append(Spacer(1, 3 * scale))
        out += [Paragraph(f"<b>{_esc(p['title'])}</b>", st["body"]),
                Paragraph(_esc(_company_line(p)), st["body"]),
                Paragraph(_esc(p["dates"]), st["date"])]
        out += [Paragraph(_esc(b), st["bullet"], bulletText="\u2022") for b in p["bullets"]]
    if d.get("projects"):
        out += section("PROJECTS")
        for i, p in enumerate(d["projects"]):
            if i:
                out.append(Spacer(1, 3 * scale))
            out += [Paragraph(f"<b>{_esc(p['title'])}</b>", st["body"]), Paragraph(_esc(p["dates"]), st["date"])]
            out += [Paragraph(_esc(b), st["bullet"], bulletText="\u2022") for b in p["bullets"]]
    edu = d["education"]
    out += section("EDUCATION")
    out += [Paragraph(f"<b>{_esc(e['degree'])}</b>", st["body"]) for e in edu["schools"][:1]]
    out += [Paragraph(_esc(f"{e['school']}, {e['location']}"), st["body"]) for e in edu["schools"][:1]]
    out += [Paragraph(_esc(e["year"]), st["date"]) for e in edu["schools"][:1]]
    out += section("LICENSES AND LANGUAGES")
    out += labelled([{"label": "Licenses", "text": edu["licenses"]}, {"label": "Languages", "text": edu["languages"]}])
    return out


def render(d: Dict, path: str) -> str:
    """Write a one-page PDF; shrink a step at a time if it would spill over."""
    from reportlab.platypus.doctemplate import LayoutError
    for scale in (1.0, 0.97, 0.94, 0.91, 0.88, 0.85, 0.82):
        pages = []
        doc = SimpleDocTemplate(path, pagesize=LETTER, leftMargin=MARGIN_X, rightMargin=MARGIN_X,
                                topMargin=MARGIN_TOP, bottomMargin=24, title=d["name"].title() + " - Resume",
                                author=d["name"].title())
        try:
            doc.build(_story(copy.deepcopy(d), scale),
                      onLaterPages=lambda c, _d: pages.append(c.getPageNumber()))
        except LayoutError:
            continue
        if not pages:                      # stayed on one page
            render.last_scale = scale
            render_docx(d, os.path.splitext(path)[0] + ".docx")
            return path
    raise ValueError("tailored resume does not fit on one page")


def render_docx(d: Dict, path: str) -> str:
    """The same resume as a Word file: plain paragraphs in the PDF's order,
    which Workday's resume parser reads more reliably than any PDF."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt, RGBColor
    doc = Document()
    sec = doc.sections[0]
    sec.left_margin = sec.right_margin = Pt(32)
    sec.top_margin = sec.bottom_margin = Pt(18)
    for name in ("Normal", "List Bullet"):
        style = doc.styles[name]
        style.font.name, style.font.size = "Calibri", Pt(8)
        style.paragraph_format.space_after = style.paragraph_format.space_before = Pt(0)
        style.paragraph_format.line_spacing = 1.0

    def line(text, bold=False, italic=False, size=None, center=False, color=None, after=0):
        p = doc.add_paragraph()
        run = p.add_run(text)
        run.bold, run.italic = bold, italic
        if size:
            run.font.size = Pt(size)
        if color:
            run.font.color.rgb = RGBColor(*color)
        if center:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(after)
        return p

    def heading(text):
        line(text, bold=True, size=9.5, color=(0x1F, 0x3A, 0x5F)).paragraph_format.space_before = Pt(4)

    def bullet(text):
        doc.add_paragraph(text, style="List Bullet")

    line(d["name"], bold=True, size=16, center=True, color=(0x1F, 0x3A, 0x5F))
    line(d["headline"].replace("  |  ", " | "), bold=True, center=True)
    line(d["contact"].replace("  |  ", " | "), center=True)
    heading("SUMMARY")
    line(d["summary"])
    heading("SKILLS")
    for r in d["skills"]:
        p = doc.add_paragraph()
        p.add_run(r["label"].rstrip(":") + ": ").bold = True
        p.add_run(r["text"])
    heading("EXPERIENCE")
    for i, p in enumerate(positions(d)):
        line(p["title"], bold=True).paragraph_format.space_before = Pt(3 if i else 0)
        line(_company_line(p))
        line(p["dates"], italic=True)
        for b in p["bullets"]:
            bullet(b)
    if d.get("projects"):
        heading("PROJECTS")
        for i, p in enumerate(d["projects"]):
            line(p["title"], bold=True).paragraph_format.space_before = Pt(3 if i else 0)
            line(p["dates"], italic=True)
            for b in p["bullets"]:
                bullet(b)
    edu = d["education"]
    heading("EDUCATION")
    for e in edu["schools"][:1]:
        line(e["degree"], bold=True)
        line(f"{e['school']}, {e['location']}")
        line(e["year"], italic=True)
    heading("LICENSES AND LANGUAGES")
    for label, key in (("Licenses", "licenses"), ("Languages", "languages")):
        p = doc.add_paragraph()
        p.add_run(label + ": ").bold = True
        p.add_run(edu[key])
    doc.save(path)
    return path
