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
            sections.append(title)
            out += ["", title, "=" * len(title), ""]
        elif line.startswith("### "):
            flush()
            title = strip_markdown(line[4:])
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

    # A contents list, so a long file can be skimmed before it is read.
    if sections:
        contents = ["CONTENTS", "--------", ""]
        contents += [f"  {index}. {name}" for index, name in enumerate(sections, start=1)]
        contents += ["", "-" * WIDTH, ""]
        head = 0
        while head < len(out) and not out[head].startswith("-" * 10):
            head += 1
        out = out[:head] + contents + out[head + 1:]

    text = "\n".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text + f"\n\n{'-' * WIDTH}\nGenerated from CHANGELOG.md on {date.today().isoformat()}.\n"


def main(argv):
    source = Path(argv[0]) if argv else Path("CHANGELOG.md")
    target = Path(argv[1]) if len(argv) > 1 else source.with_suffix(".txt")
    target.write_text(render(source.read_text(encoding="utf-8")), encoding="utf-8")
    print(f"{target} — {len(target.read_text(encoding='utf-8').splitlines())} lines")


if __name__ == "__main__":
    main(sys.argv[1:])
