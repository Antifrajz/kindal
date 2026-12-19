"""Additive Kindle -> Notion sync. No writes to existing passages or manual metadata."""
from collections import Counter, defaultdict
from datetime import datetime
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from kindle import LOCAL_TIME, book_for, folded, review


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing {name}.")
    return value


def plain(prop):
    return "".join(t["plain_text"] for t in prop.get(prop.get("type"), []))


def rich(value, kind="rich_text"):
    # Stay below Notion’s per-segment limit, including supplementary characters.
    return {kind: [{"type": "text", "text": {"content": value[i:i+1000]}}
                   for i in range(0, len(value), 1000)]}


def minute(value):
    return datetime.fromisoformat(value).replace(second=0, microsecond=0)


def clip_properties(clip, book_id):
    return {
        "Kindle ID": rich(clip.id), "Passage": rich(clip.passage, "title"),
        "Type": {"select": {"name": clip.kind}},
        "Page / Location": rich(clip.position),
        "Book": {"relation": [{"id": book_id}]},
        "Highlighted On": {"date": {"start": clip.timestamp}},
    }


def agrees(row, clip, book_id):
    props = row["properties"]
    return (plain(props["Passage"]) == clip.passage and
            plain(props["Page / Location"]) == clip.position and
            (props["Type"]["select"] or {}).get("name") == clip.kind and
            [p["id"] for p in props["Book"]["relation"]] == [book_id] and
            props["Highlighted On"]["date"] is not None and
            minute(props["Highlighted On"]["date"]["start"]) == minute(clip.timestamp))


class Notion:
    def __init__(self):
        self.token = required("NOTION_API_KEY")
        self.last_request = 0.0
        book_db = str(UUID(required("BOOK_DB_ID")))
        self.books = self.source(book_db)
        schema = self.request(f"data_sources/{self.books}")["properties"]
        check_schema(schema, {"Kindle Book ID": "rich_text", "Title": "title",
                              "Author": "rich_text", "Book Name": "rich_text",
                              "Last Synced": "date", "Highlights": "relation"})
        self.highlights = schema["Highlights"]["relation"]["data_source_id"]
        expected = os.getenv("HIGHLIGHTS_DATA_SOURCE_ID")
        if expected and UUID(expected) != UUID(self.highlights):
            raise RuntimeError("The Highlights relation points to an unexpected destination.")
        other = self.request(f"data_sources/{self.highlights}")["properties"]
        check_schema(other, {"Kindle ID": "rich_text", "Passage": "title", "Book": "relation",
                             "Page / Location": "rich_text", "Type": "select", "Highlighted On": "date"})
        if UUID(other["Book"]["relation"]["data_source_id"]) != UUID(self.books):
            raise RuntimeError("Book relation does not point back to Books.")

    def source(self, database):
        sources = self.request(f"databases/{database}")["data_sources"]
        if len(sources) != 1:
            raise RuntimeError("Expected one data source for Books.")
        return sources[0]["id"]

    def request(self, path, method="GET", body=None):
        req = Request("https://api.notion.com/v1/" + path, method=method,
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Authorization": "Bearer " + self.token,
                               "Notion-Version": "2026-03-11", "Content-Type": "application/json"})
        safe_retry = method == "GET" or path.endswith("/query") or method == "PATCH"
        for attempt in range(5):
            time.sleep(max(0, self.last_request + 0.35 - time.monotonic()))
            self.last_request = time.monotonic()
            try:
                with urlopen(req, timeout=35) as response:
                    return json.load(response)
            except HTTPError as e:
                limited = e.code in (429, 529)
                if not limited and not (safe_retry and e.code in (409, 500, 502, 503, 504)):
                    raise RuntimeError(f"Notion returned HTTP {e.code} on {method} {path.split('/')[0]}. "
                                       "Check access and schema. Preview before retrying.") from None
                delay = int(e.headers.get("Retry-After", 2**attempt))
            except (URLError, TimeoutError, ConnectionError):
                if not safe_retry:
                    raise RuntimeError("Write outcome unknown. Re-run preview to reconcile.") from None
                delay = 2**attempt
            if attempt < 4:
                time.sleep(delay)
        raise RuntimeError("Notion unavailable after retries. Re-run preview.")

    def rows(self, source):
        body = {"page_size": 100}
        while True:
            page = self.request(f"data_sources/{source}/query", "POST", body)
            yield from page["results"]
            if not page["has_more"]:
                return
            cursor = page.get("next_cursor")
            if not cursor or cursor == body.get("start_cursor"):
                raise RuntimeError("Incomplete Notion query.")
            body["start_cursor"] = cursor

    def create(self, source, properties):
        return self.request("pages", "POST", {"parent": {"type": "data_source_id",
                                                          "data_source_id": source},
                                              "properties": properties})

    def ensure_view(self, page_id):
        # Only needed while onboarding a new book. Do not create a second linked view
        # after a partially completed run.
        children = self.request(f"blocks/{page_id}/children?page_size=100")
        for child in children["results"]:
            if child["type"] == "child_database":
                views = self.request("views?database_id=" + child["id"])
                if any(v.get("data_source_id") == self.highlights for v in views["results"]):
                    return
        if children["has_more"]:
            raise RuntimeError("Review this book's existing views before adding another.")
        self.request("views", "POST", {
            "type": "table", "name": "My highlights", "data_source_id": self.highlights,
            "create_database": {"parent": {"type": "page_id", "page_id": page_id},
                                "show_data_source_title": False},
            "filter": {"property": "Book", "relation": {"contains": page_id}},
            "sorts": [{"property": "Highlighted On", "direction": "ascending"}],
        })

    def patch(self, page_id, properties):
        self.request(f"pages/{page_id}", "PATCH", {"properties": properties})


def check_schema(schema, expected):
    for name, kind in expected.items():
        if schema.get(name, {}).get("type") != kind:
            raise RuntimeError(f"Missing or incompatible property {name}. "
                               "Check that the Notion integration has access to both databases.")


def sync(api, clips, aliases, apply=False):
    counts = Counter(imported=0, skipped=0, review=0)
    existing, candidates, passages, grouped = (defaultdict(list) for _ in range(4))
    for row in api.rows(api.books):
        props = row["properties"]
        bid = plain(props["Kindle Book ID"])
        if bid:
            existing[bid].append(row)
        name, author = plain(props["Book Name"]) or plain(props["Title"]), plain(props["Author"])
        if name:
            candidate = book_for(f"{name} ({author})" if author else name, aliases)
            candidates[folded(candidate.title)].append((candidate, row))
    for row in api.rows(api.highlights):
        cid = plain(row["properties"]["Kindle ID"])
        if cid:
            passages[cid].append(row)
    for clip in clips:
        grouped[clip.book.id].append(clip)

    for bid, entries in grouped.items():
        book = entries[0].book
        matches = existing[bid]
        if not matches and candidates[folded(book.title)]:
            possible = candidates[folded(book.title)]
            same = [r for b, r in possible if b.id == bid and not plain(r["properties"]["Kindle Book ID"])]
            if len(same) != 1:
                review(entries[0].record, "book title has an ambiguous match in Notion")
                counts["review"] += len(entries)
                continue
            matches = same
        if len(matches) > 1 or (not matches and any(passages[e.id] for e in entries)):
            review(entries[0].record, "duplicate book ID or missing book relation")
            counts["review"] += len(entries)
            continue
        row = matches[0] if matches else None
        if not row:
            counts["new books"] += 1
            if apply:
                row = api.create(api.books, {"Kindle Book ID": rich(bid), "Title": rich(book.title, "title"),
                                             "Author": rich(book.author), "Book Name": rich(book.title)})
        page_id = row["id"] if row else None
        pending = []
        for clip in entries:
            hits = passages[clip.id]
            if not hits:
                pending.append(clip)
            elif len(hits) == 1 and agrees(hits[0], clip, page_id):
                counts["skipped"] += 1
            else:
                review(clip.record, "duplicate ID in Notion" if len(hits) > 1 else
                       "passage, position, timestamp or book differs in Notion")
                counts["review"] += 1
        if not apply:
            counts["would import"] += len(pending)
            continue
        props = row["properties"]
        first = not props["Last Synced"]["date"] or not plain(props["Kindle Book ID"])
        if first:
            api.ensure_view(page_id)
        for clip in pending:
            saved = api.create(api.highlights, clip_properties(clip, page_id))
            if plain(saved["properties"]["Kindle ID"]) != clip.id or not agrees(saved, clip, page_id):
                raise RuntimeError("A created passage needs review. Re-run preview.")
            counts["imported"] += 1
        if first or pending:
            api.patch(page_id, {"Kindle Book ID": rich(bid),
                                "Last Synced": {"date": {"start": datetime.now(LOCAL_TIME).date().isoformat()}}})
    return counts
