"""Grokermes Memory Vault provider for Hermes Agent.

Local-first, source-preserving memory for large documents and long-running
assistant relationships. The core idea is intentionally boring:

- keep raw sources intact;
- index chunks with SQLite FTS5;
- inject only relevant snippets;
- make summaries replaceable and source-grounded.

Install by copying this directory to:
  $HERMES_HOME/plugins/grokermes-memory-vault
and setting:
  memory.provider: grokermes-memory-vault
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider
from hermes_cli.config import cfg_get
from tools.registry import tool_error

logger = logging.getLogger(__name__)

PLUGIN_NAME = "grokermes-memory-vault"
DEFAULT_VAULT_DIR = "memory-vault"
MAX_SOURCE_BYTES = 5 * 1024 * 1024
CHUNK_CHARS = 1800
CHUNK_OVERLAP = 220

SECRET_NAME_RE = re.compile(
    r"(^|[._-])(env|secret|secrets|token|tokens|auth|credential|credentials|key|keys|password|passwd)([._-]|$)",
    re.IGNORECASE,
)
TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".json", ".jsonl", ".yaml", ".yml",
    ".toml", ".csv", ".tsv", ".log", ".xml", ".html", ".htm",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_slug(value: str, fallback: str = "source") -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (value or "").strip()).strip(".-_")
    return slug[:120] or fallback


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _is_secret_path(path: Path) -> bool:
    parts = [p for p in path.parts if p not in {os.sep, ""}]
    return any(SECRET_NAME_RE.search(part) for part in parts)


def _read_text_file(path: Path) -> str:
    data = path.read_bytes()
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError(f"Refusing to ingest files over {MAX_SOURCE_BYTES} bytes: {path}")
    if path.suffix.lower() not in TEXT_EXTENSIONS:
        # Try only if it decodes as text. The explicit allowlist keeps binary
        # attachment accidents out of the vault.
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Unsupported non-text file type: {path.suffix or '(none)'}") from exc
    return data.decode("utf-8", errors="replace")


def _chunk_text(text: str, chunk_chars: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []
    chunks: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        end = min(i + chunk_chars, n)
        # Prefer splitting near paragraph/sentence boundaries.
        if end < n:
            window = text[i:end]
            split_at = max(window.rfind("\n\n"), window.rfind(". "), window.rfind("\n"))
            if split_at > chunk_chars * 0.45:
                end = i + split_at + (2 if window[split_at:split_at + 2] == "\n\n" else 1)
        chunk = text[i:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= n:
            break
        i = max(end - overlap, i + 1)
    return chunks


@dataclass
class VaultPaths:
    root: Path
    sources: Path
    daily: Path
    summaries: Path
    facts: Path
    state: Path
    archive: Path
    db: Path


def _load_plugin_config() -> dict:
    try:
        from hermes_constants import get_hermes_home
        import yaml

        config_path = get_hermes_home() / "config.yaml"
        if not config_path.exists():
            return {}
        with open(config_path, encoding="utf-8-sig") as fh:
            all_config = yaml.safe_load(fh) or {}
        return cfg_get(all_config, "plugins", PLUGIN_NAME, default={}) or {}
    except Exception:
        return {}


class GrokermesMemoryVaultProvider(MemoryProvider):
    """Profile-scoped Markdown vault plus SQLite FTS5 retrieval."""

    def __init__(self, config: Optional[dict] = None):
        self._config = config or _load_plugin_config()
        self._paths: Optional[VaultPaths] = None
        self._conn: Optional[sqlite3.Connection] = None
        self._session_id = ""
        self._lock = threading.RLock()
        self._sync_thread: Optional[threading.Thread] = None

    @property
    def name(self) -> str:
        return PLUGIN_NAME

    def is_available(self) -> bool:
        return True

    def get_config_schema(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": "vault_dir",
                "description": "Vault directory relative to HERMES_HOME, or an absolute path",
                "default": DEFAULT_VAULT_DIR,
            },
            {
                "key": "auto_log_turns",
                "description": "Append completed turns to daily Markdown logs",
                "default": "true",
                "choices": ["true", "false"],
            },
            {
                "key": "prefetch_limit",
                "description": "Number of relevant vault snippets to inject before each turn",
                "default": "5",
            },
        ]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        try:
            import yaml

            config_path = Path(hermes_home) / "config.yaml"
            existing = {}
            if config_path.exists():
                existing = yaml.safe_load(config_path.read_text(encoding="utf-8-sig")) or {}
            existing.setdefault("plugins", {})
            existing["plugins"][PLUGIN_NAME] = values
            config_path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")
        except Exception as exc:
            logger.warning("Grokermes save_config failed: %s", exc)

    def initialize(self, session_id: str, **kwargs) -> None:
        hermes_home = Path(str(kwargs.get("hermes_home") or "")).expanduser()
        if not str(hermes_home):
            from hermes_constants import get_hermes_home
            hermes_home = get_hermes_home()

        vault_dir = str(self._config.get("vault_dir") or DEFAULT_VAULT_DIR).strip()
        root = Path(vault_dir).expanduser()
        if not root.is_absolute():
            root = hermes_home / root

        self._paths = VaultPaths(
            root=root,
            sources=root / "sources",
            daily=root / "daily",
            summaries=root / "summaries",
            facts=root / "facts",
            state=root / "state",
            archive=root / "archive",
            db=root / "vault.db",
        )
        for p in [
            self._paths.root, self._paths.sources, self._paths.daily,
            self._paths.summaries, self._paths.facts, self._paths.state,
            self._paths.archive,
        ]:
            p.mkdir(parents=True, exist_ok=True)
        self._write_readme_if_missing()

        self._conn = sqlite3.connect(str(self._paths.db), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()
        self._session_id = session_id

    def system_prompt_block(self) -> str:
        root = self._paths.root if self._paths else "(not initialized)"
        return (
            "# Grokermes Memory Vault\n"
            f"Active local source-preserving vault: {root}\n"
            "Use memory_vault(search/read/ingest/append/doctor) for large documents, "
            "project context, past notes, and source-grounded recall. Before asking a "
            "user to repeat information that may be in prior documents or conversations, "
            "search the vault and session_search first. Raw sources are authoritative; "
            "summaries are convenience views."
        )

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not query or not self._conn:
            return ""
        try:
            limit = int(self._config.get("prefetch_limit", 5))
        except Exception:
            limit = 5
        results = self._search(query, limit=max(1, min(limit, 8)))
        if not results:
            return ""
        lines = ["## Grokermes Memory Vault Recall"]
        for r in results:
            snippet = (r.get("snippet") or r.get("content") or "").replace("\n", " ")
            if len(snippet) > 420:
                snippet = snippet[:417].rstrip() + "..."
            lines.append(
                f"- source_id={r['source_id']} chunk={r['chunk_index']} "
                f"title={r.get('title') or ''}: {snippet}"
            )
        return "\n".join(lines)

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "") -> None:
        if not self._bool_config("auto_log_turns", True):
            return

        def _worker() -> None:
            try:
                self._append_turn(user_content, assistant_content, session_id=session_id)
            except Exception as exc:
                logger.debug("Grokermes sync_turn failed: %s", exc)

        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=1.0)
        self._sync_thread = threading.Thread(target=_worker, daemon=True, name="grokermes-sync-turn")
        self._sync_thread.start()

    def on_pre_compress(self, messages: List[Dict[str, Any]]) -> str:
        if not messages:
            return ""
        text = "\n".join(str(m.get("content", ""))[:500] for m in messages[-6:])
        matches = self._search(text, limit=4) if text else []
        if not matches:
            return ""
        lines = ["Grokermes Memory Vault context to preserve:"]
        for r in matches:
            snippet = (r.get("snippet") or r.get("content") or "").replace("\n", " ")
            lines.append(f"- {r.get('title') or 'source'}: {snippet[:280]}")
        return "\n".join(lines)

    def on_memory_write(self, action: str, target: str, content: str, metadata: Optional[dict] = None) -> None:
        if action != "add" or not content:
            return
        try:
            self._add_fact(content, category=f"builtin_{target}", tags="builtin-memory")
        except Exception as exc:
            logger.debug("Grokermes memory mirror failed: %s", exc)

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [MEMORY_VAULT_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if tool_name != "memory_vault":
            return tool_error(f"Unknown tool: {tool_name}")
        try:
            action = args.get("action")
            if action == "ingest":
                return _json(self._ingest(args))
            if action == "search":
                query = str(args.get("query") or "").strip()
                if not query:
                    return tool_error("query is required for search")
                return _json({"results": self._search(query, limit=int(args.get("limit") or 8))})
            if action == "read":
                return _json(self._read(args))
            if action == "append":
                return _json(self._append_note(args))
            if action == "list":
                return _json({"sources": self._list_sources(limit=int(args.get("limit") or 20))})
            if action == "doctor":
                return _json(self._doctor())
            if action == "pin":
                return _json(self._pin(args))
            return tool_error("Unknown action. Use ingest, search, read, append, list, doctor, or pin.")
        except Exception as exc:
            return tool_error(str(exc))

    def shutdown(self) -> None:
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=2.0)
        if self._conn:
            self._conn.close()
        self._conn = None

    # -- internals ---------------------------------------------------------

    def _bool_config(self, key: str, default: bool) -> bool:
        value = self._config.get(key, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    def _init_db(self) -> None:
        assert self._conn is not None
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    path TEXT NOT NULL,
                    original_path TEXT,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    tags TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY,
                    source_id INTEGER NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(source_id) REFERENCES sources(id) ON DELETE CASCADE
                )
                """
            )
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    content,
                    title UNINDEXED,
                    source_id UNINDEXED,
                    chunk_index UNINDEXED
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY,
                    content TEXT NOT NULL,
                    category TEXT,
                    tags TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )

    def _write_readme_if_missing(self) -> None:
        assert self._paths is not None
        readme = self._paths.root / "README.md"
        if readme.exists():
            return
        readme.write_text(
            "# Grokermes Memory Vault\n\n"
            "Local source-preserving memory for Hermes agents.\n\n"
            "- `sources/`: raw ingested documents, copied intact.\n"
            "- `daily/`: append-only conversation and operator notes.\n"
            "- `summaries/`: replaceable summaries.\n"
            "- `facts/`: durable fact notes.\n"
            "- `vault.db`: SQLite metadata and FTS5 search index.\n\n"
            "Raw sources are authoritative. Summaries are convenience views.\n",
            encoding="utf-8",
        )

    def _ingest(self, args: Dict[str, Any]) -> Dict[str, Any]:
        assert self._paths is not None and self._conn is not None
        source_path = str(args.get("source_path") or "").strip()
        content = args.get("content")
        title = str(args.get("title") or "").strip()
        tags = str(args.get("tags") or "").strip()

        if not source_path and not content:
            raise ValueError("Provide source_path or content.")

        original_path = ""
        if source_path:
            path = Path(source_path).expanduser().resolve(strict=True)
            if _is_secret_path(path):
                raise ValueError(f"Refusing to ingest probable secret path: {path}")
            text = _read_text_file(path)
            original_path = str(path)
            title = title or path.name
            suffix = path.suffix or ".txt"
            raw = text.encode("utf-8")
        else:
            text = str(content or "")
            if not text.strip():
                raise ValueError("content is empty")
            title = title or f"note-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            suffix = ".md"
            raw = text.encode("utf-8")
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError(f"Refusing to ingest content over {MAX_SOURCE_BYTES} bytes.")

        sha = _sha256_bytes(raw)
        day_dir = self._paths.sources / datetime.now().strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        stored_name = f"{datetime.now().strftime('%H%M%S')}-{_safe_slug(title)}{suffix}"
        stored_path = day_dir / stored_name
        stored_path.write_text(text, encoding="utf-8")

        chunks = _chunk_text(text)
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO sources(title, kind, path, original_path, sha256, size_bytes, tags, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (title, "document", str(stored_path), original_path, sha, len(raw), tags, now, now),
            )
            source_id = int(cur.lastrowid)
            for idx, chunk in enumerate(chunks):
                self._conn.execute(
                    "INSERT INTO chunks(source_id, chunk_index, content, created_at) VALUES (?, ?, ?, ?)",
                    (source_id, idx, chunk, now),
                )
                self._conn.execute(
                    "INSERT INTO chunks_fts(content, title, source_id, chunk_index) VALUES (?, ?, ?, ?)",
                    (chunk, title, source_id, idx),
                )
        self._rewrite_index()
        return {
            "status": "ingested",
            "source_id": source_id,
            "title": title,
            "path": str(stored_path),
            "sha256": sha,
            "size_bytes": len(raw),
            "chunks": len(chunks),
        }

    def _search(self, query: str, limit: int = 8) -> List[Dict[str, Any]]:
        if not self._conn:
            return []
        query = query.strip()
        if not query:
            return []
        # FTS query syntax is sharp; use a safe OR query over terms.
        terms = re.findall(r"[A-Za-z0-9_/-]{2,}", query)[:12]
        if not terms:
            return []
        fts_query = " OR ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in terms)
        rows = self._conn.execute(
            """
            SELECT
                f.source_id,
                f.chunk_index,
                f.title,
                snippet(chunks_fts, 0, '[', ']', ' ... ', 28) AS snippet,
                c.content,
                s.path,
                bm25(chunks_fts) AS rank
            FROM chunks_fts f
            JOIN chunks c ON c.source_id = CAST(f.source_id AS INTEGER)
                         AND c.chunk_index = CAST(f.chunk_index AS INTEGER)
            JOIN sources s ON s.id = c.source_id
            WHERE chunks_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_query, max(1, min(int(limit), 25))),
        ).fetchall()
        return [dict(r) for r in rows]

    def _read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        assert self._conn is not None
        source_id = args.get("source_id")
        chunk_index = args.get("chunk_index")
        max_chars = int(args.get("max_chars") or 6000)
        if source_id is None:
            raise ValueError("source_id is required")
        source = self._conn.execute("SELECT * FROM sources WHERE id = ?", (int(source_id),)).fetchone()
        if not source:
            raise ValueError(f"No source with id={source_id}")
        if chunk_index is not None:
            chunk = self._conn.execute(
                "SELECT * FROM chunks WHERE source_id = ? AND chunk_index = ?",
                (int(source_id), int(chunk_index)),
            ).fetchone()
            if not chunk:
                raise ValueError(f"No chunk {chunk_index} for source {source_id}")
            text = str(chunk["content"])
        else:
            text = Path(str(source["path"])).read_text(encoding="utf-8", errors="replace")
        if len(text) > max_chars:
            text = text[:max_chars].rstrip() + "\n...[truncated]"
        return {
            "source": dict(source),
            "chunk_index": chunk_index,
            "content": text,
        }

    def _append_note(self, args: Dict[str, Any]) -> Dict[str, Any]:
        assert self._paths is not None
        note = str(args.get("content") or "").strip()
        if not note:
            raise ValueError("content is required")
        title = str(args.get("title") or "Operator note").strip()
        tags = str(args.get("tags") or "").strip()
        date = datetime.now().strftime("%Y-%m-%d")
        path = self._paths.daily / f"{date}.md"
        entry = f"\n\n## {_utc_now()} - {title}\n\n{note}\n"
        if tags:
            entry += f"\nTags: {tags}\n"
        with self._lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(entry)
        return self._ingest({"source_path": str(path), "title": f"Daily log {date}", "tags": f"daily,{tags}".strip(",")})

    def _append_turn(self, user_content: str, assistant_content: str, *, session_id: str = "") -> None:
        if not self._paths:
            return
        date = datetime.now().strftime("%Y-%m-%d")
        path = self._paths.daily / f"{date}.md"
        entry = (
            f"\n\n## Turn {_utc_now()}\n\n"
            f"Session: {session_id or self._session_id}\n\n"
            f"### User\n\n{str(user_content).strip()}\n\n"
            f"### Assistant\n\n{str(assistant_content).strip()}\n"
        )
        with self._lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(entry)

    def _add_fact(self, content: str, *, category: str = "general", tags: str = "") -> None:
        assert self._conn is not None
        with self._conn:
            self._conn.execute(
                "INSERT INTO facts(content, category, tags, created_at) VALUES (?, ?, ?, ?)",
                (content.strip(), category, tags, _utc_now()),
            )

    def _list_sources(self, limit: int = 20) -> List[Dict[str, Any]]:
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM sources ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        return [dict(r) for r in rows]

    def _doctor(self) -> Dict[str, Any]:
        assert self._paths is not None and self._conn is not None
        issues: List[str] = []
        counts = {
            "sources": self._conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
            "chunks": self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
            "facts": self._conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0],
        }
        for row in self._conn.execute("SELECT id, path, sha256 FROM sources").fetchall():
            path = Path(str(row["path"]))
            if not path.exists():
                issues.append(f"source_id={row['id']} missing file: {path}")
                continue
            current_sha = _sha256_bytes(path.read_bytes())
            if current_sha != row["sha256"]:
                issues.append(f"source_id={row['id']} checksum mismatch: {path}")
        return {
            "status": "ok" if not issues else "needs_attention",
            "vault_root": str(self._paths.root),
            "db": str(self._paths.db),
            "counts": counts,
            "issues": issues,
        }

    def _pin(self, args: Dict[str, Any]) -> Dict[str, Any]:
        assert self._paths is not None
        hermes_home = self._paths.root.parent
        memory_path = hermes_home / "memories" / "MEMORY.md"
        memory_path.parent.mkdir(parents=True, exist_ok=True)
        pointer = (
            "Grokermes Memory Vault active: search/read before asking the user to repeat "
            f"large documents or prior context. Vault root: {self._paths.root}. "
            "Raw sources are authoritative; summaries are convenience views."
        )
        content = memory_path.read_text(encoding="utf-8", errors="replace") if memory_path.exists() else ""
        if pointer not in content:
            if content.strip():
                content = content.rstrip() + "\n§\n" + pointer + "\n"
            else:
                content = pointer + "\n"
            memory_path.write_text(content, encoding="utf-8")
        return {"status": "pinned", "path": str(memory_path), "pointer": pointer}

    def _rewrite_index(self) -> None:
        if not self._paths or not self._conn:
            return
        sources = self._list_sources(limit=500)
        lines = [
            "# Grokermes Memory Vault Index",
            "",
            f"Updated: {_utc_now()}",
            "",
        ]
        for s in sources:
            lines.append(
                f"- id={s['id']} title={s['title']} bytes={s['size_bytes']} "
                f"sha256={s['sha256'][:12]} path={s['path']}"
            )
        (self._paths.root / "index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


MEMORY_VAULT_SCHEMA = {
    "name": "memory_vault",
    "description": (
        "Source-preserving long-term memory vault for large documents, notes, and prior context. "
        "Use this before asking the user to repeat information that may exist in uploaded files, "
        "project docs, daily notes, or past long-running work. Raw sources are authoritative."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["ingest", "search", "read", "append", "list", "doctor", "pin"],
                "description": "Vault action to perform.",
            },
            "source_path": {
                "type": "string",
                "description": "Local text/Markdown/JSON/YAML/CSV file path to ingest. Secret-looking paths are refused.",
            },
            "content": {
                "type": "string",
                "description": "Text content for ingest or append.",
            },
            "title": {
                "type": "string",
                "description": "Human title for a source or note.",
            },
            "tags": {
                "type": "string",
                "description": "Comma-separated tags.",
            },
            "query": {
                "type": "string",
                "description": "Search query.",
            },
            "source_id": {
                "type": "integer",
                "description": "Source id from search/list results.",
            },
            "chunk_index": {
                "type": "integer",
                "description": "Optional chunk index to read.",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum result count.",
            },
            "max_chars": {
                "type": "integer",
                "description": "Maximum characters returned by read.",
            },
        },
        "required": ["action"],
    },
}


def register(ctx) -> None:
    """Hermes plugin entry point."""
    ctx.register_memory_provider(GrokermesMemoryVaultProvider())
