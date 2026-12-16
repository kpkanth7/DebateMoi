"""A printable decision brief followed, optionally, by the full debate."""

import re

from fpdf import FPDF
from fpdf.enums import MethodReturnValue

from results import STAGES, WEB, reading
from verdict import UNAVAILABLE, score_labels

INK = (29, 28, 47)
MUTED = (83, 83, 103)
PRO = (52, 56, 176)
CON = (177, 61, 29)
PURPLE = (76, 58, 183)
PALE = (239, 237, 255)
LINE = (212, 211, 223)
WHITE = (255, 255, 255)
LEFT = 19
WIDTH = 172


class DebatePDF(FPDF):
    def __init__(self, record, compact=False):
        super().__init__(format="A4")
        self.record = record
        self.compact = compact
        self.unsupported = False
        self.section = "Decision brief"
        self.set_margins(LEFT, 24, LEFT)
        self.set_auto_page_break(True, 20)
        self.sans, self.serif = "DM", "Source"
        fonts = WEB / "fonts"
        self.add_font(self.sans, fname=fonts / "Sans.ttf")
        self.add_font(self.sans, "B", fonts / "Bold.ttf")
        self.add_font(self.serif, fname=fonts / "Serif.ttf")
        self.set_fallback_fonts([self.serif, self.sans], exact_match=False)
        self.supported = set().union(*(font.cmap for font in self.fonts.values()))
        self.set_title("DebateMoi | " + record["topic"])
        self.set_author("DebateMoi")

    def clean(self, value):
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", str(value)).replace("\r", "").replace("\t", " ")
        # Preserve unsupported code points explicitly instead of silently losing text.
        self.unsupported |= any(ord(c) not in self.supported and c != "\n" for c in text)
        return "".join(c if c == "\n" or ord(c) in self.supported else f"[U+{ord(c):04X}]" for c in text)

    def font(self, size, color=INK, bold=False, serif=False):
        self.set_font(self.serif if serif else self.sans, "B" if bold else "", size)
        self.set_text_color(*color)

    def rule(self, y):
        self.set_draw_color(*LINE)
        self.set_line_width(.25)
        self.line(LEFT, y, LEFT+WIDTH, y)

    def header(self):
        self.set_xy(LEFT, 10)
        self.font(14, INK, True)
        self.cell(60, 8, "DebateMoi")
        self.font(9, MUTED)
        self.cell(WIDTH-60, 8, self.clean(self.section), align="R")
        self.rule(19)
        self.set_xy(LEFT, 25)

    def footer(self):
        self.rule(280)
        self.set_xy(LEFT, 282)
        self.font(8, MUTED)
        ref = self.record["reference"]
        completed = self.record["completed"]
        parts = ["Illustrative sample" if ref == "Sample" else ref]
        if completed:
            parts.append(completed[:16].replace("T", " ") + " UTC")
        self.cell(WIDTH-28, 6, "   /   ".join(filter(None, parts)))
        self.cell(28, 6, f"{self.page_no()} / {{nb}}", align="R")

    def room(self, height):
        if self.will_page_break(height):
            self.add_page()

    def lines(self, text, width=WIDTH):
        return self.multi_cell(width, 6, self.clean(text), dry_run=True, output=MethodReturnValue.LINES,
                               padding=0)

    def paragraph(self, text, size=11.5, leading=5.8, color=INK, bold=False, serif=False, continuation=None):
        if self.compact:
            size, leading = max(9, size * .91), leading * .87
        def style():
            self.font(size, color, bold, serif)
        for index, block in enumerate(re.split(r"\n\s*\n", str(text).strip())):
            if index:
                self.ln(2)
            style()
            lines = self.lines(block.replace("\n", " "))
            for i, line in enumerate(lines):
                if self.will_page_break(leading * (2 if i == len(lines)-2 else 1)):
                    self.add_page()
                    if continuation:
                        self.label(continuation + " (continued)")
                    style()
                self.set_x(LEFT)
                self.cell(WIDTH, leading, line, new_x="LMARGIN", new_y="NEXT")

    def label(self, text, color=PURPLE):
        self.room(19)
        self.paragraph(text, 10, 5.5, color, True)
        self.ln(1)

    def cover_page(self, topic, rounds, winner=""):
        self.add_page()
        self.paragraph(topic, 22, 9.2, bold=True)
        self.ln(3)
        meta = [f"{rounds} rounds"]
        if self.record["reference"] == "Sample":
            meta.append("Illustrative debate and scores")
        else:
            if self.record["speaker"]:
                meta.append("Speakers   " + self.record["speaker"])
            if self.record["judge"]:
                meta.append("Judge   " + self.record["judge"])
        self.paragraph("     /     ".join(meta), 9, 5, MUTED)
        self.ln(5)
        scores = self.record["scores"]
        if not scores:
            return
        margin = abs(scores["pro_total"] - scores["con_total"])
        headline = "Draw" if winner == "Draw" else f"{winner} wins"
        if margin:
            headline += f" by {margin:g} point" + ("" if margin == 1 else "s")
        elif winner != "Draw":
            headline += " on the tiebreak"
        self.room(32)
        self.set_fill_color(*PALE)
        self.font(16, {"Pro":PRO, "Con":CON, "Draw":PURPLE}[winner], True)
        self.cell(WIDTH, 13, "  " + headline, fill=True, new_x="LMARGIN", new_y="NEXT")
        self.ln(3)
        self.paragraph(scores["deciding_factor"], 13, 6, serif=True)
        self.ln(5)


def _table(pdf, scores):
    labels = score_labels(scores)
    pdf.room(23 + 7 * len(labels))
    pdf.label("Scorecard")
    def row(label, left, right, strong=False):
        pdf.set_fill_color(*(PALE if strong else WHITE))
        for i, (value, width, color) in enumerate(zip((label, left, right), (94, 39, 39), (INK, PRO, CON))):
            pdf.font(10, color, strong or i > 0)
            pdf.cell(width, 7, " " + pdf.clean(value), align="L" if not i else "C", fill=True)
        pdf.ln(7)
        pdf.rule(pdf.get_y())
    row("Category", "Pro", "Con", True)
    for key, label in labels.items():
        row(label, scores["pro_scores"][key], scores["con_scores"][key])
    row("Weighted total / 100" if scores["rubric"] == 2 else "Total / 50",
        f"{scores['pro_total']:g}", f"{scores['con_total']:g}", True)
    pdf.ln(5)


def _render_verdict(pdf, scores):
    if scores is None:
        pdf.paragraph(UNAVAILABLE)
        return
    _table(pdf, scores)
    pdf.label("Reasoning")
    pdf.paragraph(scores["reasoning"], 11.5, 5.6, serif=True, continuation="Reasoning")
    pdf.ln(4)
    pdf.label("Key exchanges")
    for source in scores["sources"]:
        pdf.paragraph(source["text"], 10.5, 5.2, continuation="Key exchanges")
        pdf.ln(2)
    pdf.paragraph("Scores assess the arguments presented. External claims have not been independently verified.",
                  9, 4.5, MUTED)


def _transcript(pdf, record):
    pdf.section = "Transcript"
    pdf.add_page()
    if record["questions"]:
        pdf.label("Shared questions")
        for question in record["questions"]:
            pdf.paragraph(question)
        pdf.ln(6)
    by_id = {turn["id"]: turn for turn in record["turns"]}
    for index in sorted({turn["round"] for turn in by_id.values()}):
        turns = sorted((turn for turn in by_id.values() if turn["round"] == index),
                       key=lambda turn: turn.get("sequence", 0))
        stage = turns[0].get("phase", "").capitalize() or STAGES[min(index-1, len(STAGES)-1)]
        title = f"Round {index}   /   {stage}"
        pdf.section = title
        if index > 1 and pdf.get_y() > 158:
            pdf.add_page()
        pdf.room(48)
        pdf.paragraph(title, 17, 9, bold=True)
        pdf.ln(3)
        for turn in turns:
            pro = turn["side"] == "pro"
            side = turn["side"].title()
            label = f"{turn['speaker']} ({side})" if turn.get("speaker") else side
            reply = by_id.get(turn["reply"])
            if reply:
                action = "Builds on" if turn.get("relation") == "build" else "Reply to"
                label += f"     /     {action} {reply.get('speaker') or reply['side'].title()}, round {reply['round']}"
            pdf.room(25)
            pdf.label(label, PRO if pro else CON)
            pdf.paragraph(turn["text"], 12, 6.3, serif=True, continuation=f"Round {index}, {side}")
            pdf.ln(7)
        pdf.ln(3)


def generate_debate_pdf(state: dict, *, brief=False) -> bytes:
    record = reading(state)
    scores = record["scores"]
    rounds = max((t["round"] for t in record["turns"]), default=0)
    for compact in (False, True):
        pdf = DebatePDF(record, compact)
        pdf.cover_page(record["topic"], rounds, winner=scores["winner"] if scores else "")
        _render_verdict(pdf, scores)
        if pdf.page_no() <= 1:
            break
    pdf.compact = False
    if not brief and record["turns"]:
        _transcript(pdf, record)
    if pdf.unsupported:
        pdf.ln(3)
        pdf.paragraph("Characters outside the embedded fonts appear as Unicode codes in brackets. "
                      "Open the saved debate for the original text.", 9, 4.5, MUTED)
    return bytes(pdf.output())
