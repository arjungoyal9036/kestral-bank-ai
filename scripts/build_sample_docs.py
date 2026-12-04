"""Generate the sample bank policy documents (PDF, DOCX, TXT) from sample-docs/source/*.md.

Source format (very small Markdown subset):
  "# "   document title       "## " / "### " section headings
  "- "   bullet               "1. "  numbered step
  "<<<PAGE>>>" on its own line forces a new page (PDF page / DOCX page break / TXT form feed)

Usage:  python scripts/build_sample_docs.py
Requires: pip install fpdf2 python-docx
"""
from pathlib import Path

from docx import Document
from docx.enum.text import WD_BREAK
from docx.shared import Pt
from fpdf import FPDF

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "sample-docs" / "source"
OUT = ROOT / "sample-docs"
PAGE = "<<<PAGE>>>"

TARGETS = {
    "savings-account-terms.md": ("pdf", OUT / "savings-account-terms.pdf"),
    "fees-and-charges-schedule.md": ("pdf", OUT / "fees-and-charges-schedule.pdf"),
    "personal-loan-eligibility.md": ("docx", OUT / "personal-loan-eligibility.docx"),
    "card-dispute-procedure.md": ("pdf", OUT / "card-dispute-procedure.pdf"),
    "privacy-policy.md": ("txt", OUT / "privacy-policy.txt"),
    "fixed-deposit-and-locker-rules.md": ("pdf", OUT / "demo-new-document" / "fixed-deposit-and-locker-rules.pdf"),
}


def pages(md: str) -> list[list[str]]:
    out, cur = [], []
    for line in md.splitlines():
        if line.strip() == PAGE:
            out.append(cur)
            cur = []
        else:
            cur.append(line.rstrip())
    out.append(cur)
    return out


def ascii_only(text: str) -> str:
    text.encode("ascii")  # fail loudly: core PDF fonts are Latin-1 and we want plain ASCII
    return text


class PolicyPDF(FPDF):
    def __init__(self, title: str):
        super().__init__(format="A4")
        self.doc_title = title
        self.set_auto_page_break(auto=True, margin=18)
        self.set_margins(18, 16, 18)

    def header(self):
        self.set_font("Helvetica", "I", 8)
        self.cell(0, 6, "Kestrel Bank (fictional) - " + self.doc_title, new_x="LMARGIN", new_y="NEXT")
        self.ln(1)

    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 8)
        self.cell(0, 6, f"Page {self.page_no()}", align="C")


def build_pdf(md: str, dest: Path):
    title = next(l[2:] for l in md.splitlines() if l.startswith("# ")).replace("Kestrel Bank - ", "")
    pdf = PolicyPDF(title)
    for page_lines in pages(md):
        pdf.add_page()
        for line in page_lines:
            line = ascii_only(line)
            if not line.strip():
                pdf.ln(1.5)
            elif line.startswith("# "):
                pdf.set_font("Helvetica", "B", 15)
                pdf.multi_cell(0, 7, line[2:], new_x="LMARGIN", new_y="NEXT")
                pdf.ln(2)
            elif line.startswith("## ") or line.startswith("### "):
                pdf.set_font("Helvetica", "B", 11.5 if line.startswith("## ") else 10.5)
                pdf.multi_cell(0, 6, line.lstrip("# "), new_x="LMARGIN", new_y="NEXT")
            elif line.startswith("- "):
                pdf.set_font("Helvetica", "", 10)
                pdf.set_x(pdf.l_margin + 4)
                pdf.multi_cell(0, 5, "- " + line[2:], new_x="LMARGIN", new_y="NEXT")
            else:
                pdf.set_font("Helvetica", "", 10)
                pdf.multi_cell(0, 5, line, new_x="LMARGIN", new_y="NEXT")
    dest.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(dest))


def build_docx(md: str, dest: Path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(10.5)
    groups = pages(md)
    for i, page_lines in enumerate(groups):
        for line in page_lines:
            if not line.strip():
                continue
            if line.startswith("# "):
                doc.add_heading(line[2:], level=0)
            elif line.startswith("## "):
                doc.add_heading(line[3:], level=1)
            elif line.startswith("### "):
                doc.add_heading(line[4:], level=2)
            elif line.startswith("- "):
                doc.add_paragraph(line[2:], style="List Bullet")
            else:
                doc.add_paragraph(line)
        if i < len(groups) - 1:
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    doc.save(str(dest))


def build_txt(md: str, dest: Path):
    text = "\f".join("\n".join(p).strip() + "\n" for p in pages(md))
    dest.write_text(text, encoding="utf-8", newline="\n")


def main():
    for src_name, (kind, dest) in TARGETS.items():
        md = (SRC / src_name).read_text(encoding="utf-8")
        {"pdf": build_pdf, "docx": build_docx, "txt": build_txt}[kind](md, dest)
        print(f"built {dest.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
