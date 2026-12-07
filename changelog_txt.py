#!/usr/bin/env python3
"""Write CHANGELOG.txt from CHANGELOG.md.

The same history, laid out for a plain text editor rather than a Markdown
renderer: headings underlined, emphasis stripped, paragraphs wrapped to a
readable width, and a contents list at the top so a long file can be skimmed.

    python3 changelog_txt.py            # CHANGELOG.md -> CHANGELOG.txt
    python3 changelog_txt.py in.md out.txt

Standard library only, like everything else here.
"""

import re
import sys
import textwrap
from datetime import date
from pathlib import Path

WIDTH = 78


def strip_markdown(text):
    """Turn inline Markdown into something that reads as plain prose."""
    text = re.sub(r"`([^`]*)`", r"\1", text)                     # code spans
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)               # bold
    text = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", text)    # italic
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)  # links
    text = text.replace("&mdash;", "—").replace("&amp;", "&")
    return text.strip()


def wrap(text, indent="", first=None):
    if not text:
        return []
    return textwrap.wrap(text, width=WIDTH, initial_indent=first if first is not None else indent,
                         subsequent_indent=indent, break_long_words=False,
                         break_on_hyphens=False) or [indent.rstrip()]


def render(markdown):
    lines = markdown.splitlines()
    out, sections = [], []
    paragraph, in_code = [], False

    def flush(indent="", first=None):
        if paragraph:
            out.extend(wrap(strip_markdown(" ".join(paragraph)), indent, first))
            paragraph.clear()

    for raw in lines:
        line = raw.rstrip()
        if line.startswith("```"):
            flush()
            in_code = not in_code
            continue
        if in_code:
            out.append("    " + line)
            continue
        if not line.strip():
            flush()
            if out and out[-1] != "":
                out.append("")
            continue
        if line.startswith("# "):
            flush()
            title = strip_markdown(line[2:])
            out += [title.upper(), "=" * len(title), ""]
        elif line.startswith("## "):
            flush()
            title = strip_markdown(line[3:])
            sections.append((0, title))
            out += ["", title, "=" * len(title), ""]
        elif line.startswith("### "):
            flush()
            title = strip_markdown(line[4:])
            sections.append((1, title))
            out += ["", title, "-" * len(title), ""]
        elif line.strip() in ("---", "***"):
            flush()
            out += ["", "-" * WIDTH, ""]
        elif re.match(r"^\s*[-*] ", line):
            flush()
            indent = " " * (len(line) - len(line.lstrip()))
            paragraph.append(re.sub(r"^\s*[-*] ", "", line))
            flush(indent=indent + "    ", first=indent + "  * ")
        else:
            paragraph.append(line.strip())
    flush()

    body = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip().splitlines()
    footer = ["", "-" * WIDTH, f"Generated from CHANGELOG.md on {date.today().isoformat()}."]
    if not sections:
        return "\n".join(body + footer) + "\n"

    # A contents list of every entry, not just the sections: this file is read
    # by somebody catching up on a day's work, and what they want first is the
    # list of what changed.
    #
    # The line numbers are worked out twice. Inserting the contents pushes
    # everything below it down by exactly as many lines as the contents has, so
    # the first pass gets the length right and the second gets the numbers
    # right — which beats guessing at an offset and being one out.
    def build(shift):
        rows = ["CONTENTS", "--------", ""]
        for level, name in sections:
            lead = "  " if level == 0 else "      "
            # The check count is in the heading itself and repeats down the
            # column, so the contents drops it and spends the width on the
            # title — which is what somebody is scanning for.
            label = lead + re.sub(r"\s+—\s+\d[\d,]*\s+checks$", "", name)
            if len(label) > WIDTH - 8:
                label = label[:WIDTH - 11].rstrip() + "..."
            line_no = contents_target(body, level, name) + shift
            dots = "." * max(3, WIDTH - 2 - len(label) - len(str(line_no)))
            rows.append(f"{label} {dots} {line_no}")
        return rows + ["", "-" * WIDTH]

    where = insertion_point(body)
    rows = build(0)
    rows = build(len(rows) + 1)          # +1 for the blank line after the block
    return "\n".join(body[:where] + rows + [""] + body[where:] + footer) + "\n"


def insertion_point(body):
    """After the opening paragraphs, before the first section — where a reader
    looking for the list of changes will look first."""
    for index, line in enumerate(body):
        if set(line) == {"-"} and len(line) >= 10:
            return index
    return len(body)


def contents_target(body, level, name):
    """Which line of the finished body a heading is on, 1-based.

    Headings are the only lines followed by a rule of = or -, so they are found
    by that rather than by matching the title text, which can repeat.
    """
    rule = "=" if level == 0 else "-"
    for index, line in enumerate(body):
        if (line == name and index + 1 < len(body)
                and body[index + 1] == rule * len(name)):
            return index + 1
    return 1


def main(argv):
    source = Path(argv[0]) if argv else Path("CHANGELOG.md")
    target = Path(argv[1]) if len(argv) > 1 else source.with_suffix(".txt")
    target.write_text(render(source.read_text(encoding="utf-8")), encoding="utf-8")
    print(f"{target} — {len(target.read_text(encoding='utf-8').splitlines())} lines")


if __name__ == "__main__":
    main(sys.argv[1:])
