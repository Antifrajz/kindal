from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from kindle import Book, book_for, read_aliases, read_clips, original_export, timestamp
from notion_sync import Notion, rich, sync


def record(body="One", name="Book.mobi (Author)", date="1 April 2024 11:21:02",
           label="Highlight on page 15 | location 40-42"):
    return f"{name}\n- Your {label} | Added on Monday, {date}\n\n{body}\n==========\n"


class ParserTests(unittest.TestCase):
    def test_historical_recovery(self):
        current = subprocess.check_output(["git", "show", "7ec30be:My Clippings.txt"]).decode("utf-8-sig")
        aliases = read_aliases(Path("aliases.json"))
        source = original_export()
        entries, counts = read_clips(current, aliases, source)
        self.assertEqual(len(entries), 652)
        self.assertEqual(len({e.id for e in entries}), 652)
        self.assertEqual(len({e.book.id for e in entries}), 17)
        self.assertEqual(sum(e.kind == "Note" for e in entries), 6)
        self.assertEqual(counts["duplicates"], 1)
        self.assertEqual(counts["bookmarks"], 12)
        self.assertEqual(counts["older"], 1)
        self.assertEqual(counts["review"], 0)
        self.assertEqual(entries, read_clips(source, aliases)[0])
        self.assertEqual(sum(e.book.title == "Životinjska Farma" for e in entries), 44)

    def test_format_and_language(self):
        de = ("Lesen (Autor)\n- Ihre Markierung auf Seite 9 | bei Position 231-233 | "
              "Hinzugefügt am Freitag, 1. März 2024 um 13:05:10 Uhr\n\nČitaj!\n==========\n")
        text = "\ufeff" + de + record("Two\nlines", name="no-author", label="Note at location 31")
        clips, counts = read_clips(text.replace("\n", "\r\n"), {})
        self.assertEqual(counts["review"], 0)
        self.assertEqual(clips[0].position, "Page 9 · Location 231-233")
        self.assertEqual(clips[0].passage, "Čitaj!")
        self.assertEqual(clips[1].book.author, "")
        self.assertEqual(clips[1].passage, "Two\nlines")
        self.assertEqual(timestamp("Monday, April 1, 2024 1:02:03 PM").hour, 13)

    def test_collisions_and_duplicates(self):
        a, b = record(), record("Two", date="1 April 2024 11:22:00")
        entries, counts = read_clips(a + b + a, {})
        self.assertEqual(len(entries), 2)
        self.assertEqual(counts["duplicates"], 1)
        self.assertEqual({c.id for c in entries}, {c.id for c in read_clips(b + a, {})[0]})
        entries, counts = read_clips(a + record("Changed"), {})
        self.assertFalse(entries)
        self.assertEqual(counts["review"], 1)
        entries, counts = read_clips(record("Changed"), {}, a)
        self.assertFalse(entries)
        self.assertEqual(counts["review"], 1)

    def test_aliases_and_validation(self):
        self.assertEqual(book_for("Title.mobi (Author)", {}), Book("Title", "Author"))
        self.assertEqual(book_for(" title  ", {"title": Book("New", "")}), Book("New", ""))
        self.assertEqual(read_clips(record(""), {})[1]["review"], 1)
        self.assertEqual(read_clips("truncated", {})[1]["review"], 1)
        self.assertEqual(read_clips(record(date="1 April 2021 12:00:00"), {})[1]["older"], 1)

    def test_review_identifies_the_record_without_exposing_text(self):
        log = StringIO()
        with redirect_stderr(log):
            read_clips(record("first secret") + record("second secret"), {})
        self.assertIn("record 2", log.getvalue())
        self.assertIn("record 1", log.getvalue())
        self.assertNotIn("secret", log.getvalue())


def notion_props(props):
    result = {}
    for name, value in props.items():
        kind, val = next(iter(value.items()))
        if kind in ("rich_text", "title"):
            val = [{"plain_text": t["text"]["content"]} for t in val]
        result[name] = {"type": kind, kind: val}
    return result


class FakeNotion:
    books, highlights = "books", "highlights"

    def __init__(self):
        self.data = {self.books: [], self.highlights: []}
        self.calls, self.views = [], set()

    def rows(self, source):
        return self.data[source]

    def create(self, source, props):
        if source == self.books:
            props = {"Last Synced": {"date": None}, **props}
        row = {"id": str(len(self.data[source])), "properties": notion_props(props)}
        self.data[source].append(row)
        self.calls.append("create")
        return row

    def patch(self, page, props):
        self.data[self.books][int(page)]["properties"].update(notion_props(props))
        self.calls.append("patch")

    def ensure_view(self, page):
        self.views.add(page)
        self.calls.append("view")


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeNotion()
        self.items = read_clips(record() + record("Two", date="1 April 2024 11:22:00"), {})[0]

    def test_no_writes_on_preview_or_repeat(self):
        self.assertEqual(sync(self.api, self.items, {})["would import"], 2)
        self.assertFalse(self.api.calls)
        self.assertEqual(sync(self.api, self.items, {}, True)["imported"], 2)
        self.api.calls.clear()
        self.assertEqual(sync(self.api, self.items[::-1], {}, True)["skipped"], 2)
        self.assertFalse(self.api.calls)
        another = read_clips(record("Older", date="1 April 2024 09:22:00"), {})[0]
        self.assertEqual(sync(self.api, another + self.items, {}, True)["imported"], 1)
        self.assertEqual(len(self.api.views), 1)

    def test_retry_after_ambiguous_write(self):
        create = self.api.create

        def interrupted(source, props):
            saved = create(source, props)
            if source == self.api.highlights:
                raise RuntimeError("timeout")
            return saved

        with patch.object(self.api, "create", interrupted), self.assertRaises(RuntimeError):
            sync(self.api, self.items, {}, True)
        self.assertEqual(sync(self.api, self.items, {}, True)["imported"], 1)
        self.assertEqual(len(self.api.data["highlights"]), 2)

    def test_manual_changes_and_duplicate_ids(self):
        sync(self.api, self.items, {}, True)
        h = self.api.data["highlights"]
        h[0]["properties"].update(notion_props({"Passage": rich("edited", "title"), "Favorite": {"checkbox": True}}))
        h.append(h[1])
        self.api.calls.clear()
        self.assertEqual(sync(self.api, self.items, {}, True)["review"], 2)
        self.assertFalse(self.api.calls)

    def test_different_author(self):
        sync(self.api, self.items, {}, True)
        other = read_clips(record(name="Book (Another)"), {})[0]
        self.api.calls.clear()
        self.assertEqual(sync(self.api, other, {}, True)["review"], 1)
        self.assertFalse(self.api.calls)

    def test_long_text(self):
        parts = rich("a"*4300)["rich_text"]
        self.assertEqual(sum(len(p["text"]["content"]) for p in parts), 4300)
        self.assertTrue(all(len(p["text"]["content"]) <= 1000 for p in parts))

    def test_cursor_pagination(self):
        api = object.__new__(Notion)
        with patch.object(api, "request", side_effect=[{"results":[1],"has_more":True,"next_cursor":"x"},
                                                      {"results":[2],"has_more":False}]) as request:
            self.assertEqual(list(api.rows("ds")), [1, 2])
            self.assertEqual(request.call_args.args[2]["start_cursor"], "x")

    @patch("notion_sync.time.sleep")
    @patch("notion_sync.urlopen")
    def test_throttle_and_unknown_write(self, call, sleep):
        api = object.__new__(Notion)
        api.token, api.last_request = "example", 0
        call.side_effect = [HTTPError("", 429, "", {"Retry-After": "3"}, None), URLError("offline")]
        with self.assertRaisesRegex(RuntimeError, "outcome unknown"):
            api.create("ds", {})
        self.assertEqual(call.call_count, 2)
        sleep.assert_any_call(3)
