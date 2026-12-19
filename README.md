# Kindle to Notion

The importer reads Kindle highlights and notes from 2022 onward. It adds new
passages to **Highlights**, linked to **Books**. Bookmarks and earlier entries
stay in the export. Old quote blocks remain on the book pages for reference.

**Privacy** — This repository is public. Committed exports and their history
are public too. To keep new reading private, run locally with a file outside
the repository. Keep tokens in environment variables or GitHub Actions secrets.

## Run an import

Use Python 3.11+ with the system time zone database and a full Git checkout.
There are no package dependencies.

```sh
python3 -m unittest -v
python3 kindle.py
python3 kindle.py "/path/to/My Clippings.txt" --dry-run
python3 kindle.py "/path/to/My Clippings.txt" --apply
```

The default command only checks the local export. Preview reads both Notion
databases. Apply imports unambiguous additions and keeps existing passages,
favorites, thoughts, tags, ratings and reading history intact. A repeat with
unchanged input makes no writes. An exit code of 2 indicates records needing
review. Exit code 1 indicates an operational failure.

In GitHub Actions, **Sync Kindle Highlights** runs automatically on changes
to `My Clippings.txt` on `main`. **Run workflow** defaults to preview. Select
apply to import manually. The job summary contains counts only. Use a single
writer at a time, including when running locally.

## Connection

Set the repository variable `BOOK_DB_ID` to the Books database ID and the
secret `NOTION_API_KEY` to the Notion integration token. For local commands,
use environment variables with the same names. Grant the integration read,
insert and update access to both Books and Highlights in Notion. The importer
discovers Highlights through the reciprocal relation. Set the optional local
`HIGHLIGHTS_DATA_SOURCE_ID` to require a specific destination.

| Database | Required properties |
| --- | --- |
| Books | Title (title), Book Name, Author and Kindle Book ID (text), Last Synced (date), Highlights (relation) |
| Highlights | Passage (title), Kindle ID and Page / Location (text), Type (Highlight or Note), Highlighted On (date), Book (relation back to Books) |

A book's live highlight count sums 1 for each Highlight and 0 for each Note.
Manual fields in either database are independent of the importer.

## Matching and recovery

- Keep the original file format and accents. English and German metadata are
  supported. Kindle wall-clock times use Europe/Sarajevo. The ID uses the book,
  kind and exact timestamp. Passage and position differences require review.
- Map an unusual export header in `aliases.json` to a title and author pair.
  Leave unknown authors blank. Keep the same canonical identity for future
  exports. Display titles in Notion can change independently.
- Revision `820d3f7` supplies the original spelling and positions for previous
  imports. The importer only uses matching records from that revision.
  A shallow checkout can use `--original /path/to/original.txt` instead.
- For local inspection, use `--export .kindle-private/entries.json` after
  creating that ignored directory. The file must be new. Never commit exports,
  migration snapshots or logs with private reading data.
- When a record needs review, the log gives its number and a reason. Count
  from 1, including bookmarks. A missing source entry never deletes a page. After a
  timeout, run preview before applying again. Existing IDs allow a partial
  import to resume. If access fails, check the Connections menu of **both**
  databases and confirm that the same integration has access.
