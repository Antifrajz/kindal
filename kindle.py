"""Parse Kindle exports and reconcile repaired records against the original export."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
ORIGINAL = "820d3f7ec6ab9152b6e8392807d8461e19094f7e"
LOCAL_TIME = ZoneInfo("Europe/Sarajevo")
MONTHS = {
    name.casefold(): number
    for language in (
        "January February March April May June July August September October November December",
        "Januar Februar März April Mai Juni Juli August September Oktober November Dezember",
    )
    for number, name in enumerate(language.split(), 1)
}


def normalize(s):
    return " ".join(unicodedata.normalize("NFC", s).split()).casefold()


def folded(s):
    value = unicodedata.normalize("NFD", normalize(s)).replace("đ", "dj")
    return "".join(c for c in value if not unicodedata.combining(c))


def key(*fields):
    return hashlib.sha256("\0".join(fields).encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Book:
    title: str
    author: str

    @property
    def id(self):
        return key(folded(self.title), folded(self.author))


@dataclass(frozen=True)
class Clip:
    book: Book
    kind: str
    timestamp: str
    page: str
    location: str
    passage: str
    record: int = field(default=0, compare=False)

    @property
    def id(self):
        return key(self.book.id, self.kind, self.timestamp)

    @property
    def position(self):
        return " · ".join(f"{name} {value}" for name, value in
                          (("Page", self.page), ("Location", self.location)) if value)

    def export(self):
        return dict(asdict(self), id=self.id, book_id=self.book.id, position=self.position)


def read_aliases(path):
    return {normalize(k): Book(*v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}


def book_for(header, aliases):
    header = " ".join(header.split())
    if normalize(header) in aliases:
        return aliases[normalize(header)]
    match = re.fullmatch(r"(.+)\s+\(([^()]+)\)", header)
    title, author = match.groups() if match else (header, "")
    title = re.sub(r"\.(mobi|azw3?|epub|pdf)$", "", title, flags=re.I)
    title = re.sub(r"\s*\(\s*PDFDrive\.com\s*\)$", "", title.replace("\\", ""), flags=re.I)
    if not title.strip():
        raise ValueError("missing title")
    return Book(title.strip(), author.strip())


def timestamp(value):
    date = re.search(r"(\d{1,2})\.?\s+(\w+)\s+(\d{4})", value)
    us = re.search(r"(\w+)\s+(\d{1,2}),?\s+(\d{4})", value)
    if date:
        day, month, year = date.groups()
    elif us:
        month, day, year = us.groups()
    else:
        raise ValueError("unrecognized date")
    clock = re.search(r"(\d{1,2}):(\d\d):(\d\d)\s*(AM|PM)?", value, re.I)
    if not clock or month.casefold() not in MONTHS:
        raise ValueError("unrecognized timestamp")
    hour, minute, second, ampm = clock.groups()
    h = int(hour)
    if ampm:
        if not 1 <= h <= 12:
            raise ValueError("invalid clock")
        h = h % 12 + (12 if ampm.upper() == "PM" else 0)
    return datetime(int(year), MONTHS[month.casefold()], int(day), h, int(minute),
                    int(second), tzinfo=LOCAL_TIME)


def review(number, reason):
    # Public workflow logs must never contain text, authors or Notion page IDs.
    print(f"Review export record {number} — {reason}", file=sys.stderr)


def parse(source):
    counts = Counter()
    for number, block in enumerate(re.split(r"(?m)^={10,}[ \t]*\r?$", source.lstrip("\ufeff")), 1):
        lines = block.strip().splitlines()
        if not lines:
            continue
        if len(lines) < 2:
            review(number, "missing Kindle metadata")
            counts["review"] += 1
            continue
        meta = lines[1]
        if re.match(r"- (Your Bookmark|Ihr Lesezeichen)\b", meta, re.I):
            counts["bookmarks"] += 1
            continue
        try:
            when = timestamp(meta.rsplit("|", 1)[-1])
            if when.year < 2022:
                counts["older"] += 1
                continue
            kind = re.match(r"- (?:Your |Ihre? )(Highlight|Note|Markierung|Notiz)\b", meta, re.I)
            body = "\n".join(lines[2:]).strip()
            if not kind or not body:
                raise ValueError("unknown or empty entry")
            tag = "Note" if kind[1].lower() in ("note", "notiz") else "Highlight"
            page = re.search(r"(?:page|Seite)\s+([0-9,-]+)", meta, re.I)
            locations = re.findall(r"(?:location|Position)\s+([0-9,-]+)", meta, re.I)
            # The 2025 edits changed many 'on page' labels to a second 'at location'.
            p = page[1] if page else locations[0] if len(locations) == 2 else ""
            loc = locations[-1] if locations else ""
            if not (p or loc):
                raise ValueError("no position")
            yield number, (lines[0], tag, when.isoformat(), p, loc, body)
        except ValueError:
            review(number, "check the entry type, date, position and passage")
            counts["review"] += 1
    yield None, counts


def read_clips(source, aliases, original=""):
    historical = {}
    owners = defaultdict(set)
    for n, row in parse(original):
        if n:
            header, *fields = row
            clip = Clip(book_for(header, aliases), *fields)
            historical[clip.id] = clip
            owners[clip.timestamp, clip.kind, clip.passage, clip.position].add(clip.id)
    clips, conflicts, counts = {}, set(), Counter()
    for number, row in parse(source):
        if number is None:
            counts.update(row)
            continue
        header, *fields = row
        try:
            clip = Clip(book_for(header, aliases), *fields)
        except ValueError:
            review(number, "missing title")
            counts["review"] += 1
            continue
        old = historical.get(clip.id)
        if old and old != clip:
            # Repair only known transcription changes. Never undo an unrelated edit.
            same_position = (old.position == clip.position or
                             (not old.location and not clip.page and old.page == clip.location))
            if same_position and folded(old.passage).lstrip(". ") == folded(clip.passage).lstrip(". "):
                clip = old
                counts["recovered"] += 1
            else:
                review(number, "different passage or location in original export")
                conflicts.add(clip.id)
                continue
        if not old and owners.get((clip.timestamp, clip.kind, clip.passage, clip.position)):
            # A copied entry in the export has a different book but identical source data.
            counts["duplicates"] += 1
            continue
        if clip.id in clips:
            if clip == clips[clip.id]:
                counts["duplicates"] += 1
            else:
                review(number, f"conflicts with record {clips[clip.id].record} at the same timestamp")
                conflicts.add(clip.id)
            continue
        clips[clip.id] = replace(clip, record=number)
    for k in conflicts:
        clips.pop(k, None)
    counts["review"] += len(conflicts)
    return list(clips.values()), counts


def original_export():
    return subprocess.check_output(
        ["git", "show", f"{ORIGINAL}:My Clippings.txt"], cwd=ROOT, stderr=subprocess.DEVNULL
    ).decode("utf-8-sig")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, nargs="?", default=ROOT / "My Clippings.txt")
    parser.add_argument("--aliases", type=Path, default=ROOT / "aliases.json")
    parser.add_argument("--original", type=Path, help="Original export in place of Git history")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Write confirmed additions to Notion")
    mode.add_argument("--dry-run", action="store_true", help="Compare against Notion without writes")
    parser.add_argument("--export", type=Path, help="Write private local JSON for migration checks")
    args = parser.parse_args()
    aliases = read_aliases(args.aliases)
    original = args.original.read_text(encoding="utf-8-sig") if args.original else original_export()
    clips, counts = read_clips(args.file.read_text(encoding="utf-8-sig"), aliases, original)
    counts.update({"books": len({c.book.id for c in clips}), "highlights": sum(c.kind == "Highlight" for c in clips),
                   "notes": sum(c.kind == "Note" for c in clips)})
    if args.export:
        with args.export.open("x", encoding="utf-8") as f:
            os.chmod(args.export, 0o600)
            json.dump([c.export() for c in clips], f, ensure_ascii=False)
    if args.apply or args.dry_run:
        from notion_sync import Notion, sync
        counts.update(sync(Notion(), clips, aliases, args.apply))
    label = "Sync" if args.apply else "Preview" if args.dry_run else "Local audit"
    summary = f"### {label}\n\n" + "".join(f"- {k.title()} — {v}\n" for k, v in sorted(counts.items()))
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(summary)
    return 2 if counts["review"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError:
        sys.exit("Original export unavailable. Fetch full Git history or specify --original.")
    except (RuntimeError, ValueError, OSError) as error:
        sys.exit(f"Sync stopped. {error}")
