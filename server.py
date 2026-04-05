"""GoodNotes MCP Server — reads handwritten notes from GoodNotes SQLite databases."""

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

# --- Configuration ---
DEFAULT_DB_DIR = os.path.expanduser(
    "~/Library/Containers/com.goodnotesapp.x/Data/Library/Databases"
)
DB_DIR = os.environ.get("GOODNOTES_DB_DIR", DEFAULT_DB_DIR)
TRACKING_FILE = os.environ.get(
    "GOODNOTES_TRACKING_FILE",
    os.path.expanduser("~/.goodnotes-mcp/processed.json"),
)

PROJECTION_DB = os.path.join(DB_DIR, "projection.sqlite")
FTS_DB = os.path.join(DB_DIR, "fts.sqlite")

mcp = FastMCP("goodnotes")


# --- Helpers ---


def _connect_ro(db_path: str) -> sqlite3.Connection:
    """Open a read-only SQLite connection."""
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _clean_ocr_text(raw: str, max_candidates: int = 3) -> str:
    """Clean GoodNotes OCR text.

    Raw format: "Temple┋Tomple┋temple┋Temle✢Voice┋Voica"
    - ✢ separates word groups
    - ┋ separates candidates within a group
    - Spaces and newlines between groups are whitespace

    Returns cleaned text with top N candidates per word:
    "Temple|Tomple|temple Voice|Voica"
    """
    if not raw or not raw.strip():
        return ""

    groups = re.split(r"✢", raw)
    words = []

    for group in groups:
        group = group.strip()
        if not group:
            continue

        candidates = [c.strip() for c in group.split("┋") if c.strip()]

        # Filter out noise (single special chars, circled numbers, arrows)
        candidates = [
            c
            for c in candidates
            if len(c) > 0
            and not re.match(
                r"^[┋✢↑↓←→⑪⑭⑮⑯①②③④⑤⑥⑦⑧⑨⑩\s.,:;!?\-=~·>)(^\[\]]+$", c
            )
        ]

        if not candidates:
            continue

        top = candidates[:max_candidates]

        if len(top) == 1:
            words.append(top[0])
        else:
            words.append("|".join(top))

    return " ".join(words)


def _load_tracking() -> dict:
    """Load the processing tracking file."""
    if os.path.exists(TRACKING_FILE):
        with open(TRACKING_FILE, "r") as f:
            return json.load(f)
    return {"processed_pages": {}, "last_run": None}


def _save_tracking(data: dict) -> None:
    """Save the processing tracking file atomically."""
    os.makedirs(os.path.dirname(TRACKING_FILE), exist_ok=True)
    tmp = TRACKING_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, TRACKING_FILE)


def _content_hash(text: str) -> str:
    """Generate a short hash of content for change detection."""
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# --- Tools ---


@mcp.tool()
def list_notebooks() -> str:
    """List all GoodNotes notebooks with their names, IDs, page counts, and last modified dates.

    Filters out templates (documents with epoch-zero timestamps).
    Returns a formatted list of user notebooks sorted by last modified date.
    """
    conn_proj = _connect_ro(PROJECTION_DB)
    conn_fts = _connect_ro(FTS_DB)
    try:
        docs = conn_fts.execute(
            """SELECT dm.document_id, dm.name, dm.last_modified, dm.is_deleted
               FROM document_meta dm
               WHERE dm.last_modified != '1970-01-01 00:00:00.000'
                 AND (dm.is_deleted = 0 OR dm.is_deleted IS NULL)
               ORDER BY dm.last_modified DESC"""
        ).fetchall()

        page_counts = {}
        for row in conn_proj.execute(
            "SELECT document_id, COUNT(*) as cnt FROM pages WHERE deleted=0 GROUP BY document_id"
        ).fetchall():
            page_counts[row["document_id"]] = row["cnt"]

        results = []
        for doc in docs:
            doc_id = doc["document_id"]
            results.append(
                f"- **{doc['name']}** (id: `{doc_id}`, "
                f"pages: {page_counts.get(doc_id, 0)}, "
                f"modified: {doc['last_modified']})"
            )

        if not results:
            return "No notebooks found. Is GoodNotes synced to this Mac?"

        return f"Found {len(results)} notebooks:\n\n" + "\n".join(results)
    finally:
        conn_proj.close()
        conn_fts.close()


@mcp.tool()
def read_notebook(notebook_id: str, page_start: int = 1, page_end: int = 0) -> str:
    """Read OCR text from a GoodNotes notebook.

    Returns the handwriting-recognized text for each page, with multiple word
    candidates separated by | so Claude can pick the best word from context.

    Args:
        notebook_id: The document UUID from list_notebooks
        page_start: First page to read (1-indexed, default: 1)
        page_end: Last page to read (0 = all pages, default: 0)
    """
    conn_proj = _connect_ro(PROJECTION_DB)
    conn_fts = _connect_ro(FTS_DB)
    try:
        doc = conn_fts.execute(
            "SELECT name FROM document_meta WHERE document_id = ?",
            (notebook_id,),
        ).fetchone()
        if not doc:
            return f"Notebook {notebook_id} not found."

        # position is zero-padded TEXT ("0000","0001",...) — sorts correctly
        pages = conn_proj.execute(
            """SELECT id, position FROM pages
               WHERE document_id = ? AND deleted = 0
               ORDER BY position""",
            (notebook_id,),
        ).fetchall()

        if not pages:
            return f"Notebook '{doc['name']}' has no pages."

        if page_end > 0:
            pages = pages[page_start - 1 : page_end]
        elif page_start > 1:
            pages = pages[page_start - 1 :]

        output = [f"# {doc['name']}\n"]

        for i, page in enumerate(pages, start=page_start):
            row = conn_fts.execute(
                """SELECT text FROM annotation_text_content
                   WHERE page_id = ? AND priority = 'primary'""",
                (page["id"],),
            ).fetchone()

            if row and row["text"]:
                cleaned = _clean_ocr_text(row["text"])
                if cleaned:
                    output.append(f"## Page {i}\n{cleaned}\n")
                else:
                    output.append(f"## Page {i}\n*(no readable text)*\n")
            else:
                output.append(f"## Page {i}\n*(empty page)*\n")

        return "\n".join(output)
    finally:
        conn_proj.close()
        conn_fts.close()


@mcp.tool()
def read_page(notebook_id: str, page_number: int) -> str:
    """Read OCR text from a single page of a GoodNotes notebook.

    Args:
        notebook_id: The document UUID
        page_number: Page number (1-indexed)
    """
    return read_notebook(notebook_id, page_start=page_number, page_end=page_number)


@mcp.tool()
def search_notes(query: str) -> str:
    """Search across all handwritten notes using case-insensitive text search.

    Splits multi-word queries so each word is matched independently — necessary
    because GoodNotes OCR stores words in separate groups delimited by special chars.

    Args:
        query: Search term (each word matched independently, case-insensitive)
    """
    conn_fts = _connect_ro(FTS_DB)
    try:
        words = query.strip().split()
        if not words:
            return "Empty search query."

        where_clauses = []
        params: list[str] = []
        for word in words:
            where_clauses.append("atc.text LIKE ?")
            params.append(f"%{word}%")

        where_sql = " AND ".join(where_clauses)

        results = conn_fts.execute(
            f"""SELECT atc.page_id, atc.text, pm.document_id
               FROM annotation_text_content atc
               JOIN page_meta pm ON atc.page_id = pm.page_id
               WHERE {where_sql}
                 AND atc.priority = 'primary'
                 AND (pm.is_doc_deleted = 0 OR pm.is_doc_deleted IS NULL)
                 AND (pm.is_page_deleted = 0 OR pm.is_page_deleted IS NULL)
               LIMIT 20""",
            params,
        ).fetchall()

        if not results:
            return f"No results for '{query}'."

        by_doc: dict[str, list[str]] = {}
        for r in results:
            doc_id = r["document_id"]
            if doc_id not in by_doc:
                by_doc[doc_id] = []
            by_doc[doc_id].append(_clean_ocr_text(r["text"])[:200])

        output = [
            f"Found {len(results)} matches across {len(by_doc)} notebooks:\n"
        ]
        for doc_id, texts in by_doc.items():
            doc = conn_fts.execute(
                "SELECT name FROM document_meta WHERE document_id = ?",
                (doc_id,),
            ).fetchone()
            name = doc["name"] if doc else doc_id
            output.append(f"### {name}")
            for t in texts[:3]:
                output.append(f"  > {t}...")
            output.append("")

        return "\n".join(output)
    finally:
        conn_fts.close()


@mcp.tool()
def get_unprocessed() -> str:
    """Get notebooks and pages that haven't been processed yet or changed since last processing.

    Compares the tracking file against current FTS index to find new/changed content.
    """
    tracking = _load_tracking()
    processed = tracking.get("processed_pages", {})

    conn_fts = _connect_ro(FTS_DB)
    try:
        pages_with_text = conn_fts.execute(
            """SELECT atc.page_id, atc.text, pm.document_id
               FROM annotation_text_content atc
               JOIN page_meta pm ON atc.page_id = pm.page_id
               WHERE atc.text IS NOT NULL AND atc.text != ''
                 AND atc.priority = 'primary'
                 AND (pm.is_doc_deleted = 0 OR pm.is_doc_deleted IS NULL)
                 AND (pm.is_page_deleted = 0 OR pm.is_page_deleted IS NULL)"""
        ).fetchall()

        unprocessed: dict[str, dict] = {}
        for row in pages_with_text:
            page_id = row["page_id"]
            doc_id = row["document_id"]
            content_h = _content_hash(row["text"])

            prev = processed.get(page_id)
            if prev and prev.get("hash") == content_h:
                continue

            if doc_id not in unprocessed:
                doc = conn_fts.execute(
                    "SELECT name FROM document_meta WHERE document_id = ?",
                    (doc_id,),
                ).fetchone()
                unprocessed[doc_id] = {
                    "name": doc["name"] if doc else doc_id,
                    "pages": [],
                }
            unprocessed[doc_id]["pages"].append(page_id)

        if not unprocessed:
            last = tracking.get("last_run", "never")
            return f"All caught up! No new handwritten notes since last processing ({last})."

        total = sum(len(d["pages"]) for d in unprocessed.values())
        output = [
            f"Found {total} unprocessed pages across {len(unprocessed)} notebooks:\n"
        ]
        for doc_id, info in unprocessed.items():
            output.append(
                f"- **{info['name']}**: {len(info['pages'])} new/changed pages"
            )

        output.append(f"\nLast processed: {tracking.get('last_run', 'never')}")
        return "\n".join(output)
    finally:
        conn_fts.close()


@mcp.tool()
def mark_processed(notebook_id: str, page_ids: str) -> str:
    """Mark pages as processed after they've been written to Obsidian.

    Args:
        notebook_id: The document UUID
        page_ids: Comma-separated page UUIDs to mark as processed
    """
    tracking = _load_tracking()
    conn_fts = _connect_ro(FTS_DB)

    try:
        ids = [p.strip() for p in page_ids.split(",")]
        now = datetime.now(timezone.utc).isoformat()

        for page_id in ids:
            row = conn_fts.execute(
                "SELECT text FROM annotation_text_content WHERE page_id = ? AND priority = 'primary'",
                (page_id,),
            ).fetchone()

            tracking["processed_pages"][page_id] = {
                "notebook_id": notebook_id,
                "hash": _content_hash(row["text"]) if row and row["text"] else "",
                "processed_at": now,
            }

        tracking["last_run"] = now
        _save_tracking(tracking)

        return f"Marked {len(ids)} pages as processed at {now}."
    finally:
        conn_fts.close()


# --- Entry point ---

if __name__ == "__main__":
    mcp.run()
