from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import textwrap
import urllib.request
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
from hashlib import sha1
from html import escape, unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import markdown
import yaml

try:
    from openai import OpenAI
except Exception:  # pragma: no cover - optional at runtime
    OpenAI = None

try:  # pragma: no cover - optional at runtime
    from bs4 import BeautifulSoup
except Exception:
    BeautifulSoup = None

try:  # pragma: no cover - optional at runtime
    from pypdf import PdfReader
except Exception:
    PdfReader = None

WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
DUAL_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]\s*\(\[([^\]]+)\]\([^)]+\)\)")
INLINE_TAG_RE = re.compile(r"(?<!\w)#([A-Za-z][A-Za-z0-9_/\-]*)")
TOKEN_RE = re.compile(r"[a-z0-9]+")
DATE_FOLDER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}h\d{2})?$")
STOPWORD_TOKENS = {
    "about",
    "after",
    "again",
    "against",
    "being",
    "below",
    "between",
    "could",
    "document",
    "entry",
    "file",
    "from",
    "have",
    "into",
    "just",
    "like",
    "main",
    "more",
    "note",
    "notes",
    "page",
    "report",
    "section",
    "should",
    "source",
    "summary",
    "than",
    "that",
    "their",
    "there",
    "these",
    "this",
    "topic",
    "untitled",
    "using",
    "what",
    "when",
    "where",
    "which",
    "with",
    "your",
}


@dataclass
class Entry:
    id: str
    title: str
    slug: str
    source_name: str
    source_type: str
    source_path: str
    relative_path: str
    folder: str
    tags: list[str]
    aliases: list[str]
    date: str | None
    links: list[dict[str, str]]
    excerpt: str
    body: str
    frontmatter: dict[str, Any]

    def to_frontmatter(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "slug": self.slug,
            "source_name": self.source_name,
            "source_type": self.source_type,
            "source_path": self.source_path,
            "relative_path": self.relative_path,
            "folder": self.folder,
            "tags": self.tags,
            "aliases": self.aliases,
            "date": self.date,
            "links": self.links,
            "excerpt": self.excerpt,
            "frontmatter": json_safe(self.frontmatter),
        }


@dataclass
class AbsorbedArticle:
    id: str
    title: str
    slug: str
    article_type: str
    cluster_type: str
    cluster_key: str
    summary: str
    body: str
    tags: list[str]
    aliases: list[str]
    confidence: str
    source_count: int
    source_entry_ids: list[str]
    source_note_titles: list[str]
    source_paths: list[str]
    generated_with: str
    generation_error: str | None

    def to_frontmatter(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "slug": self.slug,
            "article_type": self.article_type,
            "cluster_type": self.cluster_type,
            "cluster_key": self.cluster_key,
            "summary": self.summary,
            "tags": self.tags,
            "aliases": self.aliases,
            "confidence": self.confidence,
            "source_count": self.source_count,
            "source_entry_ids": self.source_entry_ids,
            "source_note_titles": self.source_note_titles,
            "source_paths": self.source_paths,
            "generated_with": self.generated_with,
            "generation_error": self.generation_error,
        }


@dataclass
class Cluster:
    cluster_type: str
    cluster_key: str
    display_title: str
    entries: list[Entry]
    aliases: list[str]
    tags: list[str]


@dataclass
class PageRef:
    page_id: str
    title: str
    url: str
    markdown_path: str
    kind: str


@dataclass
class TopicWiki:
    slug: str
    title: str
    description: str
    tags: list[str]
    folders: list[str]
    source_names: list[str]
    source_types: list[str]


def default_absorb_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "use_llm_if_available": True,
        "model": "gpt-4.1-mini",
        "request_timeout_seconds": 12,
        "max_llm_clusters": 10,
        "max_folder_clusters": 18,
        "max_tag_clusters": 8,
        "min_folder_entries": 2,
        "min_tag_entries": 6,
        "max_entries_per_cluster": 8,
        "max_body_chars_per_entry": 1400,
        "skip_tags": [],
        "skip_source_types": ["fieldtheory_jsonl"],
    }


def default_semantic_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "use_embeddings_if_available": True,
        "model": "text-embedding-3-small",
        "dimensions": 512,
        "batch_size": 32,
        "max_body_chars": 2200,
        "exclude_source_types": ["fieldtheory_jsonl"],
        "min_similarity": 0.3,
        "query_min_similarity": 0.18,
        "max_related_neighbors": 6,
        "max_query_hits": 12,
    }


def default_obsidian_workflow() -> dict[str, Any]:
    return {
        "enabled": True,
        "vault_dir": "",
        "raw_dir_name": "raw",
        "wiki_dir_name": "wiki",
        "templates_dir_name": "templates",
        "schema_file": "CLAUDE.md",
        "use_vault_inbox": True,
        "sync_compiled_wiki": True,
    }


def load_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    config = json.loads(config_path.read_text())
    root_dir = config_path.parent.parent if config_path.parent.name == "personal_wiki" else config_path.parent
    workspace_dir = Path(config["workspace_dir"]).expanduser()
    if not workspace_dir.is_absolute():
        workspace_dir = (root_dir / workspace_dir).resolve()
    config["workspace_dir"] = str(workspace_dir)

    normalized_sources: list[dict[str, Any]] = []
    for source in config["sources"]:
        normalized = dict(source)
        normalized["name"] = source.get("name") or source.get("label") or Path(source["path"]).name
        source_path = Path(source["path"]).expanduser()
        if not source_path.is_absolute():
            source_path = (root_dir / source_path).resolve()
        normalized["path"] = str(source_path)
        normalized_sources.append(normalized)
    config["sources"] = normalized_sources

    absorb = default_absorb_config()
    absorb.update(config.get("absorb", {}))
    config["absorb"] = absorb
    semantic = default_semantic_config()
    semantic.update(config.get("semantic", {}))
    config["semantic"] = semantic
    obsidian_workflow = default_obsidian_workflow()
    obsidian_workflow.update(config.get("obsidian_workflow", {}))
    if not obsidian_workflow.get("vault_dir"):
        primary_obsidian = next((item for item in normalized_sources if item.get("type") == "obsidian"), None)
        if primary_obsidian is not None:
            obsidian_workflow["vault_dir"] = primary_obsidian["path"]
    if obsidian_workflow.get("vault_dir"):
        vault_dir = Path(str(obsidian_workflow["vault_dir"])).expanduser()
        if not vault_dir.is_absolute():
            vault_dir = (root_dir / vault_dir).resolve()
        obsidian_workflow["vault_dir"] = str(vault_dir)
    else:
        obsidian_workflow["enabled"] = False
    config["obsidian_workflow"] = obsidian_workflow

    vault_dir_value = str(obsidian_workflow.get("vault_dir") or "")
    if vault_dir_value:
        vault_dir = Path(vault_dir_value)
        for source in config["sources"]:
            if source.get("type") != "obsidian":
                continue
            if Path(source["path"]) != vault_dir:
                continue
            excludes = set(ensure_list(source.get("exclude")))
            excludes.update(
                {
                    ".obsidian/**",
                    "wiki/**",
                    "templates/**",
                    "raw/_add_log.jsonl",
                    "raw/**/*.meta.json",
                }
            )
            source["exclude"] = sorted(excludes)

    if not (obsidian_workflow.get("enabled") and obsidian_workflow.get("use_vault_inbox") and obsidian_workflow.get("vault_dir")):
        inbox_source = document_inbox_source(config)
        if not any(item["type"] == "document_tree" and Path(item["path"]) == Path(inbox_source["path"]) for item in config["sources"]):
            config["sources"].append(inbox_source)

    topic_wikis: list[dict[str, Any]] = []
    for topic in config.get("topic_wikis", []):
        normalized_topic = {
            "slug": slugify(str(topic.get("slug") or topic.get("title") or topic.get("name") or "")),
            "title": str(topic.get("title") or topic.get("name") or topic.get("slug") or "Untitled Topic").strip(),
            "description": str(topic.get("description") or "").strip(),
            "tags": sorted({tag.lower() for tag in ensure_list(topic.get("tags")) if tag.strip()}),
            "folders": ensure_list(topic.get("folders")),
            "source_names": [value.lower() for value in ensure_list(topic.get("source_names"))],
            "source_types": [value.lower() for value in ensure_list(topic.get("source_types"))],
        }
        if normalized_topic["slug"]:
            topic_wikis.append(normalized_topic)
    config["topic_wikis"] = topic_wikis
    return config


def workspace_paths(config: dict[str, Any]) -> dict[str, Path]:
    workspace = Path(config["workspace_dir"])
    workflow = config.get("obsidian_workflow", {})
    vault_dir = Path(str(workflow.get("vault_dir"))) if workflow.get("vault_dir") else None
    if vault_dir is not None:
        raw_root = vault_dir / str(workflow.get("raw_dir_name") or "raw")
        wiki_root = vault_dir / str(workflow.get("wiki_dir_name") or "wiki")
        templates_root = vault_dir / str(workflow.get("templates_dir_name") or "templates")
        schema_path = vault_dir / str(workflow.get("schema_file") or "CLAUDE.md")
    else:
        raw_root = None
        wiki_root = None
        templates_root = None
        schema_path = None
    use_vault_inbox = bool(vault_dir is not None and workflow.get("enabled") and workflow.get("use_vault_inbox"))
    inbox_dir = (raw_root / "inbox") if use_vault_inbox and raw_root is not None else (workspace / "sources" / "inbox")
    add_log_path = (raw_root / "_add_log.jsonl") if use_vault_inbox and raw_root is not None else (workspace / "sources" / "inbox" / "_add_log.jsonl")
    return {
        "workspace": workspace,
        "raw_dir": workspace / "raw" / "entries",
        "absorbed_dir": workspace / "absorbed",
        "wiki_dir": workspace / "wiki",
        "site_dir": workspace / "site",
        "inbox_dir": inbox_dir,
        "add_log_path": add_log_path,
        "semantic_cache_path": workspace / "semantic" / "cache.json",
        "semantic_index_path": workspace / "semantic" / "index.json",
        "vault_dir": vault_dir,
        "vault_raw_dir": raw_root,
        "vault_wiki_dir": wiki_root,
        "vault_templates_dir": templates_root,
        "vault_schema_path": schema_path,
    }


def document_inbox_source(config: dict[str, Any]) -> dict[str, Any]:
    paths = workspace_paths(config)
    return {
        "name": "document-inbox",
        "type": "document_tree",
        "path": str(paths["inbox_dir"]),
        "include": ["**/*"],
        "exclude": ["*.meta.json", "**/*.meta.json", "_add_log.jsonl"],
    }


def vault_capture_dir(config: dict[str, Any], kind: str) -> Path:
    paths = workspace_paths(config)
    vault_raw_dir = paths.get("vault_raw_dir")
    if vault_raw_dir is None:
        fallback = paths["inbox_dir"]
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

    folder_map = {
        "note": vault_raw_dir / "notes",
        "article": vault_raw_dir / "articles",
        "file": vault_raw_dir / "inbox",
    }
    target = folder_map.get(kind, vault_raw_dir / "inbox")
    target.mkdir(parents=True, exist_ok=True)
    return target


def write_if_missing(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(text, encoding="utf-8")


def obsidian_schema_markdown(config: dict[str, Any]) -> str:
    vault_name = Path(str(config.get("obsidian_workflow", {}).get("vault_dir") or "joybrain")).name
    return textwrap.dedent(
        f"""\
        # LLM Knowledge Base — Schema

        ## Overview
        This Obsidian vault is the source of truth for {vault_name}.
        Raw source material lives in `raw/`.
        The compiled AI-maintained wiki lives in `wiki/`.
        Write notes directly in Obsidian. Use the AI to compile, link, query, and maintain the wiki.

        ## Directory Structure
        - `raw/notes/` — quick notes and captured thoughts
        - `raw/articles/` — clipped web pages and copied articles
        - `raw/inbox/` — PDFs, exports, attachments, and miscellaneous files
        - `wiki/index.md` — master index for the compiled wiki
        - `wiki/log.md` — append-only operations log
        - `wiki/concepts/` — one page per major concept
        - `wiki/entities/` — people, companies, tools, and named things
        - `wiki/sources/` — source summaries and normalized source pages
        - `wiki/syntheses/` — cross-cutting analyses
        - `wiki/outputs/` — saved answers and generated outputs

        ## Rules
        - Never modify files in `raw/` unless explicitly told to.
        - Use `[[wikilinks]]` for internal references.
        - Prefer updating existing wiki pages over creating duplicates.
        - Keep `wiki/index.md` and `wiki/log.md` current.
        - If a concept appears repeatedly, create or expand a page in `wiki/concepts/`.
        - Save generated answers to `wiki/outputs/` when explicitly requested.

        ## Core Operations
        ### INGEST
        Read new material from `raw/`, summarize it, connect it to existing pages, and update the wiki.

        ### COMPILE
        Maintain concept pages, source pages, indexes, and links inside `wiki/`.

        ### QUERY
        Answer from the compiled wiki, cite the relevant pages, and optionally file the answer back into `wiki/outputs/`.

        ### LINT
        Check for broken links, duplicates, stale pages, weak summaries, and missing connections.
        """
    ).strip() + "\n"


def ensure_obsidian_scaffold(config: dict[str, Any]) -> dict[str, str]:
    paths = workspace_paths(config)
    vault_dir = paths.get("vault_dir")
    if vault_dir is None:
        return {}

    raw_dir = paths["vault_raw_dir"]
    wiki_dir = paths["vault_wiki_dir"]
    templates_dir = paths["vault_templates_dir"]
    schema_path = paths["vault_schema_path"]
    assert raw_dir is not None and wiki_dir is not None and templates_dir is not None and schema_path is not None

    for directory in [
        raw_dir / "notes",
        raw_dir / "articles",
        raw_dir / "papers",
        raw_dir / "repos",
        raw_dir / "datasets",
        raw_dir / "assets",
        raw_dir / "inbox",
        wiki_dir / "concepts",
        wiki_dir / "entities",
        wiki_dir / "sources",
        wiki_dir / "syntheses",
        wiki_dir / "outputs",
        wiki_dir / "attachments" / "images",
        templates_dir,
    ]:
        directory.mkdir(parents=True, exist_ok=True)

    write_if_missing(
        schema_path,
        obsidian_schema_markdown(config),
    )
    write_if_missing(
        templates_dir / "raw-source-template.md",
        textwrap.dedent(
            """\
            ---
            title: "{{title}}"
            source: "{{url}}"
            author: "{{author}}"
            published: "{{published}}"
            clipped: "{{date}}"
            tags: [raw]
            type: source
            status: raw
            ---

            {{content}}
            """
        ),
    )
    write_if_missing(
        templates_dir / "quick-note-template.md",
        textwrap.dedent(
            """\
            ---
            title: ""
            tags: []
            aliases: []
            date: ""
            captured_via: local-ui
            source_kind: capture
            ---

            """
        ),
    )
    write_if_missing(
        templates_dir / "query-output-template.md",
        textwrap.dedent(
            """\
            ---
            title: ""
            date_created: ""
            date_modified: ""
            summary: ""
            tags: []
            type: output
            status: draft
            ---

            ## Question

            ## Answer

            ## Sources
            """
        ),
    )
    write_if_missing(wiki_dir / "index.md", "# Wiki Index\n\nThe compiled wiki will appear here after the first build.\n")
    write_if_missing(wiki_dir / "log.md", "# Wiki Log\n\nThis file is maintained by the wiki build and query flow.\n")
    for folder_name, heading in [
        ("concepts", "Concepts"),
        ("entities", "Entities"),
        ("sources", "Sources"),
        ("syntheses", "Syntheses"),
        ("outputs", "Outputs"),
    ]:
        write_if_missing(wiki_dir / folder_name / "_index.md", f"# {heading}\n\nThis section is ready.\n")

    return {
        "vault_dir": str(vault_dir),
        "raw_dir": str(raw_dir),
        "wiki_dir": str(wiki_dir),
        "templates_dir": str(templates_dir),
        "schema_path": str(schema_path),
    }


def wipe_markdown_tree(directory: Path) -> None:
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)


def replace_export_links(text: str) -> str:
    return (
        text.replace("(./entries/", "(./sources/")
        .replace("(./articles/", "(./concepts/")
        .replace("(../entries/", "(../sources/")
        .replace("(../articles/", "(../concepts/")
        .replace("](./entries/", "](./sources/")
        .replace("](./articles/", "](./concepts/")
    )


def sync_obsidian_compiled_wiki(config: dict[str, Any], entries: list[Entry], articles: list[AbsorbedArticle]) -> None:
    workflow = config.get("obsidian_workflow", {})
    if not (workflow.get("enabled") and workflow.get("sync_compiled_wiki")):
        return

    paths = workspace_paths(config)
    vault_wiki_dir = paths.get("vault_wiki_dir")
    workspace_wiki_dir = paths["wiki_dir"]
    if vault_wiki_dir is None:
        return

    ensure_obsidian_scaffold(config)
    concepts_dir = vault_wiki_dir / "concepts"
    sources_dir = vault_wiki_dir / "sources"
    entities_dir = vault_wiki_dir / "entities"
    syntheses_dir = vault_wiki_dir / "syntheses"
    outputs_dir = vault_wiki_dir / "outputs"

    wipe_markdown_tree(concepts_dir)
    wipe_markdown_tree(sources_dir)
    entities_dir.mkdir(parents=True, exist_ok=True)
    syntheses_dir.mkdir(parents=True, exist_ok=True)
    outputs_dir.mkdir(parents=True, exist_ok=True)

    exported_entries = [entry for entry in entries if entry.source_type != "fieldtheory_jsonl"]
    workspace_sources_dir = workspace_wiki_dir / "entries"
    source_file_map = {path.stem: path for path in workspace_sources_dir.glob("*.md")}
    for entry in sorted(exported_entries, key=lambda item: item.title.lower()):
        source_file = source_file_map.get(entry.slug)
        if source_file is None:
            continue
        target = sources_dir / source_file.name
        target.write_text(replace_export_links(source_file.read_text(encoding="utf-8")), encoding="utf-8")

    workspace_concepts_dir = workspace_wiki_dir / "articles"
    for article_file in sorted(workspace_concepts_dir.glob("*.md")):
        target = concepts_dir / article_file.name
        target.write_text(replace_export_links(article_file.read_text(encoding="utf-8")), encoding="utf-8")

    concept_links = "\n".join(
        f"- [[concepts/{article.slug}|{article.title}]] — {article.summary or 'Compiled concept page'}"
        for article in sorted(articles, key=lambda item: item.title.lower())
    ) or "- None yet"
    source_links = "\n".join(
        f"- [[sources/{entry.slug}|{entry.title}]] — {entry.excerpt or 'Source page'}"
        for entry in sorted(exported_entries, key=lambda item: ((item.date or ''), item.title.lower()), reverse=True)[:200]
    ) or "- None yet"
    root_index = textwrap.dedent(
        f"""\
        ---
        title: "Wiki Index"
        date_modified: {datetime.now().date().isoformat()}
        total_sources: {len(exported_entries)}
        total_concepts: {len(articles)}
        ---

        # Wiki Index

        ## Overview
        This compiled wiki is generated from the Obsidian vault's raw notes and imported documents.

        ## Concepts
        {concept_links}

        ## Sources
        {source_links}
        """
    )
    (vault_wiki_dir / "index.md").write_text(root_index, encoding="utf-8")

    workspace_log = workspace_wiki_dir / "_log.md"
    if workspace_log.exists():
        (vault_wiki_dir / "log.md").write_text(replace_export_links(workspace_log.read_text(encoding="utf-8")), encoding="utf-8")

    (concepts_dir / "_index.md").write_text("# Concepts\n\n" + concept_links + "\n", encoding="utf-8")
    (sources_dir / "_index.md").write_text("# Sources\n\n" + source_links + "\n", encoding="utf-8")
    write_if_missing(entities_dir / "_index.md", "# Entities\n\nEntity pages will appear here.\n")
    write_if_missing(syntheses_dir / "_index.md", "# Syntheses\n\nCross-cutting syntheses will appear here.\n")
    write_if_missing(outputs_dir / "_index.md", "# Outputs\n\nSaved answers and generated outputs will appear here.\n")

def slugify(text: str) -> str:
    parts = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(parts) or "untitled"


def normalize_title(text: str) -> str:
    return slugify(Path(text).stem)


def path_matches(rel_path: str, patterns: list[str]) -> bool:
    normalized = rel_path.strip("/")
    rel = Path(normalized)
    for pattern in patterns:
        cleaned = str(pattern).strip("/")
        if not cleaned:
            continue
        if cleaned.endswith("/**"):
            prefix = cleaned[:-3].strip("/")
            if normalized == prefix or normalized.startswith(prefix + "/"):
                return True
        if normalized == cleaned or normalized.startswith(cleaned + "/"):
            return True
        if rel.match(cleaned) or fnmatch(normalized, cleaned):
            return True
    return False


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    raw = text[4:end]
    try:
        frontmatter = yaml.safe_load(raw) or {}
    except yaml.YAMLError:
        frontmatter = {}
    body = text[end + 5 :]
    return frontmatter, body


def extract_title(frontmatter: dict[str, Any], body: str, fallback: str) -> str:
    if isinstance(frontmatter.get("title"), str) and frontmatter["title"].strip():
        return frontmatter["title"].strip()
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
    return fallback


def ensure_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    return [str(value).strip()]


def json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def extract_wikilinks(body: str) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for match in WIKILINK_RE.finditer(body):
        token = match.group(1).strip()
        if "|" in token:
            target, label = token.split("|", 1)
        else:
            target, label = token, token
        links.append({"target": target.strip(), "label": label.strip()})
    return links


def extract_inline_tags(body: str) -> list[str]:
    return sorted({match.group(1).lower() for match in INLINE_TAG_RE.finditer(body)})


def build_excerpt(body: str) -> str:
    cleaned = re.sub(r"\s+", " ", body).strip()
    if not cleaned:
        return ""
    return textwrap.shorten(cleaned, width=220, placeholder="...")


def to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def bookmark_author_label(entry: Entry) -> str:
    author_handle = str(entry.frontmatter.get("author_handle") or "").strip()
    author_name = str(entry.frontmatter.get("author_name") or "").strip()
    if author_handle:
        return f"@{author_handle}"
    if author_name:
        return author_name
    return "Unknown author"


def bookmark_language(entry: Entry) -> str:
    value = str(entry.frontmatter.get("language") or "").strip().lower()
    return value or "unknown"


def bookmark_domains(entry: Entry) -> list[str]:
    raw = entry.frontmatter.get("domains")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def bookmark_metric(entry: Entry, key: str) -> int:
    engagement = entry.frontmatter.get("engagement")
    if not isinstance(engagement, dict):
        return 0
    return to_int(engagement.get(key))


def read_markdown_entry(source: dict[str, Any], path: Path) -> Entry:
    text = path.read_text(errors="ignore")
    frontmatter, body = split_frontmatter(text)
    sidecar = read_sidecar_metadata(path)
    frontmatter = {**sidecar, **frontmatter}
    rel_path = path.relative_to(Path(source["path"])).as_posix()
    title = extract_title(frontmatter, body, path.stem)
    aliases = sorted(set(ensure_list(sidecar.get("aliases")) + ensure_list(frontmatter.get("aliases"))))
    tags = sorted(set(ensure_list(sidecar.get("tags")) + ensure_list(frontmatter.get("tags")) + extract_inline_tags(body)))
    entry_id = sha1(f"{source['name']}::{rel_path}".encode()).hexdigest()
    slug = f"{slugify(title)}-{entry_id[:8]}"
    folder = str(Path(rel_path).parent).replace(".", "").strip("/")
    date = frontmatter.get("date")
    return Entry(
        id=entry_id,
        title=title,
        slug=slug,
        source_name=source["name"],
        source_type=source["type"],
        source_path=str(path),
        relative_path=rel_path,
        folder=folder,
        tags=tags,
        aliases=aliases,
        date=str(date) if date else None,
        links=extract_wikilinks(body),
        excerpt=build_excerpt(body),
        body=body.strip(),
        frontmatter=frontmatter,
    )


def read_sidecar_metadata(path: Path) -> dict[str, Any]:
    sidecar_path = Path(f"{path}.meta.json")
    try:
        exists = sidecar_path.exists()
    except OSError:
        return {}
    if not exists:
        return {}
    try:
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def html_to_text(text: str) -> tuple[str | None, str]:
    if BeautifulSoup is not None:
        soup = BeautifulSoup(text, "html.parser")
        title = soup.title.string.strip() if soup.title and soup.title.string else None
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        extracted = soup.get_text("\n")
        cleaned = "\n".join(line.strip() for line in extracted.splitlines() if line.strip())
        return title, cleaned
    title_match = re.search(r"<title>(.*?)</title>", text, flags=re.IGNORECASE | re.DOTALL)
    title = unescape(title_match.group(1).strip()) if title_match else None
    stripped = re.sub(r"<[^>]+>", " ", text)
    cleaned = re.sub(r"\s+", " ", unescape(stripped)).strip()
    return title, cleaned


def html_metadata(text: str) -> dict[str, str]:
    metadata: dict[str, str] = {}
    if BeautifulSoup is not None:
        try:
            soup = BeautifulSoup(text, "html.parser")
        except Exception:
            soup = None
        if soup is not None:
            selectors = {
                "author": [
                    ("meta", {"name": "author"}),
                    ("meta", {"property": "article:author"}),
                    ("meta", {"property": "og:article:author"}),
                ],
                "published": [
                    ("meta", {"property": "article:published_time"}),
                    ("meta", {"name": "publish-date"}),
                    ("meta", {"name": "date"}),
                    ("meta", {"name": "article:published_time"}),
                ],
            }
            for key, rules in selectors.items():
                for tag_name, attrs in rules:
                    tag = soup.find(tag_name, attrs=attrs)
                    value = ""
                    if tag is not None:
                        value = str(tag.get("content") or tag.get("value") or "").strip()
                    if value:
                        metadata[key] = value
                        break
    return metadata


def pdf_to_text(path: Path) -> str:
    if PdfReader is None:
        return ""
    try:
        reader = PdfReader(str(path))
    except Exception:
        return ""
    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n\n".join(part.strip() for part in pages if part.strip())


def docx_to_text(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml")
    except Exception:
        return ""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return ""
    namespaces = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs: list[str] = []
    for para in root.findall(".//w:p", namespaces):
        texts = [node.text or "" for node in para.findall(".//w:t", namespaces)]
        combined = "".join(texts).strip()
        if combined:
            paragraphs.append(combined)
    return "\n\n".join(paragraphs)


def guess_document_title(path: Path, body: str, sidecar: dict[str, Any]) -> str:
    if isinstance(sidecar.get("title"), str) and sidecar["title"].strip():
        return sidecar["title"].strip()
    if body:
        first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
        if first_line:
            return textwrap.shorten(first_line.lstrip("#").strip(), width=90, placeholder="...")
    return path.stem.replace("-", " ").replace("_", " ").strip() or path.stem


def render_document_body(path: Path, extracted_text: str, sidecar: dict[str, Any]) -> str:
    meta_lines = [
        f"- Original file: {path.name}",
        f"- File type: {path.suffix.lower() or 'unknown'}",
    ]
    if sidecar.get("original_url"):
        meta_lines.append(f"- Original URL: {sidecar['original_url']}")
    if sidecar.get("imported_at"):
        meta_lines.append(f"- Imported at: {sidecar['imported_at']}")
    sections = [
        "## Source Document",
        *meta_lines,
        "",
        "## Extracted Text",
        extracted_text.strip() or "No extractable text found.",
    ]
    return "\n".join(sections).strip()


def read_document_entry(source: dict[str, Any], path: Path) -> Entry:
    sidecar = read_sidecar_metadata(path)
    suffix = path.suffix.lower()
    extracted = ""
    inferred_title: str | None = None
    if suffix in {".md", ".markdown"}:
        return read_markdown_entry(source, path)
    if suffix in {".txt", ".text"}:
        extracted = path.read_text(encoding="utf-8", errors="ignore")
    elif suffix in {".html", ".htm"}:
        raw_html = path.read_text(encoding="utf-8", errors="ignore")
        inferred_title, extracted = html_to_text(raw_html)
    elif suffix == ".pdf":
        extracted = pdf_to_text(path)
    elif suffix == ".docx":
        extracted = docx_to_text(path)
    else:
        mime, _ = mimetypes.guess_type(path.name)
        if mime and mime.startswith("text/"):
            extracted = path.read_text(encoding="utf-8", errors="ignore")
        else:
            extracted = ""

    rel_path = path.relative_to(Path(source["path"])).as_posix()
    title = guess_document_title(path, inferred_title or extracted, {**sidecar, "title": sidecar.get("title") or inferred_title})
    tags = sorted(
        {
            *ensure_list(sidecar.get("tags")),
            "document",
            f"ext-{suffix.lstrip('.') or 'unknown'}",
        }
    )
    aliases = ensure_list(sidecar.get("aliases"))
    body = render_document_body(path, extracted, sidecar)
    entry_id = sha1(f"{source['name']}::{rel_path}".encode()).hexdigest()
    imported_at = sidecar.get("imported_at")
    return Entry(
        id=entry_id,
        title=title,
        slug=f"{slugify(title)}-{entry_id[:8]}",
        source_name=source["name"],
        source_type=source["type"],
        source_path=str(path),
        relative_path=rel_path,
        folder=str(Path(rel_path).parent).replace(".", "").strip("/"),
        tags=tags,
        aliases=aliases,
        date=str(imported_at) if imported_at else None,
        links=extract_wikilinks(body),
        excerpt=build_excerpt(body),
        body=body,
        frontmatter={**sidecar, "detected_title": inferred_title, "file_extension": suffix.lower()},
    )


def parse_fieldtheory_timestamp(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    for parser in (
        lambda item: datetime.strptime(item, "%a %b %d %H:%M:%S %z %Y"),
        lambda item: datetime.fromisoformat(item.replace("Z", "+00:00")),
    ):
        try:
            return parser(text).isoformat()
        except ValueError:
            continue
    return text


def short_title_from_text(text: str, author_handle: str, tweet_id: str) -> str:
    compact = " ".join(text.split())
    if compact:
        snippet = textwrap.shorten(compact, width=72, placeholder="...")
        return f"@{author_handle}: {snippet}" if author_handle else snippet
    return f"X Bookmark {tweet_id}"


def link_domains(links: list[Any]) -> list[str]:
    domains: list[str] = []
    for item in links:
        if not isinstance(item, dict):
            continue
        url = str(item.get("expandedUrl") or item.get("url") or "").strip()
        if not url:
            continue
        hostname = urlparse(url).hostname or ""
        hostname = hostname.lower().removeprefix("www.")
        if hostname and hostname not in domains:
            domains.append(hostname)
    return domains


def render_fieldtheory_body(record: dict[str, Any], domains: list[str]) -> str:
    author_handle = str(record.get("authorHandle") or "")
    author_name = str(record.get("authorName") or "")
    author = record.get("author") if isinstance(record.get("author"), dict) else {}
    lines = [
        f"# @{author_handle}" if author_handle else "# X Bookmark",
        "",
        "## Post",
        str(record.get("text") or "").strip() or "No captured text.",
        "",
        "## Metadata",
        f"- URL: {record.get('url')}",
        f"- Tweet ID: {record.get('tweetId') or record.get('id')}",
        f"- Author: {author_name or author_handle}",
        f"- Posted At: {parse_fieldtheory_timestamp(record.get('postedAt')) or 'Unknown'}",
        f"- Synced At: {parse_fieldtheory_timestamp(record.get('syncedAt')) or 'Unknown'}",
        f"- Language: {record.get('language') or 'unknown'}",
        f"- Sensitive: {record.get('possiblySensitive', False)}",
        f"- Likes: {(record.get('engagement') or {}).get('likeCount', 0)}",
        f"- Reposts: {(record.get('engagement') or {}).get('repostCount', 0)}",
        f"- Replies: {(record.get('engagement') or {}).get('replyCount', 0)}",
        f"- Bookmarks: {(record.get('engagement') or {}).get('bookmarkCount', 0)}",
    ]
    if domains:
        lines.extend(["", "## Linked Domains", *[f"- {domain}" for domain in domains]])
    media_objects = record.get("mediaObjects")
    if isinstance(media_objects, list) and media_objects:
        lines.extend(
            [
                "",
                "## Media",
                *[
                    f"- {item.get('type', 'media')}: {item.get('expandedUrl') or item.get('url')}"
                    for item in media_objects
                    if isinstance(item, dict)
                ],
            ]
        )
    bio = str(author.get("bio") or "").strip()
    if bio:
        lines.extend(["", "## Author Bio", bio])
    return "\n".join(lines).strip()


def read_fieldtheory_entries(source: dict[str, Any]) -> list[Entry]:
    path = Path(source["path"])
    if not path.exists():
        return []
    entries: list[Entry] = []
    with path.open(errors="ignore") as handle:
        for line_number, line in enumerate(handle, start=1):
            raw = line.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            tweet_id = str(record.get("tweetId") or record.get("id") or f"line-{line_number}")
            author_handle = str(record.get("authorHandle") or "").strip()
            title = short_title_from_text(str(record.get("text") or ""), author_handle, tweet_id)
            date = parse_fieldtheory_timestamp(record.get("postedAt") or record.get("syncedAt"))
            year = "undated"
            if date:
                year = date[:4]
            rel_path = f"x-bookmarks/{year}/{slugify(author_handle or 'bookmark')}-{tweet_id}.md"
            domains = link_domains(record.get("links") if isinstance(record.get("links"), list) else [])
            tags = ["x-bookmark", "twitter-bookmark"]
            language = str(record.get("language") or "").strip().lower()
            if language:
                tags.append(f"lang-{language}")
            if record.get("possiblySensitive"):
                tags.append("sensitive")
            tags.extend(f"domain-{slugify(domain)}" for domain in domains[:6])
            body = render_fieldtheory_body(record, domains)
            entry_id = sha1(f"{source['name']}::{tweet_id}".encode()).hexdigest()
            entry = Entry(
                id=entry_id,
                title=title,
                slug=f"{slugify(title)}-{entry_id[:8]}",
                source_name=source["name"],
                source_type=source["type"],
                source_path=str(path),
                relative_path=rel_path,
                folder=f"X Bookmarks/{year}",
                tags=sorted(set(tags)),
                aliases=[tweet_id, author_handle, str(record.get("url") or "")],
                date=date,
                links=[],
                excerpt=build_excerpt(body),
                body=body,
                frontmatter={
                    "tweet_id": tweet_id,
                    "author_handle": author_handle,
                    "author_name": record.get("authorName"),
                    "url": record.get("url"),
                    "language": record.get("language"),
                    "domains": domains,
                    "engagement": record.get("engagement", {}),
                    "media_count": len(record.get("mediaObjects", []) or []),
                    "synced_at": parse_fieldtheory_timestamp(record.get("syncedAt")),
                    "ingested_via": record.get("ingestedVia"),
                },
            )
            entries.append(entry)
    return entries


def iter_source_files(source: dict[str, Any]) -> list[Path]:
    root = Path(source["path"])
    if not root.exists():
        return []
    includes = source.get("include", ["**/*.md", "**/*.markdown"])
    excludes = source.get("exclude", [])
    collected: dict[str, Path] = {}
    for pattern in includes:
        for path in root.glob(pattern):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if rel.endswith(".meta.json"):
                continue
            if path_matches(rel, excludes):
                continue
            collected[rel] = path
    return [collected[key] for key in sorted(collected)]


def read_source_entries(source: dict[str, Any]) -> list[Entry]:
    if source["type"] == "fieldtheory_jsonl":
        return read_fieldtheory_entries(source)
    if source["type"] == "document_tree":
        return [read_document_entry(source, path) for path in iter_source_files(source)]
    return [read_markdown_entry(source, path) for path in iter_source_files(source)]


def is_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def safe_inbox_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    return cleaned or "document"


def unique_destination_path(directory: Path, name: str) -> Path:
    candidate = directory / safe_inbox_filename(name)
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return directory / f"{stem}-{timestamp}{suffix}"


def fetch_url_to_inbox(target: str, destination_dir: Path) -> tuple[Path, dict[str, Any]]:
    request = urllib.request.Request(target, headers={"User-Agent": "personal-wiki/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        payload = response.read()
        content_type = response.headers.get_content_type()
    parsed = urlparse(target)
    file_name = Path(parsed.path).name
    guessed_ext = Path(file_name).suffix.lower()
    if not guessed_ext:
        if content_type == "text/html":
            guessed_ext = ".html"
        elif content_type == "application/pdf":
            guessed_ext = ".pdf"
        else:
            guessed_ext = ".txt"
    if not file_name:
        file_name = f"{slugify(parsed.netloc + '-' + (Path(parsed.path).stem or 'document'))}{guessed_ext}"
    destination = unique_destination_path(destination_dir, file_name)
    destination.write_bytes(payload)
    return destination, {"original_url": target, "content_type": content_type}


def fetch_url_capture(target: str) -> dict[str, Any]:
    request = urllib.request.Request(target, headers={"User-Agent": "personal-wiki/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        payload = response.read()
        content_type = response.headers.get_content_type()
        final_url = response.geturl()
    return {
        "payload": payload,
        "content_type": content_type,
        "url": final_url or target,
    }


def append_add_log(config: dict[str, Any], payload: dict[str, Any]) -> None:
    paths = workspace_paths(config)
    log_path = paths["add_log_path"]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def load_add_log(config: dict[str, Any], limit: int | None = None) -> list[dict[str, Any]]:
    log_path = workspace_paths(config)["add_log_path"]
    if not log_path.exists():
        return []
    items: list[dict[str, Any]] = []
    with log_path.open(encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            raw = line.strip()
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                items.append(payload)
    items.reverse()
    return items[:limit] if limit is not None else items


def add_document(
    config: dict[str, Any],
    target: str,
    *,
    title: str | None = None,
    tags: list[str] | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    paths = workspace_paths(config)
    imported_at = datetime.now().isoformat(timespec="seconds")

    source_meta: dict[str, Any]
    if is_url(target):
        capture = fetch_url_capture(target)
        content_type = str(capture.get("content_type") or "")
        original_source = str(capture.get("url") or target)
        payload = capture.get("payload") or b""
        if content_type == "text/html":
            html_text = payload.decode("utf-8", errors="ignore")
            title_guess, extracted_text = html_to_text(html_text)
            metadata = html_metadata(html_text)
            article_dir = vault_capture_dir(config, "article")
            inferred_title = title or title_guess or Path(urlparse(original_source).path).stem or "web-clip"
            saved_path = unique_destination_path(article_dir, f"{slugify(inferred_title)}.md")
            frontmatter = {
                "title": inferred_title,
                "source": original_source,
                "author": metadata.get("author") or "",
                "published": metadata.get("published") or "",
                "clipped": imported_at,
                "tags": sorted(set((tags or []) + ["raw"])),
                "type": "article",
                "status": "raw",
                "aliases": aliases or [],
            }
            serialized = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
            saved_path.write_text(f"---\n{serialized}\n---\n\n{extracted_text.strip()}\n", encoding="utf-8")
            source_kind = "url-clip"
            source_meta = {"content_type": content_type}
        else:
            inbox_dir = vault_capture_dir(config, "file")
            parsed = urlparse(original_source)
            file_name = Path(parsed.path).name
            guessed_ext = Path(file_name).suffix.lower()
            if not guessed_ext:
                if content_type == "application/pdf":
                    guessed_ext = ".pdf"
                elif content_type.startswith("text/"):
                    guessed_ext = ".txt"
                else:
                    guessed_ext = ".bin"
            if not file_name:
                file_name = f"{slugify(parsed.netloc + '-' + (Path(parsed.path).stem or 'document'))}{guessed_ext}"
            saved_path = unique_destination_path(inbox_dir, file_name)
            saved_path.write_bytes(payload)
            source_kind = "url"
            source_meta = {"original_url": original_source, "content_type": content_type}
    else:
        origin_path = Path(target).expanduser().resolve()
        if not origin_path.exists() or not origin_path.is_file():
            raise FileNotFoundError(f"Document not found: {target}")
        inbox_dir = vault_capture_dir(config, "file")
        saved_path = unique_destination_path(inbox_dir, origin_path.name)
        shutil.copy2(origin_path, saved_path)
        source_kind = "file"
        original_source = str(origin_path)
        source_meta = {}

    if saved_path.suffix.lower() != ".md" or source_kind in {"file", "url"}:
        sidecar = {
            "title": title,
            "tags": tags or [],
            "aliases": aliases or [],
            "imported_at": imported_at,
            "source_kind": source_kind,
            "original_source": original_source,
            **source_meta,
        }
        sidecar = {key: value for key, value in sidecar.items() if value not in (None, [], "")}
        Path(f"{saved_path}.meta.json").write_text(json.dumps(sidecar, indent=2, ensure_ascii=False), encoding="utf-8")
    append_add_log(
        config,
        {
            "imported_at": imported_at,
            "saved_path": str(saved_path),
            "source_kind": source_kind,
            "original_source": original_source,
            "title": title or saved_path.stem,
            "tags": tags or [],
        },
    )
    return {
        "saved_path": str(saved_path),
        "sidecar_path": f"{saved_path}.meta.json",
        "source_kind": source_kind,
        "original_source": original_source,
        "imported_at": imported_at,
    }


def add_uploaded_document(
    config: dict[str, Any],
    filename: str,
    data: bytes,
    *,
    title: str | None = None,
    tags: list[str] | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    inbox_dir = vault_capture_dir(config, "file")
    inbox_dir.mkdir(parents=True, exist_ok=True)
    imported_at = datetime.now().isoformat(timespec="seconds")
    destination = unique_destination_path(inbox_dir, filename or "upload.bin")
    destination.write_bytes(data)
    sidecar = {
        "title": title,
        "tags": tags or [],
        "aliases": aliases or [],
        "imported_at": imported_at,
        "source_kind": "upload",
        "original_source": filename or "uploaded-file",
    }
    sidecar = {key: value for key, value in sidecar.items() if value not in (None, [], "")}
    Path(f"{destination}.meta.json").write_text(json.dumps(sidecar, indent=2, ensure_ascii=False), encoding="utf-8")
    append_add_log(
        config,
        {
            "imported_at": imported_at,
            "saved_path": str(destination),
            "source_kind": "upload",
            "original_source": filename or "uploaded-file",
            "title": title or Path(filename or "upload").stem,
            "tags": tags or [],
        },
    )
    return {
        "saved_path": str(destination),
        "sidecar_path": f"{destination}.meta.json",
        "source_kind": "upload",
        "original_source": filename or "uploaded-file",
        "imported_at": imported_at,
    }


def add_captured_note(
    config: dict[str, Any],
    content: str,
    *,
    title: str | None = None,
    tags: list[str] | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    body = str(content or "").strip()
    if not body:
        raise ValueError("content is required")

    notes_dir = vault_capture_dir(config, "note")
    notes_dir.mkdir(parents=True, exist_ok=True)
    imported_at = datetime.now().isoformat(timespec="seconds")

    inferred_title = title or extract_title({}, body, f"capture-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    destination = unique_destination_path(notes_dir, f"{slugify(inferred_title) or 'capture'}.md")
    frontmatter = {
        "title": inferred_title,
        "tags": tags or [],
        "aliases": aliases or [],
        "date": imported_at,
        "captured_via": "local-ui",
        "source_kind": "capture",
    }
    serialized = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    destination.write_text(f"---\n{serialized}\n---\n\n{body}\n", encoding="utf-8")

    append_add_log(
        config,
        {
            "imported_at": imported_at,
            "saved_path": str(destination),
            "source_kind": "capture",
            "original_source": "local-ui",
            "title": inferred_title,
            "tags": tags or [],
        },
    )
    return {
        "saved_path": str(destination),
        "source_kind": "capture",
        "original_source": "local-ui",
        "imported_at": imported_at,
    }


def ingest_sources(config: dict[str, Any]) -> list[Entry]:
    paths = workspace_paths(config)
    raw_dir = paths["raw_dir"]
    if raw_dir.exists():
        shutil.rmtree(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)

    entries: list[Entry] = []
    for source in config["sources"]:
        for entry in read_source_entries(source):
            entries.append(entry)
            text = yaml.safe_dump(entry.to_frontmatter(), sort_keys=False, allow_unicode=True)
            (raw_dir / f"{entry.id}.md").write_text(f"---\n{text}---\n\n{entry.body}\n")

    manifest_path = paths["workspace"] / "raw" / "manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps([entry.to_frontmatter() for entry in entries], indent=2))
    return entries


def load_raw_entries(config: dict[str, Any]) -> list[Entry]:
    raw_dir = workspace_paths(config)["raw_dir"]
    entries: list[Entry] = []
    for path in sorted(raw_dir.glob("*.md")):
        text = path.read_text(errors="ignore")
        meta, body = split_frontmatter(text)
        entries.append(
            Entry(
                id=meta["id"],
                title=meta["title"],
                slug=meta["slug"],
                source_name=meta["source_name"],
                source_type=meta["source_type"],
                source_path=meta["source_path"],
                relative_path=meta["relative_path"],
                folder=meta.get("folder", ""),
                tags=meta.get("tags", []),
                aliases=meta.get("aliases", []),
                date=meta.get("date"),
                links=meta.get("links", []),
                excerpt=meta.get("excerpt", ""),
                body=body.strip(),
                frontmatter=meta.get("frontmatter", {}),
            )
        )
    return entries


def load_absorbed_articles(config: dict[str, Any]) -> list[AbsorbedArticle]:
    absorbed_dir = workspace_paths(config)["absorbed_dir"]
    if not absorbed_dir.exists():
        return []
    articles: list[AbsorbedArticle] = []
    for path in sorted(absorbed_dir.glob("*.md")):
        text = path.read_text(errors="ignore")
        meta, body = split_frontmatter(text)
        articles.append(
            AbsorbedArticle(
                id=meta["id"],
                title=meta["title"],
                slug=meta["slug"],
                article_type=meta.get("article_type", "absorbed"),
                cluster_type=meta.get("cluster_type", "unknown"),
                cluster_key=meta.get("cluster_key", ""),
                summary=meta.get("summary", ""),
                body=body.strip(),
                tags=meta.get("tags", []),
                aliases=meta.get("aliases", []),
                confidence=meta.get("confidence", "medium"),
                source_count=int(meta.get("source_count", len(meta.get("source_entry_ids", [])))),
                source_entry_ids=meta.get("source_entry_ids", []),
                source_note_titles=meta.get("source_note_titles", []),
                source_paths=meta.get("source_paths", []),
                generated_with=meta.get("generated_with", "unknown"),
                generation_error=meta.get("generation_error"),
            )
        )
    return articles


def folder_display_title(folder: str) -> str:
    if not folder:
        return "Miscellaneous Notes"
    parts = folder.split("/")
    if parts[0] == "Work Notes":
        trimmed = parts[1:] or ["Work Notes"]
        return " / ".join(trimmed)
    if DATE_FOLDER_RE.match(parts[0]):
        return f"Briefing {parts[0]}"
    return " / ".join(parts)


def tag_display_title(tag: str) -> str:
    acronym_map = {
        "ai": "AI",
        "api": "API",
        "ui": "UI",
        "ux": "UX",
        "bmad": "BMAD",
        "bnpl": "BNPL",
        "scf": "SCF",
        "las": "LAS",
        "lamf": "LAMF",
        "lms": "LMS",
    }
    words = re.split(r"[-_/]+", tag)
    return " ".join(acronym_map.get(word.lower(), word.capitalize()) for word in words if word) or tag


def is_noise_entry(entry: Entry) -> bool:
    title = entry.title.strip().lower()
    if not title:
        return True
    noisy_title_patterns = (
        "synced block",
        "title slide",
        "slide ",
    )
    if any(pattern in title for pattern in noisy_title_patterns):
        return True
    if entry.body.strip().lower() == "text generated with the support of artificial intelligence.":
        return True
    if len(entry.body.strip()) < 60 and not entry.links:
        return True
    return False


def filtered_entries_for_cluster(entries: list[Entry], max_entries: int) -> list[Entry]:
    clean_entries = [entry for entry in entries if not is_noise_entry(entry)]
    ranked = clean_entries or entries
    ranked = sorted(
        ranked,
        key=lambda item: (
            -len(item.body),
            -(len(item.tags)),
            item.date or "",
            item.title.lower(),
        ),
    )
    return ranked[:max_entries]


def build_absorb_clusters(entries: list[Entry], config: dict[str, Any]) -> list[Cluster]:
    absorb = config["absorb"]
    skip_source_types = {str(item).lower() for item in absorb.get("skip_source_types", [])}
    folder_groups: defaultdict[str, list[Entry]] = defaultdict(list)
    tag_groups: defaultdict[str, list[Entry]] = defaultdict(list)

    for entry in entries:
        if entry.source_type.lower() in skip_source_types:
            continue
        if entry.folder:
            folder_groups[entry.folder].append(entry)
        for tag in entry.tags:
            tag_groups[tag].append(entry)

    folder_clusters: list[Cluster] = []
    for folder, group in folder_groups.items():
        if len(group) < absorb["min_folder_entries"]:
            continue
        folder_clusters.append(
            Cluster(
                cluster_type="folder",
                cluster_key=folder,
                display_title=folder_display_title(folder),
                entries=sorted(group, key=lambda item: (item.date or "", item.title), reverse=True),
                aliases=[folder, Path(folder).name],
                tags=top_tags_for_entries(group, limit=8),
            )
        )

    tag_clusters: list[Cluster] = []
    skip_tags = {tag.lower() for tag in absorb.get("skip_tags", [])}
    for tag, group in tag_groups.items():
        if tag.lower() in skip_tags or len(group) < absorb["min_tag_entries"]:
            continue
        tag_clusters.append(
            Cluster(
                cluster_type="tag",
                cluster_key=tag,
                display_title=tag_display_title(tag),
                entries=sorted(group, key=lambda item: (item.date or "", item.title), reverse=True),
                aliases=[tag],
                tags=sorted({tag, *top_tags_for_entries(group, limit=6)}),
            )
        )

    def folder_sort_key(cluster: Cluster) -> tuple[int, int, str]:
        is_date = 1 if cluster.cluster_key and DATE_FOLDER_RE.match(cluster.cluster_key.split("/")[0]) else 0
        return (is_date, -len(cluster.entries), cluster.display_title.lower())

    folder_clusters.sort(key=folder_sort_key)
    tag_clusters.sort(key=lambda cluster: (-len(cluster.entries), cluster.display_title.lower()))

    return (
        folder_clusters[: absorb["max_folder_clusters"]]
        + tag_clusters[: absorb["max_tag_clusters"]]
    )


def top_tags_for_entries(entries: list[Entry], limit: int = 8) -> list[str]:
    counts = Counter(
        tag
        for entry in entries
        for tag in entry.tags
        if re.search(r"[A-Za-z]", tag)
    )
    return [tag for tag, _ in counts.most_common(limit)]


def truncate_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def cluster_payload(cluster: Cluster, config: dict[str, Any]) -> dict[str, Any]:
    absorb = config["absorb"]
    max_entries = absorb["max_entries_per_cluster"]
    max_chars = absorb["max_body_chars_per_entry"]
    sampled_entries = filtered_entries_for_cluster(cluster.entries, max_entries)
    return {
        "cluster_type": cluster.cluster_type,
        "cluster_key": cluster.cluster_key,
        "suggested_title": cluster.display_title,
        "note_count": len(cluster.entries),
        "tags": cluster.tags,
        "representative_titles": [entry.title for entry in sampled_entries],
        "notes": [
            {
                "title": entry.title,
                "folder": entry.folder,
                "date": entry.date,
                "tags": entry.tags,
                "excerpt": entry.excerpt,
                "body_snippet": truncate_text(entry.body, max_chars),
            }
            for entry in sampled_entries
        ],
    }


def load_openai_client(config: dict[str, Any]) -> tuple[Any | None, str | None]:
    if not config["absorb"].get("use_llm_if_available", True):
        return None, None
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key or OpenAI is None:
        return None, None
    return OpenAI(
        api_key=api_key,
        timeout=float(config["absorb"].get("request_timeout_seconds", 45)),
        max_retries=1,
    ), config["absorb"]["model"]


def load_openai_embedding_client(config: dict[str, Any]) -> tuple[Any | None, str | None, int | None]:
    semantic = config.get("semantic", {})
    if not semantic.get("enabled", True) or not semantic.get("use_embeddings_if_available", True):
        return None, None, None
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key or OpenAI is None:
        return None, None, None
    model = str(semantic.get("model") or "text-embedding-3-small")
    dimensions = semantic.get("dimensions")
    return (
        OpenAI(
            api_key=api_key,
            timeout=45.0,
            max_retries=1,
        ),
        model,
        int(dimensions) if dimensions else None,
    )


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = sum(a * a for a in vec_a) ** 0.5
    norm_b = sum(b * b for b in vec_b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def semantic_text_for_entry(entry: Entry, max_body_chars: int) -> str:
    parts = [
        entry.title,
        " ".join(entry.aliases),
        " ".join(entry.tags),
        entry.folder,
        entry.excerpt,
        truncate_text(entry.body, max_body_chars),
    ]
    return "\n".join(part for part in parts if part).strip()


def semantic_text_for_article(article: AbsorbedArticle, max_body_chars: int) -> str:
    parts = [
        article.title,
        " ".join(article.aliases),
        " ".join(article.tags),
        article.cluster_key,
        article.summary,
        truncate_text(article.body, max_body_chars),
    ]
    return "\n".join(part for part in parts if part).strip()


def semantic_candidates(
    entries: list[Entry],
    articles: list[AbsorbedArticle],
    config: dict[str, Any],
    entry_scopes: dict[str, list[str]] | None = None,
    article_scopes: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    semantic = config.get("semantic", {})
    excluded_source_types = {value.lower() for value in semantic.get("exclude_source_types", [])}
    max_body_chars = int(semantic.get("max_body_chars", 2200))
    candidates: list[dict[str, Any]] = []

    for entry in entries:
        if entry.source_type.lower() in excluded_source_types:
            continue
        text = semantic_text_for_entry(entry, max_body_chars)
        if not text:
            continue
        candidates.append(
            {
                "page_id": f"entry:{entry.id}",
                "title": entry.title,
                "url": f"/entries/{entry.slug}.html",
                "kind": "note",
                "source_type": entry.source_type,
                "source_name": entry.source_name,
                "tags": entry.tags,
                "scopes": (entry_scopes or {}).get(entry.id, []),
                "fingerprint": sha1(text.encode("utf-8")).hexdigest(),
                "text": text,
            }
        )

    for article in articles:
        text = semantic_text_for_article(article, max_body_chars)
        if not text:
            continue
        candidates.append(
            {
                "page_id": f"article:{article.id}",
                "title": article.title,
                "url": f"/articles/{article.slug}.html",
                "kind": "article",
                "source_type": "article",
                "source_name": article.generated_with,
                "tags": article.tags,
                "scopes": (article_scopes or {}).get(article.id, []),
                "fingerprint": sha1(text.encode("utf-8")).hexdigest(),
                "text": text,
            }
        )

    return candidates


def load_json_file(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def save_json_file(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def build_semantic_index(
    config: dict[str, Any],
    entries: list[Entry],
    articles: list[AbsorbedArticle],
    entry_scopes: dict[str, list[str]] | None = None,
    article_scopes: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    semantic = config.get("semantic", {})
    if not semantic.get("enabled", True):
        return {"enabled": False, "items": []}

    paths = workspace_paths(config)
    cache_path = paths["semantic_cache_path"]
    cache_payload = load_json_file(cache_path) or {}
    cached_items = cache_payload.get("items", {}) if isinstance(cache_payload, dict) else {}

    items = semantic_candidates(entries, articles, config, entry_scopes, article_scopes)
    client, model, dimensions = load_openai_embedding_client(config)
    batch_size = int(semantic.get("batch_size", 32))

    fresh_items: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for item in items:
        cached = cached_items.get(item["page_id"]) if isinstance(cached_items, dict) else None
        if (
            isinstance(cached, dict)
            and cached.get("fingerprint") == item["fingerprint"]
            and isinstance(cached.get("vector"), list)
        ):
            item["vector"] = cached["vector"]
            fresh_items.append(item)
        else:
            missing.append(item)

    if client is not None and model is not None and missing:
        for start in range(0, len(missing), batch_size):
            chunk = missing[start : start + batch_size]
            payload: dict[str, Any] = {"model": model, "input": [item["text"] for item in chunk]}
            if dimensions and model.startswith("text-embedding-3"):
                payload["dimensions"] = dimensions
            response = client.embeddings.create(**payload)
            for item, embedding in zip(chunk, response.data):
                item["vector"] = list(embedding.embedding)
                fresh_items.append(item)

    fresh_items.sort(key=lambda item: item["page_id"])
    serializable_items = [
        {
            "page_id": item["page_id"],
            "title": item["title"],
            "url": item["url"],
            "kind": item["kind"],
            "source_type": item["source_type"],
            "source_name": item["source_name"],
            "tags": item["tags"],
            "scopes": item["scopes"],
            "fingerprint": item["fingerprint"],
            "vector": item.get("vector"),
        }
        for item in fresh_items
        if item.get("vector")
    ]
    save_json_file(
        cache_path,
        {
            "model": model or cache_payload.get("model") if isinstance(cache_payload, dict) else None,
            "dimensions": dimensions if dimensions is not None else cache_payload.get("dimensions") if isinstance(cache_payload, dict) else None,
            "items": {item["page_id"]: item for item in serializable_items},
        },
    )
    save_json_file(
        paths["semantic_index_path"],
        {
            "enabled": True,
            "model": model or cache_payload.get("model") if isinstance(cache_payload, dict) else None,
            "dimensions": dimensions if dimensions is not None else cache_payload.get("dimensions") if isinstance(cache_payload, dict) else None,
            "items": serializable_items,
        },
    )
    return {
        "enabled": True,
        "model": model,
        "dimensions": dimensions,
        "items": serializable_items,
    }


def load_semantic_index(config: dict[str, Any]) -> dict[str, Any]:
    payload = load_json_file(workspace_paths(config)["semantic_index_path"])
    return payload if isinstance(payload, dict) else {"enabled": False, "items": []}


def semantic_hits_for_query(config: dict[str, Any], query: str, scope: str | None = None) -> list[dict[str, Any]]:
    semantic = config.get("semantic", {})
    semantic_index = load_semantic_index(config)
    items = semantic_index.get("items", []) if isinstance(semantic_index, dict) else []
    if not items:
        return []
    client, model, dimensions = load_openai_embedding_client(config)
    if client is None or model is None:
        return []
    payload: dict[str, Any] = {"model": model, "input": [query]}
    if dimensions and model.startswith("text-embedding-3"):
        payload["dimensions"] = dimensions
    response = client.embeddings.create(**payload)
    query_vector = list(response.data[0].embedding)
    threshold = float(semantic.get("query_min_similarity", 0.18))
    hits: list[dict[str, Any]] = []
    for item in items:
        if scope and scope not in item.get("scopes", []):
            continue
        score = cosine_similarity(query_vector, item.get("vector") or [])
        if score >= threshold:
            hits.append(
                {
                    "page_id": item["page_id"],
                    "score": score,
                    "title": item["title"],
                    "url": item["url"],
                    "kind": item["kind"],
                    "source_name": item["source_name"],
                    "source_type": item["source_type"],
                }
            )
    hits.sort(key=lambda item: (-item["score"], item["title"].lower()))
    return hits[: int(semantic.get("max_query_hits", 12))]


def compute_article_confidence(cluster: Cluster, generated_with: str, generation_error: str | None) -> str:
    note_count = len(cluster.entries)
    unique_tags = len({tag for entry in cluster.entries for tag in entry.tags})
    if generation_error:
        return "low"
    if note_count >= 6 and unique_tags >= 4 and generated_with.startswith("openai:"):
        return "high"
    if note_count >= 4:
        return "medium"
    return "low"


def extract_json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return json.loads(stripped)
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(stripped[start : end + 1])
    raise ValueError("No JSON object found in model output")


def synthesize_article_with_llm(cluster: Cluster, config: dict[str, Any], client: Any, model: str) -> dict[str, Any]:
    payload = cluster_payload(cluster, config)
    system_prompt = (
        "You are synthesizing durable personal wiki articles from clusters of notes. "
        "Write an article that compresses recurring ideas without pretending facts not present in the notes. "
        "Prefer a sharp, reusable concept page over a dump of source-note bullet points. "
        "Ignore obvious import noise like title slides, synced-block artifacts, or placeholder fragments. "
        "Use concrete product and domain language when the notes support it. "
        "Return strict JSON only with keys: title, summary, aliases, tags, body_markdown. "
        "body_markdown should be a concise wiki article in Markdown with 3 to 6 sections and internal note links like [[Exact Note Title]] when useful. "
        "Do not start the body with a top-level heading because the renderer already supplies the page title."
    )
    response = client.responses.create(
        model=model,
        timeout=float(config["absorb"].get("request_timeout_seconds", 12)),
        input=[
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps(payload, ensure_ascii=False, indent=2),
            },
        ],
    )
    content = getattr(response, "output_text", "")
    data = extract_json_object(content)
    return {
        "title": str(data.get("title") or cluster.display_title).strip(),
        "summary": str(data.get("summary") or "").strip(),
        "aliases": ensure_list(data.get("aliases"))[:10],
        "tags": ensure_list(data.get("tags"))[:10],
        "body": str(data.get("body_markdown") or "").strip(),
        "generated_with": f"openai:{model}",
        "generation_error": None,
    }


def synthesize_article_fallback(cluster: Cluster) -> dict[str, Any]:
    entries = filtered_entries_for_cluster(cluster.entries, 12)
    title = cluster.display_title
    top_tags = top_tags_for_entries(entries, limit=6)
    summary_bits = [
        f"{len(entries)} related notes",
        f"clustered by {cluster.cluster_type}",
    ]
    if top_tags:
        summary_bits.append("recurring themes include " + ", ".join(top_tags[:3]))
    summary = f"{title} is synthesized from " + "; ".join(summary_bits) + "."

    key_notes = "\n".join(
        f"- [[{entry.title}]]: {entry.excerpt}" for entry in entries[:6]
    )
    body_lines = [
        "## Overview",
        summary,
        "",
    ]
    if top_tags:
        body_lines.extend(
            [
                "## Recurring Tags",
                *[f"- #{tag}" for tag in top_tags],
                "",
            ]
        )
    body_lines.extend(
        [
            "## Key Notes",
            key_notes or "- No representative notes available.",
            "",
            "## Source Notes",
            *[f"- [[{entry.title}]]" for entry in entries[:12]],
        ]
    )
    return {
        "title": title,
        "summary": summary,
        "aliases": cluster.aliases[:10],
        "tags": sorted(set(cluster.tags[:10])),
        "body": "\n".join(body_lines).strip(),
        "generated_with": "fallback",
        "generation_error": None,
    }


def build_query_results(
    entries: list[Entry],
    articles: list[AbsorbedArticle],
    query: str,
    limit: int = 8,
    *,
    scope: str | None = None,
    entry_scopes: dict[str, list[str]] | None = None,
    article_scopes: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    terms = TOKEN_RE.findall(query.lower())
    ranked: list[tuple[int, dict[str, Any]]] = []

    for entry in entries:
        if scope and scope not in (entry_scopes or {}).get(entry.id, []):
            continue
        title_text = entry.title.lower()
        alias_text = " ".join(entry.aliases).lower()
        tag_text = " ".join(entry.tags).lower()
        folder_text = entry.folder.lower()
        excerpt_text = entry.excerpt.lower()
        body_text = entry.body.lower()
        score = 0
        matched_terms = 0
        for term in terms:
            term_score = 0
            if term in title_text:
                term_score += 12
            if term in alias_text:
                term_score += 7
            if term in tag_text:
                term_score += 8
            if term in folder_text:
                term_score += 5
            if term in excerpt_text:
                term_score += 3
            if term in body_text:
                term_score += 1
            if term_score:
                matched_terms += 1
            score += term_score
        if matched_terms:
            score += matched_terms * 10
        if score > 0:
            if entry.source_type == "fieldtheory_jsonl":
                score = max(1, score - 18)
            elif entry.source_type in {"obsidian", "markdown_tree", "document_tree"}:
                score += 6
            ranked.append(
                (
                    score,
                    {
                        "score": score,
                        "title": entry.title,
                        "slug": entry.slug,
                        "folder": entry.folder,
                        "source_name": entry.source_name,
                        "source_type": entry.source_type,
                        "excerpt": entry.excerpt,
                        "kind": "note",
                        "url": f"/entries/{entry.slug}.html",
                    },
                )
            )

    for article in articles:
        if scope and scope not in (article_scopes or {}).get(article.id, []):
            continue
        title_text = article.title.lower()
        alias_text = " ".join(article.aliases).lower()
        tag_text = " ".join(article.tags).lower()
        cluster_text = f"{article.cluster_type} {article.cluster_key}".lower()
        summary_text = article.summary.lower()
        body_text = article.body.lower()
        score = 0
        matched_terms = 0
        for term in terms:
            term_score = 0
            if term in title_text:
                term_score += 16
            if term in alias_text:
                term_score += 9
            if term in tag_text:
                term_score += 9
            if term in cluster_text:
                term_score += 6
            if term in summary_text:
                term_score += 4
            if term in body_text:
                term_score += 1
            if term_score:
                matched_terms += 1
            score += term_score
        if matched_terms:
            score += matched_terms * 10
        if score > 0:
            score += 10
            ranked.append(
                (
                    score,
                    {
                        "score": score,
                        "title": article.title,
                        "slug": article.slug,
                        "folder": article.cluster_key,
                        "source_name": article.generated_with,
                        "source_type": "article",
                        "excerpt": article.summary,
                        "kind": "article",
                        "url": f"/articles/{article.slug}.html",
                    },
                )
            )

    ranked.sort(key=lambda item: (-item[0], item[1]["title"].lower()))
    return [item for _, item in ranked[:limit]]


def merge_query_results(
    lexical_results: list[dict[str, Any]],
    semantic_hits: list[dict[str, Any]],
    entries: list[Entry],
    articles: list[AbsorbedArticle],
    limit: int,
) -> list[dict[str, Any]]:
    entries_by_page_id = {f"entry:{entry.id}": entry for entry in entries}
    articles_by_page_id = {f"article:{article.id}": article for article in articles}
    merged: dict[str, dict[str, Any]] = {}

    for rank, item in enumerate(lexical_results):
        key = item["url"]
        merged[key] = {**item, "hybrid_score": float(item.get("score", 0)) + max(0, (limit - rank))}

    for rank, hit in enumerate(semantic_hits):
        page_id = hit["page_id"]
        if page_id in entries_by_page_id:
            entry = entries_by_page_id[page_id]
            item = {
                "score": round(hit["score"] * 100, 3),
                "title": entry.title,
                "slug": entry.slug,
                "folder": entry.folder,
                "source_name": entry.source_name,
                "source_type": entry.source_type,
                "excerpt": entry.excerpt,
                "kind": "note",
                "url": f"/entries/{entry.slug}.html",
            }
        elif page_id in articles_by_page_id:
            article = articles_by_page_id[page_id]
            item = {
                "score": round(hit["score"] * 100, 3),
                "title": article.title,
                "slug": article.slug,
                "folder": article.cluster_key,
                "source_name": article.generated_with,
                "source_type": "article",
                "excerpt": article.summary,
                "kind": "article",
                "url": f"/articles/{article.slug}.html",
            }
        else:
            continue
        key = item["url"]
        boost = float(item["score"]) + max(0, (limit - rank))
        if item.get("source_type") == "fieldtheory_jsonl":
            boost = max(0.0, boost - 20)
        elif item.get("source_type") == "article":
            boost += 8
        elif item.get("source_type") in {"obsidian", "markdown_tree", "document_tree"}:
            boost += 4
        if key in merged:
            merged[key]["hybrid_score"] = max(float(merged[key].get("hybrid_score", 0)), float(merged[key].get("score", 0)) + boost)
        else:
            item["hybrid_score"] = boost
            merged[key] = item

    ordered = sorted(
        merged.values(),
        key=lambda item: (-float(item.get("hybrid_score", 0)), item["title"].lower()),
    )
    for item in ordered:
        item.pop("hybrid_score", None)
    return ordered[:limit]


def build_result_context(
    result: dict[str, Any],
    entries_by_slug: dict[str, Entry],
    articles_by_slug: dict[str, AbsorbedArticle],
) -> dict[str, Any]:
    if result["kind"] == "note":
        entry = entries_by_slug[result["slug"]]
        return {
            "title": entry.title,
            "kind": "note",
            "meta": entry.folder or entry.source_name,
            "tags": entry.tags,
            "excerpt": entry.excerpt,
            "content": truncate_text(entry.body, 2200),
            "url": result["url"],
        }

    article = articles_by_slug[result["slug"]]
    return {
        "title": article.title,
        "kind": "article",
        "meta": f"{article.cluster_type}: {article.cluster_key}",
        "tags": article.tags,
        "excerpt": article.summary,
        "content": truncate_text(article.body, 2600),
        "url": result["url"],
    }


def build_hosted_query_corpus(
    config: dict[str, Any],
    *,
    note_char_limit: int = 2200,
    article_char_limit: int = 2600,
) -> list[dict[str, Any]]:
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    topics = load_topic_wikis(config)
    entry_scopes, article_scopes = build_topic_memberships(entries, articles, topics)
    corpus: list[dict[str, Any]] = []

    for entry in entries:
        corpus.append(
            {
                "title": entry.title,
                "kind": "note",
                "meta": entry.folder or entry.source_name,
                "folder": entry.folder,
                "source_name": entry.source_name,
                "source_type": entry.source_type,
                "tags": entry.tags,
                "aliases": entry.aliases,
                "excerpt": entry.excerpt,
                "content": truncate_text(entry.body, note_char_limit),
                "url": f"/entries/{entry.slug}.html",
                "date": entry.date,
                "scopes": entry_scopes.get(entry.id, []),
            }
        )

    for article in articles:
        corpus.append(
            {
                "title": article.title,
                "kind": "article",
                "meta": f"{article.cluster_type}: {article.cluster_key}",
                "folder": article.cluster_key,
                "source_name": article.generated_with,
                "source_type": "article",
                "tags": article.tags,
                "aliases": article.aliases,
                "excerpt": article.summary,
                "content": truncate_text(article.body, article_char_limit),
                "url": f"/articles/{article.slug}.html",
                "date": None,
                "scopes": article_scopes.get(article.id, []),
            }
        )

    return corpus


def fallback_answer_from_sources(query: str, contextual_sources: list[dict[str, Any]]) -> str:
    lines = [f"Best matches for '{query}':"]
    for item in contextual_sources:
        lines.append(f"- {item['title']} ({item['kind']}): {item['excerpt']}")
    return "\n".join(lines)


def answer_query(config: dict[str, Any], query: str, limit: int = 6, scope: str | None = None) -> dict[str, Any]:
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    topics = load_topic_wikis(config)
    entry_scopes, article_scopes = build_topic_memberships(entries, articles, topics)
    lexical_results = build_query_results(
        entries,
        articles,
        query,
        limit=limit,
        scope=scope,
        entry_scopes=entry_scopes,
        article_scopes=article_scopes,
    )
    semantic_hits = semantic_hits_for_query(config, query, scope=scope)
    results = merge_query_results(lexical_results, semantic_hits, entries, articles, limit)
    if not results:
        return {
            "mode": "fallback",
            "answer": "I could not find anything relevant in your wiki yet.",
            "sources": [],
        }

    entries_by_slug = {entry.slug: entry for entry in entries}
    articles_by_slug = {article.slug: article for article in articles}
    contextual_sources = [
        build_result_context(item, entries_by_slug, articles_by_slug) for item in results[:limit]
    ]

    client, model = load_openai_client(config)
    if client is not None and model is not None:
        try:
            response = client.responses.create(
                model=model,
                timeout=float(config["absorb"].get("request_timeout_seconds", 12)),
                input=[
                    {
                        "role": "system",
                        "content": (
                            "Answer the user's question using only the provided wiki sources. "
                            "Be concise, plainspoken, and useful. "
                            "Prefer synthesis over repetition. "
                            "Call out uncertainty if the sources are incomplete."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"question": query, "sources": contextual_sources},
                            ensure_ascii=False,
                            indent=2,
                        ),
                    },
                ],
            )
            return {
                "mode": f"openai:{model}",
                "answer": (response.output_text or "").strip(),
                "sources": results[:limit],
            }
        except Exception:
            pass

    return {
        "mode": "fallback",
        "answer": fallback_answer_from_sources(query, contextual_sources),
        "sources": results[:limit],
    }


def _strip_link_markup_for_target(text: str, target: str) -> tuple[str, int]:
    normalized_target = normalize_title(target)
    replacements = 0

    def replace_dual(match: re.Match[str]) -> str:
        nonlocal replacements
        token = match.group(1).strip()
        label = match.group(2).strip()
        token_target = token.split("|", 1)[0].strip()
        token_label = token.split("|", 1)[1].strip() if "|" in token else token_target
        if normalize_title(token_target) != normalized_target:
            return match.group(0)
        replacements += 1
        return label or token_label

    def replace_single(match: re.Match[str]) -> str:
        nonlocal replacements
        token = match.group(1).strip()
        token_target = token.split("|", 1)[0].strip()
        token_label = token.split("|", 1)[1].strip() if "|" in token else token_target
        if normalize_title(token_target) != normalized_target:
            return match.group(0)
        replacements += 1
        return token_label

    text = DUAL_WIKILINK_RE.sub(replace_dual, text)
    text = WIKILINK_RE.sub(replace_single, text)
    return text, replacements


def apply_lint_fixes(issues: list[dict[str, str]]) -> dict[str, int]:
    fixes_by_file: defaultdict[str, set[str]] = defaultdict(set)
    for issue in issues:
        if issue.get("kind") not in {"ambiguous-link", "unresolved-link"}:
            continue
        file_path = issue.get("file")
        detail = issue.get("detail", "")
        if not file_path or not detail:
            continue
        fixes_by_file[file_path].add(detail)

    fixed_files = 0
    fixed_links = 0
    for file_path, targets in fixes_by_file.items():
        path = Path(file_path)
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        original = text
        local_fixes = 0
        for target in sorted(targets, key=len, reverse=True):
            text, replacements = _strip_link_markup_for_target(text, target)
            local_fixes += replacements
        if text != original:
            path.write_text(text, encoding="utf-8")
            fixed_files += 1
            fixed_links += local_fixes
    return {"fixed_files": fixed_files, "fixed_links": fixed_links}


def lint_wiki(config: dict[str, Any], *, fix: bool = False) -> dict[str, Any]:
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    topics = load_topic_wikis(config)
    link_index, page_refs = build_link_index(entries, articles)
    paths = workspace_paths(config)
    issues: list[dict[str, str]] = []

    def add_issue(severity: str, kind: str, page: str, detail: str, file_path: str | None = None) -> None:
        issue = {"severity": severity, "kind": kind, "page": page, "detail": detail}
        if file_path:
            issue["file"] = file_path
        issues.append(issue)

    def looks_like_attachment(target: str) -> bool:
        lowered = target.lower().strip()
        return any(
            lowered.endswith(ext)
            for ext in (
                ".pdf",
                ".png",
                ".jpg",
                ".jpeg",
                ".gif",
                ".svg",
                ".webp",
                ".xlsx",
                ".xls",
                ".pptx",
                ".ppt",
                ".docx",
                ".doc",
                ".zip",
                ".csv",
            )
        )

    def looks_like_malformed_capture(target: str) -> bool:
        return "\n" in target or len(target.strip()) > 140

    seen_paths: set[str] = set()
    for page_id, page_ref in page_refs.items():
        if page_ref.markdown_path in seen_paths:
            add_issue("error", "duplicate-markdown-path", page_id, page_ref.markdown_path)
        seen_paths.add(page_ref.markdown_path)

    for entry in entries:
        generated_file = paths["wiki_dir"] / "entries" / f"{entry.slug}.md"
        lint_body = entry.body
        if generated_file.exists():
            _, lint_body = split_frontmatter(generated_file.read_text(encoding="utf-8", errors="ignore"))
        for link in extract_wikilinks(lint_body):
            target = link["target"]
            if looks_like_attachment(target) or looks_like_malformed_capture(target):
                continue
            matches = link_index.get(normalize_title(target), [])
            if not matches:
                severity = "warning" if entry.source_type == "document_tree" else "error"
                add_issue(severity, "unresolved-link", entry.title, target, str(generated_file))
            elif len(matches) > 1:
                add_issue("warning", "ambiguous-link", entry.title, target, str(generated_file))
        if not entry.excerpt.strip():
            add_issue("warning", "empty-excerpt", entry.title, "Entry excerpt is empty", str(generated_file))

    for article in articles:
        generated_file = paths["wiki_dir"] / "articles" / f"{article.slug}.md"
        lint_body = article.body
        if generated_file.exists():
            _, lint_body = split_frontmatter(generated_file.read_text(encoding="utf-8", errors="ignore"))
        for link in extract_wikilinks(lint_body):
            target = link["target"]
            if looks_like_attachment(target) or looks_like_malformed_capture(target):
                continue
            matches = link_index.get(normalize_title(target), [])
            if not matches:
                add_issue("error", "unresolved-link", article.title, target, str(generated_file))
            elif len(matches) > 1:
                add_issue("warning", "ambiguous-link", article.title, target, str(generated_file))
        if not article.summary.strip():
            add_issue("warning", "empty-summary", article.title, "Article summary is empty", str(generated_file))

    required_paths = [
        paths["wiki_dir"] / "_index.md",
        paths["wiki_dir"] / "_backlinks.json",
        paths["wiki_dir"] / "_graph.json",
        paths["wiki_dir"] / "_log.md",
        paths["wiki_dir"] / "entries" / "_index.md",
        paths["wiki_dir"] / "articles" / "_index.md",
        paths["wiki_dir"] / "sources" / "_index.md",
        paths["site_dir"] / "index.html",
        paths["site_dir"] / "sources" / "index.html",
        paths["site_dir"] / "graph" / "index.html",
    ]
    for topic in topics:
        required_paths.extend(
            [
                paths["wiki_dir"] / "wikis" / topic.slug / "_index.md",
                paths["site_dir"] / "wikis" / topic.slug / "index.html",
            ]
        )
    for required_path in required_paths:
        if not required_path.exists():
            add_issue("error", "missing-index", str(required_path), "Expected generated file is missing", str(required_path))

    if fix:
        fix_stats = apply_lint_fixes(issues)
        rerun = lint_wiki(config, fix=False)
        rerun["fixes_applied"] = fix_stats
        return rerun

    return {
        "entries": len(entries),
        "articles": len(articles),
        "topics": len(topics),
        "issue_count": len(issues),
        "error_count": sum(1 for issue in issues if issue["severity"] == "error"),
        "warning_count": sum(1 for issue in issues if issue["severity"] == "warning"),
        "issues": issues,
    }


def unique_article_title(title: str, used: set[str], cluster: Cluster) -> str:
    candidate = title.strip() or cluster.display_title
    if candidate not in used:
        used.add(candidate)
        return candidate
    suffix = f" ({cluster.cluster_type}: {cluster.cluster_key})"
    candidate = candidate + suffix
    used.add(candidate)
    return candidate


def absorb_entries(config: dict[str, Any]) -> dict[str, Any]:
    entries = load_raw_entries(config)
    paths = workspace_paths(config)
    absorbed_dir = paths["absorbed_dir"]
    if absorbed_dir.exists():
        shutil.rmtree(absorbed_dir)
    absorbed_dir.mkdir(parents=True, exist_ok=True)

    clusters = build_absorb_clusters(entries, config)
    client, model = load_openai_client(config)
    used_titles: set[str] = set()
    generated_articles: list[AbsorbedArticle] = []
    llm_count = 0
    fallback_count = 0

    max_llm_clusters = int(config["absorb"].get("max_llm_clusters", 10))
    for index, cluster in enumerate(clusters):
        generation_error: str | None = None
        synthesis: dict[str, Any]
        if client is not None and model is not None and index < max_llm_clusters:
            try:
                synthesis = synthesize_article_with_llm(cluster, config, client, model)
                llm_count += 1
            except Exception as exc:  # pragma: no cover - network/runtime dependent
                generation_error = str(exc)
                synthesis = synthesize_article_fallback(cluster)
                synthesis["generation_error"] = generation_error
                fallback_count += 1
        else:
            synthesis = synthesize_article_fallback(cluster)
            fallback_count += 1

        title = unique_article_title(synthesis["title"], used_titles, cluster)
        article_id = sha1(f"{cluster.cluster_type}:{cluster.cluster_key}".encode()).hexdigest()
        article = AbsorbedArticle(
            id=article_id,
            title=title,
            slug=f"{slugify(title)}-{article_id[:8]}",
            article_type="absorbed",
            cluster_type=cluster.cluster_type,
            cluster_key=cluster.cluster_key,
            summary=synthesis["summary"],
            body=synthesis["body"],
            tags=sorted(set(synthesis["tags"]))[:10],
            aliases=sorted(set(cluster.aliases + synthesis["aliases"]))[:12],
            confidence=compute_article_confidence(
                cluster,
                synthesis["generated_with"],
                synthesis.get("generation_error") or generation_error,
            ),
            source_count=len(cluster.entries),
            source_entry_ids=[entry.id for entry in cluster.entries],
            source_note_titles=[entry.title for entry in cluster.entries],
            source_paths=[entry.relative_path for entry in cluster.entries],
            generated_with=synthesis["generated_with"],
            generation_error=synthesis.get("generation_error") or generation_error,
        )
        frontmatter = yaml.safe_dump(article.to_frontmatter(), sort_keys=False, allow_unicode=True)
        (absorbed_dir / f"{article.slug}.md").write_text(f"---\n{frontmatter}---\n\n{article.body}\n")
        generated_articles.append(article)

    manifest = {
        "cluster_count": len(clusters),
        "article_count": len(generated_articles),
        "llm_count": llm_count,
        "fallback_count": fallback_count,
        "used_model": model,
    }
    (absorbed_dir / "_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def build_link_index(entries: list[Entry], articles: list[AbsorbedArticle]) -> tuple[dict[str, list[str]], dict[str, PageRef]]:
    page_refs: dict[str, PageRef] = {}
    link_index: defaultdict[str, list[str]] = defaultdict(list)

    for entry in entries:
        page_id = f"entry:{entry.id}"
        page_refs[page_id] = PageRef(
            page_id=page_id,
            title=entry.title,
            url=f"/entries/{entry.slug}.html",
            markdown_path=f"entries/{entry.slug}.md",
            kind="note",
        )
        keys = {normalize_title(entry.title), normalize_title(entry.relative_path), normalize_title(Path(entry.relative_path).stem)}
        keys.update(normalize_title(alias) for alias in entry.aliases)
        for key in keys:
            if page_id not in link_index[key]:
                link_index[key].append(page_id)

    for article in articles:
        page_id = f"article:{article.id}"
        page_refs[page_id] = PageRef(
            page_id=page_id,
            title=article.title,
            url=f"/articles/{article.slug}.html",
            markdown_path=f"articles/{article.slug}.md",
            kind="article",
        )
        keys = {normalize_title(article.title), normalize_title(article.cluster_key)}
        keys.update(normalize_title(alias) for alias in article.aliases)
        for key in keys:
            if page_id not in link_index[key]:
                link_index[key].append(page_id)

    return dict(link_index), page_refs


def resolve_explicit_links(body: str, link_index: dict[str, list[str]]) -> list[str]:
    resolved: list[str] = []
    for match in WIKILINK_RE.finditer(body):
        token = match.group(1).strip()
        target = token.split("|", 1)[0].strip()
        matches = link_index.get(normalize_title(target), [])
        if len(matches) == 1:
            resolved.append(matches[0])
    return resolved


def dual_link_markdown(
    body: str,
    current_markdown_dir: str,
    link_index: dict[str, list[str]],
    page_refs: dict[str, PageRef],
) -> str:
    current_dir = Path(current_markdown_dir)

    def replace(match: re.Match[str]) -> str:
        token = match.group(1).strip()
        if "|" in token:
            target, label = token.split("|", 1)
        else:
            target, label = token, token
        target = target.strip()
        label = label.strip()
        matches = link_index.get(normalize_title(target), [])
        if len(matches) != 1 or matches[0] not in page_refs:
            return match.group(0)
        page = page_refs[matches[0]]
        relative_path = os.path.relpath(page.markdown_path, start=current_dir).replace(os.sep, "/")
        return f"[[{target}|{label}]] ([{label}]({relative_path}))"

    return WIKILINK_RE.sub(replace, body)


def load_topic_wikis(config: dict[str, Any]) -> list[TopicWiki]:
    return [
        TopicWiki(
            slug=str(topic["slug"]),
            title=str(topic["title"]),
            description=str(topic.get("description") or ""),
            tags=[str(tag).lower() for tag in topic.get("tags", [])],
            folders=[str(value) for value in topic.get("folders", [])],
            source_names=[str(value).lower() for value in topic.get("source_names", [])],
            source_types=[str(value).lower() for value in topic.get("source_types", [])],
        )
        for topic in config.get("topic_wikis", [])
    ]


def _matches_folder(folder: str, patterns: list[str]) -> bool:
    return bool(folder) and any(fnmatch(folder, pattern) for pattern in patterns)


def topic_has_criteria(topic: TopicWiki) -> bool:
    return bool(topic.tags or topic.folders or topic.source_names or topic.source_types)


def entry_matches_topic(entry: Entry, topic: TopicWiki) -> bool:
    if not topic_has_criteria(topic):
        return False
    entry_tags = {tag.lower() for tag in entry.tags}
    return any(
        (
            bool(topic.tags and entry_tags.intersection(topic.tags)),
            bool(topic.folders and _matches_folder(entry.folder, topic.folders)),
            bool(topic.source_names and entry.source_name.lower() in topic.source_names),
            bool(topic.source_types and entry.source_type.lower() in topic.source_types),
        )
    )


def article_matches_topic(article: AbsorbedArticle, topic: TopicWiki, entries_by_id: dict[str, Entry]) -> bool:
    if not topic_has_criteria(topic):
        return False
    article_tags = {tag.lower() for tag in article.tags}
    if topic.tags and article_tags.intersection(topic.tags):
        return True
    if topic.folders and _matches_folder(article.cluster_key, topic.folders):
        return True
    for entry_id in article.source_entry_ids:
        entry = entries_by_id.get(entry_id)
        if entry and entry_matches_topic(entry, topic):
            return True
    return False


def build_topic_memberships(
    entries: list[Entry],
    articles: list[AbsorbedArticle],
    topics: list[TopicWiki],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    entries_by_id = {entry.id: entry for entry in entries}
    entry_scopes = {
        entry.id: [topic.slug for topic in topics if entry_matches_topic(entry, topic)]
        for entry in entries
    }
    article_scopes = {
        article.id: [topic.slug for topic in topics if article_matches_topic(article, topic, entries_by_id)]
        for article in articles
    }
    return entry_scopes, article_scopes


def render_markdown(body: str, link_index: dict[str, list[str]], page_refs: dict[str, PageRef]) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group(1).strip()
        if "|" in token:
            target, label = token.split("|", 1)
        else:
            target, label = token, token
        matches = link_index.get(normalize_title(target.strip()), [])
        if len(matches) == 1:
            page = page_refs[matches[0]]
            return f"[{label.strip()}]({page.url})"
        return label.strip()

    replaced = WIKILINK_RE.sub(replace, body)
    return markdown.markdown(
        replaced,
        extensions=["extra", "toc", "sane_lists", "fenced_code", "tables"],
    )


def outgoing_page_refs(body: str, link_index: dict[str, list[str]], page_refs: dict[str, PageRef], current_page_id: str) -> list[PageRef]:
    refs: list[PageRef] = []
    seen: set[str] = set()
    for target_page_id in resolve_explicit_links(body, link_index):
        if target_page_id == current_page_id or target_page_id in seen or target_page_id not in page_refs:
            continue
        seen.add(target_page_id)
        refs.append(page_refs[target_page_id])
    return refs


def significant_tokens(text: str) -> set[str]:
    return {
        token
        for token in TOKEN_RE.findall(text.lower())
        if len(token) >= 3 and token not in STOPWORD_TOKENS
    }


def build_related_page_index(
    entries: list[Entry],
    articles: list[AbsorbedArticle],
    config: dict[str, Any] | None = None,
    semantic_index: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    page_meta: dict[str, dict[str, Any]] = {}
    token_index: defaultdict[str, set[str]] = defaultdict(set)
    tag_index: defaultdict[str, set[str]] = defaultdict(set)
    folder_index: defaultdict[str, set[str]] = defaultdict(set)
    source_index: defaultdict[str, set[str]] = defaultdict(set)

    for entry in entries:
        page_id = f"entry:{entry.id}"
        tokens = significant_tokens(" ".join([entry.title, entry.folder, *entry.aliases, entry.excerpt]))
        tags = {tag.lower() for tag in entry.tags}
        folder_key = entry.folder.lower().strip()
        source_key = entry.source_name.lower().strip()
        page_meta[page_id] = {
            "tokens": tokens,
            "tags": tags,
            "folder": folder_key,
            "source": source_key,
            "kind": "note",
        }
        for token in tokens:
            token_index[token].add(page_id)
        for tag in tags:
            tag_index[tag].add(page_id)
        if folder_key:
            folder_index[folder_key].add(page_id)
        if source_key:
            source_index[source_key].add(page_id)

    for article in articles:
        page_id = f"article:{article.id}"
        tokens = significant_tokens(" ".join([article.title, article.cluster_key, *article.aliases, article.summary]))
        tags = {tag.lower() for tag in article.tags}
        folder_key = article.cluster_key.lower().strip()
        source_key = article.generated_with.lower().strip()
        page_meta[page_id] = {
            "tokens": tokens,
            "tags": tags,
            "folder": folder_key,
            "source": source_key,
            "kind": "article",
        }
        for token in tokens:
            token_index[token].add(page_id)
        for tag in tags:
            tag_index[tag].add(page_id)
        if folder_key:
            folder_index[folder_key].add(page_id)
        if source_key:
            source_index[source_key].add(page_id)

    related: dict[str, list[str]] = {}
    for page_id, meta in page_meta.items():
        candidates: set[str] = set()
        for token in meta["tokens"]:
            candidates.update(token_index[token])
        for tag in meta["tags"]:
            candidates.update(tag_index[tag])
        if meta["folder"]:
            candidates.update(folder_index[meta["folder"]])
        if meta["source"]:
            candidates.update(source_index[meta["source"]])
        candidates.discard(page_id)

        scored: list[tuple[int, str]] = []
        for candidate_id in candidates:
            candidate = page_meta[candidate_id]
            shared_tags = len(meta["tags"].intersection(candidate["tags"]))
            shared_tokens = len(meta["tokens"].intersection(candidate["tokens"]))
            score = shared_tags * 6 + shared_tokens * 2
            if meta["folder"] and meta["folder"] == candidate["folder"]:
                score += 3
            if meta["source"] and meta["source"] == candidate["source"]:
                score += 1
            if meta["kind"] != candidate["kind"]:
                score += 1
            if score >= 6:
                scored.append((score, candidate_id))

        if semantic_index and semantic_index.get("items"):
            min_similarity = float((config or {}).get("semantic", {}).get("min_similarity", 0.3))
            vectors = {
                item["page_id"]: item.get("vector") or []
                for item in semantic_index.get("items", [])
                if item.get("page_id") in page_meta
            }
            source_vector = vectors.get(page_id)
            if source_vector:
                for candidate_id, candidate_vector in vectors.items():
                    if candidate_id == page_id or not candidate_vector:
                        continue
                    similarity = cosine_similarity(source_vector, candidate_vector)
                    if similarity < min_similarity:
                        continue
                    bonus = max(1, int(round(similarity * 20)))
                    scored.append((bonus, candidate_id))

        best_scores: dict[str, int] = {}
        for score, candidate_id in scored:
            best_scores[candidate_id] = max(score, best_scores.get(candidate_id, 0))
        ordered = sorted(best_scores.items(), key=lambda item: (-item[1], item[0]))
        limit = int((config or {}).get("semantic", {}).get("max_related_neighbors", 6))
        related[page_id] = [candidate_id for candidate_id, _ in ordered[:limit]]
    return related


def graph_payload(
    entries: list[Entry],
    articles: list[AbsorbedArticle],
    backlinks: dict[str, list[str]],
    page_refs: dict[str, PageRef],
    note_to_articles: dict[str, list[AbsorbedArticle]],
    related_pages: dict[str, list[str]],
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    degree: Counter[str] = Counter()
    entries_by_id = {entry.id: entry for entry in entries}

    for page_id, page in page_refs.items():
        node_meta = {"kind": page.kind}
        if page_id.startswith("entry:"):
            entry = entries_by_id.get(page_id.split(":", 1)[1])
            if entry:
                node_meta.update(
                    {
                        "tags": entry.tags,
                        "meta": entry.folder or entry.source_name,
                        "date": entry.date,
                    }
                )
        nodes.append(
            {
                "id": page_id,
                "title": page.title,
                "url": page.url,
                **node_meta,
            }
        )

    seen_edges: set[tuple[str, str, str]] = set()
    for target_page_id, source_ids in backlinks.items():
        for source_id in source_ids:
            if source_id not in page_refs or target_page_id not in page_refs:
                continue
            edge = (source_id, target_page_id, "link")
            if edge in seen_edges:
                continue
            seen_edges.add(edge)
            degree[source_id] += 1
            degree[target_page_id] += 1
            edges.append({"source": source_id, "target": target_page_id, "type": "link"})

    for entry_id, articles_for_note in note_to_articles.items():
        source_page_id = f"entry:{entry_id}"
        for article in articles_for_note:
            target_page_id = f"article:{article.id}"
            edge = (source_page_id, target_page_id, "absorbed")
            if source_page_id not in page_refs or target_page_id not in page_refs or edge in seen_edges:
                continue
            seen_edges.add(edge)
            degree[source_page_id] += 1
            degree[target_page_id] += 1
            edges.append({"source": source_page_id, "target": target_page_id, "type": "absorbed"})

    for source_id, target_ids in related_pages.items():
        for target_id in target_ids[:3]:
            if source_id not in page_refs or target_id not in page_refs:
                continue
            ordered_source, ordered_target = sorted([source_id, target_id])
            edge = (ordered_source, ordered_target, "related")
            if edge in seen_edges:
                continue
            seen_edges.add(edge)
            degree[source_id] += 1
            degree[target_id] += 1
            edges.append({"source": source_id, "target": target_id, "type": "related"})

    for node in nodes:
        node["degree"] = degree.get(node["id"], 0)

    hubs = sorted(nodes, key=lambda item: (-item["degree"], item["title"].lower()))[:20]
    orphans = sorted((node for node in nodes if node["degree"] == 0), key=lambda item: item["title"].lower())[:50]
    return {"nodes": nodes, "edges": edges, "hubs": hubs, "orphans": orphans}


def html_shell(title: str, body: str, *, search_path: str = "/search-index.json") -> str:
    css = """
    @import url('https://fonts.googleapis.com/css2?family=Newsreader:opsz,wght@6..72,400;6..72,500;6..72,600&family=Instrument+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@500;700&display=swap');
    :root {
      color-scheme: light;
      --paper: #f5f1e8;
      --paper-2: #efe7da;
      --panel: rgba(252, 249, 243, 0.88);
      --panel-strong: rgba(255, 253, 249, 0.94);
      --line: #d6cbb8;
      --line-strong: #b8a88f;
      --ink: #2c241d;
      --muted: #66584b;
      --subtle: #8a7a69;
      --accent: #1f4c5c;
      --accent-soft: rgba(31, 76, 92, 0.08);
      --rust: #b66a3c;
      --rust-soft: rgba(182, 106, 60, 0.08);
      --success: #2f6b4f;
      --shadow: 0 18px 40px rgba(44, 36, 29, 0.06);
    }
    * { box-sizing: border-box; }
    html { background: var(--paper); }
    body {
      margin: 0;
      color: var(--ink);
      background:
        radial-gradient(circle at top left, rgba(182, 106, 60, 0.08), transparent 28%),
        linear-gradient(180deg, #f8f3ea 0%, var(--paper) 100%);
      font-family: "Newsreader", Georgia, serif;
    }
    body::before {
      content: "";
      position: fixed;
      inset: 0;
      pointer-events: none;
      background:
        linear-gradient(to right, rgba(214, 203, 184, 0.22) 1px, transparent 1px),
        linear-gradient(to bottom, rgba(214, 203, 184, 0.16) 1px, transparent 1px);
      background-size: 32px 32px;
      mask-image: linear-gradient(180deg, rgba(0,0,0,0.32), transparent 72%);
    }
    a { color: var(--accent); }
    p, li { line-height: 1.65; }
    code, .mono { font-family: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace; }
    .shell { width: min(1460px, calc(100vw - 32px)); margin: 0 auto; padding: 18px 0 32px; }
    .workspace { display: grid; grid-template-columns: 290px minmax(0, 1fr); gap: 22px; align-items: start; }
    .rail {
      position: sticky;
      top: 18px;
      display: grid;
      gap: 16px;
      padding: 18px;
      background: var(--panel);
      border: 1px solid var(--line);
      box-shadow: var(--shadow);
      backdrop-filter: blur(12px);
    }
    .stage { min-width: 0; display: grid; gap: 18px; }
    .brand {
      text-decoration: none;
      color: var(--ink);
      display: block;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--line);
    }
    .brand::before {
      content: "Joybrain Companion";
      display: inline-block;
      margin-bottom: 12px;
      padding: 4px 9px;
      border: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.55);
      color: var(--subtle);
      font: 700 11px/1 "Instrument Sans", sans-serif;
      letter-spacing: 0.12em;
      text-transform: uppercase;
    }
    .brand h1 {
      margin: 0;
      font-size: clamp(2rem, 2.8vw, 3rem);
      line-height: 0.95;
      letter-spacing: -0.04em;
    }
    .brand p {
      margin: 12px 0 0;
      color: var(--muted);
      font: 500 0.97rem/1.5 "Instrument Sans", sans-serif;
    }
    .rail-card {
      padding: 14px 0 0;
      border-top: 1px solid var(--line);
    }
    .rail-card:first-of-type {
      padding-top: 0;
      border-top: 0;
    }
    .nav {
      display: grid;
      gap: 6px;
    }
    .nav a {
      display: flex;
      align-items: center;
      justify-content: space-between;
      text-decoration: none;
      color: var(--muted);
      padding: 10px 12px;
      border: 1px solid transparent;
      background: transparent;
      font: 600 0.84rem/1 "Instrument Sans", sans-serif;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      transition: 120ms ease;
    }
    .nav a::after {
      content: "→";
      opacity: 0;
      transform: translateX(-4px);
      transition: 120ms ease;
    }
    .nav a:hover {
      color: var(--ink);
      border-color: var(--line);
      background: rgba(255, 255, 255, 0.56);
    }
    .nav a:hover::after {
      opacity: 1;
      transform: translateX(0);
    }
    .search-wrap {
      display: grid;
      gap: 8px;
    }
    .search {
      width: 100%;
      padding: 14px 14px;
      border: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.6);
      color: var(--ink);
      font: 500 0.94rem/1.25 "Instrument Sans", sans-serif;
    }
    .search::placeholder {
      color: var(--subtle);
      letter-spacing: 0.06em;
      text-transform: uppercase;
      font-size: 0.76rem;
    }
    .search-results {
      display: grid;
      gap: 8px;
      max-height: 320px;
      overflow: auto;
    }
    .search-results.hidden { display: none; }
    .workspace-note {
      color: var(--subtle);
      font: 500 0.82rem/1.5 "Instrument Sans", sans-serif;
    }
    .grid { display: grid; grid-template-columns: minmax(0, 1fr) 330px; gap: 18px; }
    .wide-grid { display: grid; grid-template-columns: minmax(0, 1.18fr) minmax(300px, 0.82fr); gap: 18px; }
    .split-panels { display: grid; gap: 18px; grid-template-columns: minmax(0, 1.12fr) minmax(300px, 0.88fr); }
    .card {
      position: relative;
      background: var(--panel-strong);
      border: 1px solid var(--line);
      box-shadow: var(--shadow);
      padding: 22px;
      overflow: hidden;
    }
    .card::before {
      content: "";
      position: absolute;
      inset: 0 auto auto 0;
      width: 100%;
      height: 42px;
      background: linear-gradient(180deg, rgba(31, 76, 92, 0.06), transparent);
      border-bottom: 1px solid rgba(214, 203, 184, 0.68);
      pointer-events: none;
    }
    .card > * { position: relative; }
    .hero {
      min-height: 220px;
      background:
        radial-gradient(circle at top right, rgba(31, 76, 92, 0.1), transparent 32%),
        linear-gradient(180deg, rgba(182, 106, 60, 0.06), transparent 38%),
        var(--panel-strong);
    }
    .hero::after {
      content: "";
      position: absolute;
      right: -1px;
      top: -1px;
      width: 110px;
      height: 110px;
      border-left: 1px solid rgba(214, 203, 184, 0.72);
      border-bottom: 1px solid rgba(214, 203, 184, 0.72);
      background: linear-gradient(135deg, rgba(182, 106, 60, 0.12), transparent 62%);
    }
    .meta, .meta a, .eyebrow, .pill, .kicker {
      font-family: "Instrument Sans", sans-serif;
    }
    .meta, .meta a {
      color: var(--subtle);
      font-size: 0.78rem;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      line-height: 1.45;
    }
    .kicker {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 9px;
      border: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.56);
      color: var(--accent);
      font-size: 0.72rem;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      font-weight: 700;
    }
    h1, h2, h3 {
      margin-top: 0;
      line-height: 1.02;
      letter-spacing: -0.03em;
    }
    h1 { font-size: clamp(2.3rem, 4vw, 4.35rem); margin-bottom: 12px; }
    h2 { font-size: clamp(1.35rem, 1.75vw, 1.9rem); margin-bottom: 10px; }
    h3 { font-size: 1.12rem; margin-bottom: 8px; }
    article.card h1 + .muted { font-size: 1.08rem; max-width: 58ch; }
    .muted {
      color: var(--muted);
      font-family: "Instrument Sans", sans-serif;
    }
    .list, .source-grid, .results-grid, .starter-list, .chat-shell, .bar-list, .timeline-list, .key-value-list {
      display: grid;
      gap: 10px;
    }
    .list a { text-decoration: none; }
    .entry-link, .mini-card, .stat, .metric-card, .timeline-item, .key-value, .step-card {
      background: rgba(255, 255, 255, 0.68);
      border: 1px solid var(--line);
      transition: 120ms ease;
    }
    .entry-link {
      display: block;
      padding: 14px;
      color: var(--ink);
    }
    .entry-link:hover {
      transform: translateY(-1px);
      border-color: var(--line-strong);
      background: #fffdfa;
    }
    .entry-link strong { display: block; margin-bottom: 5px; font-size: 1.02rem; }
    .chip-list { display: flex; flex-wrap: wrap; gap: 8px; }
    .chip, .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 9px;
      border: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.52);
      color: var(--accent);
      text-decoration: none;
      font-size: 0.74rem;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      font-weight: 600;
    }
    .section-heading {
      display: flex;
      align-items: end;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 12px;
      padding-bottom: 10px;
      border-bottom: 1px solid var(--line);
    }
    .eyebrow {
      color: var(--subtle);
      font-size: 0.72rem;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      font-weight: 700;
    }
    .content-grid, .data-grid, .step-grid, .stat-grid {
      display: grid;
      gap: 10px;
    }
    .content-grid { grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); }
    .data-grid { grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); }
    .step-grid { grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); }
    .stat-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .mini-card, .stat, .metric-card, .step-card, .timeline-item, .key-value { padding: 14px; }
    .metric-card strong, .stat strong {
      display: block;
      font-size: 1.55rem;
      line-height: 1;
      margin-bottom: 6px;
    }
    .metric-card::after {
      content: "";
      position: absolute;
      top: -1px;
      right: -1px;
      width: 30px;
      height: 30px;
      border-left: 1px solid var(--line);
      border-bottom: 1px solid var(--line);
      background: var(--rust-soft);
    }
    .bar-row {
      display: grid;
      gap: 10px;
      grid-template-columns: minmax(140px, 1.1fr) minmax(0, 3fr) auto;
      align-items: center;
    }
    .bar-label, .bar-value, .step-card strong {
      font-family: "Instrument Sans", sans-serif;
      text-transform: uppercase;
      letter-spacing: 0.08em;
    }
    .bar-label {
      color: var(--ink);
      font-size: 0.8rem;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .bar-track {
      position: relative;
      height: 12px;
      overflow: hidden;
      border: 1px solid var(--line);
      background: var(--paper-2);
    }
    .bar-fill {
      position: absolute;
      inset: 0 auto 0 0;
      background: linear-gradient(90deg, var(--accent), var(--rust));
    }
    .bar-value { color: var(--subtle); font-size: 0.76rem; font-weight: 700; }
    .button-row, .hero-actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 16px; }
    .button {
      border: 1px solid var(--accent);
      background: var(--accent);
      color: #f9f5ef;
      padding: 12px 14px;
      cursor: pointer;
      font: 700 0.78rem/1 "Instrument Sans", sans-serif;
      letter-spacing: 0.12em;
      text-transform: uppercase;
    }
    .button.secondary {
      background: transparent;
      color: var(--ink);
      border-color: var(--line-strong);
    }
    .button:hover { filter: brightness(1.03); }
    .filter-bar {
      display: grid;
      gap: 10px;
      grid-template-columns: minmax(0, 2fr) repeat(3, minmax(0, 1fr));
      margin-bottom: 16px;
    }
    .filter-input, .filter-select, .chat-input {
      width: 100%;
      padding: 14px 12px;
      border: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.72);
      color: var(--ink);
      font: 500 0.94rem/1.35 "Instrument Sans", sans-serif;
    }
    .chat-input { min-height: 132px; resize: vertical; }
    .callout, .mode-banner, .empty-state {
      padding: 16px 18px;
      border: 1px solid var(--line-strong);
      background: linear-gradient(180deg, rgba(31, 76, 92, 0.05), rgba(255, 252, 247, 0.96));
      font-family: "Instrument Sans", sans-serif;
    }
    .command-block, pre {
      margin-top: 10px;
      padding: 12px 14px;
      overflow: auto;
      white-space: pre-wrap;
      word-break: break-word;
      border: 1px solid #274958;
      background: #243943;
      color: #f8f3eb;
      font: 500 0.82rem/1.55 "JetBrains Mono", monospace;
    }
    .timeline-item, .key-value { display: flex; justify-content: space-between; gap: 14px; }
    .answer-panel { white-space: pre-wrap; line-height: 1.68; }
    .starter {
      padding: 12px 14px;
      border: 1px dashed var(--line-strong);
      background: rgba(255, 255, 255, 0.52);
      color: var(--ink);
      cursor: pointer;
      text-align: left;
      font: 500 0.92rem/1.4 "Instrument Sans", sans-serif;
    }
    .bookmark-highlight { background: linear-gradient(180deg, rgba(182, 106, 60, 0.06), rgba(255, 255, 255, 0.78)); }
    hr { border: 0; border-top: 1px solid var(--line); }
    @media (max-width: 1120px) {
      .workspace { grid-template-columns: 1fr; }
      .rail { position: static; }
      .grid, .wide-grid, .split-panels, .filter-bar { grid-template-columns: 1fr; }
    }
    @media (max-width: 720px) {
      .shell { width: min(100vw - 18px, 1460px); }
      .stat-grid, .data-grid, .content-grid, .step-grid { grid-template-columns: 1fr; }
      h1 { font-size: 2.25rem; }
    }
    """
    script = f"""
    <script>
    const searchInput = document.querySelector('[data-search-input]');
    const resultsBox = document.querySelector('[data-search-results]');
    let searchItems = [];
    async function loadSearchItems() {{
      if (searchItems.length) return searchItems;
      const response = await fetch('{search_path}');
      searchItems = await response.json();
      return searchItems;
    }}
    function rank(items, query) {{
      const terms = query.toLowerCase().match(/[a-z0-9]+/g) || [];
      return items.map((item) => {{
        const hay = `${{item.title}} ${{(item.tags || []).join(' ')}} ${{(item.aliases || []).join(' ')}} ${{item.meta || ''}} ${{item.excerpt || ''}}`.toLowerCase();
        let score = 0;
        for (const term of terms) {{
          if (item.title.toLowerCase().includes(term)) score += 5;
          if (((item.tags || []).join(' ')).toLowerCase().includes(term)) score += 3;
          if (hay.includes(term)) score += 1;
        }}
        return {{ item, score }};
      }}).filter((row) => row.score > 0).sort((a, b) => b.score - a.score).slice(0, 8);
    }}
    if (searchInput && resultsBox) {{
      searchInput.addEventListener('input', async (event) => {{
        const query = event.target.value.trim();
        if (!query) {{
          resultsBox.classList.add('hidden');
          resultsBox.innerHTML = '';
          return;
        }}
        const items = await loadSearchItems();
        const rows = rank(items, query);
        resultsBox.classList.remove('hidden');
        resultsBox.innerHTML = rows.length ? rows.map((row) => `
          <a class="entry-link" href="${{row.item.url}}">
            <strong>${{row.item.title}}</strong>
            <span class="muted">${{row.item.kind}} · ${{row.item.meta || ''}}</span>
            <div>${{row.item.excerpt || ''}}</div>
          </a>
        `).join('') : '<div class="entry-link">No matches.</div>';
      }});
    }}
    </script>
    """
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escape(title)}</title>
  <style>{css}</style>
</head>
<body>
  <div class="shell">
    <div class="workspace">
      <aside class="rail">
        <a class="brand" href="/index.html">
          <h1>Personal Wiki</h1>
          <p>Write in Obsidian. Use the companion app to capture outside material, search everything, and synthesize patterns across the vault.</p>
        </a>
        <div class="rail-card">
          <div class="workspace-note">Command desk</div>
          <div class="nav">
            <a href="/index.html">Home</a>
            <a href="/chat/index.html">Ask</a>
            <a href="/sources/index.html">Capture</a>
            <a href="/browse/index.html">Browse</a>
            <a href="/articles/index.html">Articles</a>
            <a href="/graph/index.html">Graph</a>
            <a href="/bookmarks/index.html">Bookmarks</a>
          </div>
        </div>
        <div class="rail-card search-wrap">
          <div class="workspace-note">Search across notes, articles, tags, folders</div>
          <input class="search" data-search-input placeholder="Search your vault..." />
          <div class="search-results hidden" data-search-results></div>
        </div>
        <div class="rail-card">
          <div class="workspace-note">Model</div>
          <div class="entry-link">
            <strong>Obsidian is the writing home.</strong>
            <div class="muted">This UI is for capture, retrieval, linked context, and synthesis.</div>
          </div>
        </div>
      </aside>
      <main class="stage">
        {body}
      </main>
    </div>
  </div>
  {script}
</body>
</html>
"""


def build_site(config: dict[str, Any]) -> dict[str, int]:
    ensure_obsidian_scaffold(config)
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    topic_wikis = load_topic_wikis(config)
    link_index, page_refs = build_link_index(entries, articles)
    entries_by_id = {entry.id: entry for entry in entries}
    entry_scopes, article_scopes = build_topic_memberships(entries, articles, topic_wikis)
    semantic_index = build_semantic_index(config, entries, articles, entry_scopes, article_scopes)
    related_pages = build_related_page_index(entries, articles, config=config, semantic_index=semantic_index)
    add_log = load_add_log(config, limit=80)

    note_to_articles: defaultdict[str, list[AbsorbedArticle]] = defaultdict(list)
    for article in articles:
        for entry_id in article.source_entry_ids:
            note_to_articles[entry_id].append(article)

    backlinks: defaultdict[str, list[str]] = defaultdict(list)
    for entry in entries:
        for target_page_id in resolve_explicit_links(entry.body, link_index):
            backlinks[target_page_id].append(f"entry:{entry.id}")
    for article in articles:
        for target_page_id in resolve_explicit_links(article.body, link_index):
            backlinks[target_page_id].append(f"article:{article.id}")
        for entry_id in article.source_entry_ids:
            backlinks[f"entry:{entry_id}"].append(f"article:{article.id}")

    paths = workspace_paths(config)
    wiki_dir = paths["wiki_dir"]
    site_dir = paths["site_dir"]
    if wiki_dir.exists():
        shutil.rmtree(wiki_dir)
    if site_dir.exists():
        shutil.rmtree(site_dir)

    site_entries = site_dir / "entries"
    site_articles = site_dir / "articles"
    site_browse = site_dir / "browse"
    site_bookmarks = site_dir / "bookmarks"
    site_bookmark_insights = site_bookmarks / "insights"
    site_sources = site_dir / "sources"
    site_graph = site_dir / "graph"
    site_topics = site_dir / "topics"
    site_wikis = site_dir / "wikis"
    site_chat = site_dir / "chat"
    wiki_entries = wiki_dir / "entries"
    wiki_articles = wiki_dir / "articles"
    wiki_sources = wiki_dir / "sources"
    wiki_wikis = wiki_dir / "wikis"
    for directory in (
        site_entries,
        site_articles,
        site_browse,
        site_bookmarks,
        site_bookmark_insights,
        site_sources,
        site_graph,
        site_topics,
        site_wikis,
        site_chat,
        wiki_entries,
        wiki_articles,
        wiki_sources,
        wiki_wikis,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    search_items: list[dict[str, Any]] = []
    tag_map: defaultdict[str, list[dict[str, str]]] = defaultdict(list)

    def render_bar_rows(counter: Counter[str], limit: int = 8) -> str:
        top_rows = counter.most_common(limit)
        if not top_rows:
            return "<div class='empty-state'>No data yet.</div>"
        max_count = max(count for _, count in top_rows) or 1
        return "".join(
            f"""
            <div class="bar-row">
              <div class="bar-label">{escape(label)}</div>
              <div class="bar-track"><span class="bar-fill" style="width:{max(10, round((count / max_count) * 100))}%"></span></div>
              <div class="bar-value">{count}</div>
            </div>
            """
            for label, count in top_rows
        )

    def render_ref_cards(refs: list[PageRef], empty_text: str) -> str:
        if not refs:
            return f"<div class='entry-link'>{escape(empty_text)}</div>"
        return "".join(
            f'<a class="entry-link" href="{ref.url}"><strong>{escape(ref.title)}</strong><span class="muted">{escape(ref.kind)}</span></a>'
            for ref in refs
        )

    def merged_linked_refs(current_page_id: str, body: str) -> list[PageRef]:
        explicit = outgoing_page_refs(body, link_index, page_refs, current_page_id)
        merged: list[PageRef] = []
        seen = {ref.page_id for ref in explicit}
        merged.extend(explicit)
        for related_id in related_pages.get(current_page_id, []):
            if related_id == current_page_id or related_id in seen or related_id not in page_refs:
                continue
            merged.append(page_refs[related_id])
            seen.add(related_id)
        return merged[:8]

    for entry in entries:
        body_html = render_markdown(entry.body, link_index, page_refs)
        article_refs = sorted(note_to_articles.get(entry.id, []), key=lambda item: item.title.lower())
        linked_refs = merged_linked_refs(f"entry:{entry.id}", entry.body)
        backlinks_html = ""
        linked_backrefs = sorted(set(backlinks.get(f"entry:{entry.id}", [])))
        if linked_backrefs:
            refs = [
                page_refs[page_id]
                for page_id in linked_backrefs
                if page_id in page_refs and page_id != f"entry:{entry.id}"
            ]
            items = render_ref_cards(refs, "No backlinks.")
            if items:
                backlinks_html = f"<div class='card'><h2>Backlinks</h2><div class='list'>{items}</div></div>"

        absorbed_html = ""
        if article_refs:
            items = "".join(
                f'<a class="entry-link" href="/articles/{article.slug}.html"><strong>{escape(article.title)}</strong><span class="muted">{escape(article.cluster_type)}</span><div>{escape(article.summary)}</div></a>'
                for article in article_refs
            )
            absorbed_html = f"<div class='card'><h2>Absorbed Into</h2><div class='list'>{items}</div></div>"
        linked_docs_html = f"<div class='card'><h2>Linked Docs</h2><div class='list'>{render_ref_cards(linked_refs, 'No linked documents yet.')}</div></div>"

        tag_html = "".join(
            f'<a class="chip" href="/topics/{slugify(tag)}.html">#{escape(tag)}</a>' for tag in entry.tags
        ) or "<span class='muted'>No tags</span>"
        meta_bits = [entry.source_name]
        if entry.folder:
            meta_bits.append(entry.folder)
        if entry.date:
            meta_bits.append(entry.date)
        page_body = f"""
        <div class="grid">
          <article class="card">
            <p class="meta">{escape(" · ".join(meta_bits))}</p>
            <h1>{escape(entry.title)}</h1>
            <p class="muted">{escape(entry.excerpt)}</p>
            <div class="chip-list">{tag_html}</div>
            <hr style="border:none;border-top:1px solid var(--line);margin:22px 0" />
            {body_html}
          </article>
          <aside class="list">
            <div class="card">
              <h2>Source</h2>
              <p class="meta">{escape(entry.source_path)}</p>
              <p class="meta">Relative path: <span class="mono">{escape(entry.relative_path)}</span></p>
              <p class="meta">Entry ID: <code>{entry.id[:12]}</code></p>
            </div>
            {linked_docs_html}
            {absorbed_html}
            {backlinks_html}
          </aside>
        </div>
        """
        (site_entries / f"{entry.slug}.html").write_text(
            html_shell(entry.title, page_body, search_path="../search-index.json")
        )

        wiki_text = yaml.safe_dump(
            {
                "title": entry.title,
                "slug": entry.slug,
                "kind": "note",
                "source_name": entry.source_name,
                "source_type": entry.source_type,
                "relative_path": entry.relative_path,
                "tags": entry.tags,
                "aliases": entry.aliases,
                "date": entry.date,
                "topic_scopes": entry_scopes.get(entry.id, []),
                "linked_docs": [ref.title for ref in linked_refs],
                "absorbed_into": [article.title for article in article_refs],
                "backlinks": [page_refs[page_id].title for page_id in linked_backrefs if page_id in page_refs],
            },
            sort_keys=False,
            allow_unicode=True,
        )
        dual_body = dual_link_markdown(entry.body, "entries", link_index, page_refs)
        (wiki_entries / f"{entry.slug}.md").write_text(f"---\n{wiki_text}---\n\n{dual_body}\n")
        note_meta = entry.folder or entry.source_name
        note_item = {
            "title": entry.title,
            "url": f"/entries/{entry.slug}.html",
            "meta": note_meta,
            "kind": "note",
            "tags": entry.tags,
            "excerpt": entry.excerpt,
            "source_name": entry.source_name,
            "source_type": entry.source_type,
            "folder": entry.folder,
            "date": entry.date,
            "aliases": entry.aliases,
        }
        if entry.source_type == "fieldtheory_jsonl":
            note_item.update(
                {
                    "meta": f"{bookmark_author_label(entry)} · {entry.folder or entry.source_name}",
                    "author": bookmark_author_label(entry),
                    "language": bookmark_language(entry),
                    "domains": bookmark_domains(entry),
                    "likes": bookmark_metric(entry, "likeCount"),
                    "reposts": bookmark_metric(entry, "repostCount"),
                    "replies": bookmark_metric(entry, "replyCount"),
                    "bookmark_count": bookmark_metric(entry, "bookmarkCount"),
                }
            )
        search_items.append(note_item)
        note_item["scopes"] = entry_scopes.get(entry.id, [])
        for tag in entry.tags:
            tag_map[tag].append(note_item)

    for article in articles:
        body_html = render_markdown(article.body, link_index, page_refs)
        linked_refs = merged_linked_refs(f"article:{article.id}", article.body)
        source_note_cards = "".join(
            f'<a class="entry-link" href="/entries/{entries_by_id[entry_id].slug}.html"><strong>{escape(entries_by_id[entry_id].title)}</strong><span class="muted">source note</span></a>'
            for entry_id in article.source_entry_ids
            if entry_id in entries_by_id
        )
        backlink_ids = sorted(set(backlinks.get(f"article:{article.id}", [])))
        backlink_cards = "".join(
            f'<a class="entry-link" href="{page_refs[page_id].url}"><strong>{escape(page_refs[page_id].title)}</strong><span class="muted">{escape(page_refs[page_id].kind)}</span></a>'
            for page_id in backlink_ids
            if page_id in page_refs and page_id != f"article:{article.id}"
        )
        tag_html = "".join(
            f'<a class="chip" href="/topics/{slugify(tag)}.html">#{escape(tag)}</a>' for tag in article.tags
        ) or "<span class='muted'>No tags</span>"
        page_body = f"""
        <div class="grid">
          <article class="card">
            <p class="meta">{escape(article.cluster_type)} · {escape(article.generated_with)} · {escape(article.confidence)} confidence</p>
            <h1>{escape(article.title)}</h1>
            <p class="muted">{escape(article.summary)}</p>
            <div class="chip-list">{tag_html}</div>
            <hr style="border:none;border-top:1px solid var(--line);margin:22px 0" />
            {body_html}
          </article>
          <aside class="list">
            <div class="card">
              <h2>Cluster</h2>
              <p class="meta">{escape(article.cluster_type)}: {escape(article.cluster_key)}</p>
              <p class="meta">Source notes: <code>{article.source_count}</code></p>
              <p class="meta">Confidence: <code>{escape(article.confidence)}</code></p>
              <p class="meta">Generated with: <code>{escape(article.generated_with)}</code></p>
            </div>
            <div class="card">
              <h2>Source Notes</h2>
              <div class="list">{source_note_cards or "<div class='entry-link'>No source notes.</div>"}</div>
            </div>
            <div class="card">
              <h2>Linked Docs</h2>
              <div class="list">{render_ref_cards(linked_refs, "No linked documents yet.")}</div>
            </div>
            <div class="card">
              <h2>Backlinks</h2>
              <div class="list">{backlink_cards or "<div class='entry-link'>No backlinks.</div>"}</div>
            </div>
          </aside>
        </div>
        """
        (site_articles / f"{article.slug}.html").write_text(
            html_shell(article.title, page_body, search_path="../search-index.json")
        )

        wiki_text = yaml.safe_dump(
            {
                "title": article.title,
                "slug": article.slug,
                "kind": "article",
                "cluster_type": article.cluster_type,
                "cluster_key": article.cluster_key,
                "tags": article.tags,
                "aliases": article.aliases,
                "confidence": article.confidence,
                "source_count": article.source_count,
                "generated_with": article.generated_with,
                "topic_scopes": article_scopes.get(article.id, []),
                "linked_docs": [ref.title for ref in linked_refs],
                "source_note_titles": article.source_note_titles,
                "backlinks": [page_refs[page_id].title for page_id in backlink_ids if page_id in page_refs],
            },
            sort_keys=False,
            allow_unicode=True,
        )
        dual_body = dual_link_markdown(article.body, "articles", link_index, page_refs)
        (wiki_articles / f"{article.slug}.md").write_text(f"---\n{wiki_text}---\n\n{dual_body}\n")
        article_item = {
            "title": article.title,
            "url": f"/articles/{article.slug}.html",
            "meta": f"{article.cluster_type}: {article.cluster_key} · {article.confidence} confidence",
            "kind": "article",
            "tags": article.tags,
            "excerpt": article.summary,
            "source_name": article.generated_with,
            "source_type": "article",
            "folder": article.cluster_key,
            "date": None,
            "aliases": article.aliases,
        }
        search_items.append(article_item)
        article_item["scopes"] = article_scopes.get(article.id, [])
        for tag in article.tags:
            tag_map[tag].append(article_item)

    topic_cards = []
    for tag, items in sorted(tag_map.items()):
        cards = "".join(
            f'<a class="entry-link" href="{escape(item["url"])}"><strong>{escape(item["title"])}</strong><span class="muted">{escape(item["kind"])} · {escape(item["meta"])}</span><div>{escape(item["excerpt"])}</div></a>'
            for item in items[:30]
        )
        topic_page = f"""
        <div class="grid">
          <article class="card">
            <p class="meta">Topic</p>
            <h1>#{escape(tag)}</h1>
            <p class="muted">{len(items)} linked page(s)</p>
            <div class="list">{cards}</div>
          </article>
          <aside class="card">
            <h2>Return</h2>
            <p><a href="/index.html">Back to index</a></p>
          </aside>
        </div>
        """
        slug = slugify(tag)
        (site_topics / f"{slug}.html").write_text(
            html_shell(f"#{tag}", topic_page, search_path="../search-index.json")
        )
        topic_cards.append(
            f'<a class="chip" href="/topics/{slug}.html">#{escape(tag)} <span class="muted">&nbsp;({len(items)})</span></a>'
        )

    topic_scope_cards = []
    topic_scope_summaries: list[dict[str, Any]] = []
    for topic in topic_wikis:
        scoped_entries = [entry for entry in entries if topic.slug in entry_scopes.get(entry.id, [])]
        scoped_articles = [article for article in articles if topic.slug in article_scopes.get(article.id, [])]
        if not scoped_entries and not scoped_articles:
            continue
        summary = {
            "slug": topic.slug,
            "title": topic.title,
            "description": topic.description or f"Filtered projection for {topic.title}.",
            "entries": len(scoped_entries),
            "articles": len(scoped_articles),
        }
        topic_scope_summaries.append(summary)
        topic_scope_cards.append(
            f"""
            <a class="entry-link" href="/wikis/{topic.slug}/index.html">
              <strong>{escape(topic.title)}</strong>
              <span class="muted">{summary["entries"]} note(s) · {summary["articles"]} article(s)</span>
              <div>{escape(summary["description"])}</div>
            </a>
            """
        )

    article_cards = "".join(
        f'<a class="entry-link" href="/articles/{article.slug}.html"><strong>{escape(article.title)}</strong><span class="muted">{escape(article.cluster_type)} · {escape(article.generated_with)}</span><div>{escape(article.summary)}</div></a>'
        for article in sorted(articles, key=lambda item: item.title.lower())[:18]
    ) or "<div class='entry-link'>No absorbed articles generated yet.</div>"
    article_archive_cards = "".join(
        f'<a class="entry-link" href="/articles/{article.slug}.html"><strong>{escape(article.title)}</strong><span class="muted">{escape(article.cluster_type)} · {escape(article.generated_with)}</span><div>{escape(article.summary)}</div></a>'
        for article in sorted(articles, key=lambda item: item.title.lower())
    ) or "<div class='entry-link'>No absorbed articles generated yet.</div>"
    recent_note_cards = "".join(
        f'<a class="entry-link" href="/entries/{entry.slug}.html"><strong>{escape(entry.title)}</strong><span class="muted">{escape(entry.folder or entry.source_name)}</span><div>{escape(entry.excerpt)}</div></a>'
        for entry in sorted(entries, key=lambda item: item.date or "", reverse=True)[:18]
    )
    bookmark_entries = [entry for entry in entries if entry.source_type == "fieldtheory_jsonl"]
    bookmark_author_counts = Counter(bookmark_author_label(entry) for entry in bookmark_entries)
    bookmark_language_counts = Counter(bookmark_language(entry) for entry in bookmark_entries)
    bookmark_domain_counts = Counter(
        domain
        for entry in bookmark_entries
        for domain in bookmark_domains(entry)
    )
    bookmark_year_counts = Counter(
        (entry.date or "unknown")[:4] if entry.date else "unknown"
        for entry in bookmark_entries
    )
    bookmark_month_counts = Counter(
        (entry.date or "unknown")[:7] if entry.date and len(entry.date) >= 7 else "unknown"
        for entry in bookmark_entries
    )
    total_likes = sum(bookmark_metric(entry, "likeCount") for entry in bookmark_entries)
    total_reposts = sum(bookmark_metric(entry, "repostCount") for entry in bookmark_entries)
    total_replies = sum(bookmark_metric(entry, "replyCount") for entry in bookmark_entries)
    total_bookmark_counts = sum(bookmark_metric(entry, "bookmarkCount") for entry in bookmark_entries)
    bookmark_metric_cards = "".join(
        (
            f'<div class="metric-card"><strong>{len(bookmark_entries)}</strong><span class="muted">bookmarks indexed</span></div>'
            f'<div class="metric-card"><strong>{len(bookmark_author_counts)}</strong><span class="muted">authors captured</span></div>'
            f'<div class="metric-card"><strong>{len(bookmark_domain_counts)}</strong><span class="muted">external domains</span></div>'
            f'<div class="metric-card"><strong>{len(bookmark_language_counts)}</strong><span class="muted">languages seen</span></div>'
        )
        if bookmark_entries
        else '<div class="metric-card"><strong>0</strong><span class="muted">bookmarks indexed</span></div>'
    )
    bookmark_preview_bars = render_bar_rows(bookmark_domain_counts, limit=5)
    bookmark_author_bars = render_bar_rows(bookmark_author_counts, limit=10)
    bookmark_domain_bars = render_bar_rows(bookmark_domain_counts, limit=10)
    bookmark_language_bars = render_bar_rows(bookmark_language_counts, limit=8)
    bookmark_year_bars = render_bar_rows(bookmark_year_counts, limit=8)
    bookmark_month_timeline = "".join(
        f'<div class="timeline-item"><strong>{escape(month)}</strong><span class="muted">{count} bookmark(s)</span></div>'
        for month, count in sorted(bookmark_month_counts.items(), reverse=True)[:12]
        if month != "unknown"
    ) or "<div class='empty-state'>No dated bookmarks yet.</div>"
    top_liked_bookmarks = "".join(
        f'<a class="entry-link bookmark-highlight" href="/entries/{entry.slug}.html"><strong>{escape(entry.title)}</strong><span class="muted">{escape(bookmark_author_label(entry))}</span><div>{escape(entry.excerpt)}</div><div class="result-meta"><span class="pill">Likes {bookmark_metric(entry, "likeCount")}</span><span class="pill">Bookmarks {bookmark_metric(entry, "bookmarkCount")}</span></div></a>'
        for entry in sorted(
            bookmark_entries,
            key=lambda item: (
                bookmark_metric(item, "likeCount"),
                bookmark_metric(item, "bookmarkCount"),
                item.date or "",
            ),
            reverse=True,
        )[:12]
    ) or "<div class='entry-link'>No X bookmarks ingested yet.</div>"
    bookmark_cards = "".join(
        f'<a class="entry-link bookmark-highlight" href="/entries/{entry.slug}.html"><strong>{escape(entry.title)}</strong><span class="muted">{escape(bookmark_author_label(entry))} · {escape(entry.folder or entry.source_name)}</span><div>{escape(entry.excerpt)}</div></a>'
        for entry in sorted(bookmark_entries, key=lambda item: item.date or "", reverse=True)[:18]
    ) or "<div class='entry-link'>No X bookmarks ingested yet.</div>"
    document_entries = [entry for entry in entries if entry.source_type == "document_tree"]
    document_ext_counts = Counter(str(entry.frontmatter.get("file_extension") or "unknown") for entry in document_entries)
    recent_document_cards = "".join(
        f'<a class="entry-link" href="/entries/{entry.slug}.html"><strong>{escape(entry.title)}</strong><span class="muted">{escape(entry.relative_path)} · {escape((entry.date or "")[:19])}</span><div>{escape(entry.excerpt)}</div></a>'
        for entry in sorted(document_entries, key=lambda item: item.date or "", reverse=True)[:18]
    ) or "<div class='entry-link'>No imported documents yet.</div>"
    recent_import_cards = "".join(
        f'<div class="entry-link"><strong>{escape(str(item.get("title") or Path(str(item.get("saved_path") or "")).stem))}</strong><span class="muted">{escape(str(item.get("source_kind") or "file"))} · {escape(str(item.get("imported_at") or ""))}</span><div class="mono">{escape(str(item.get("original_source") or item.get("saved_path") or ""))}</div></div>'
        for item in add_log[:18]
    ) or "<div class='entry-link'>Nothing has been added through the document inbox yet.</div>"
    source_type_counts = Counter(entry.source_type for entry in entries)
    source_type_cards = "".join(
        f'<div class="mini-card"><strong>{escape(source_type)}</strong><span class="muted">{count} entries</span></div>'
        for source_type, count in source_type_counts.most_common(8)
    )
    graph_data = graph_payload(entries, articles, backlinks, page_refs, note_to_articles, related_pages)
    graph_hub_cards = "".join(
        f'<a class="entry-link" href="{escape(item["url"])}"><strong>{escape(item["title"])}</strong><span class="muted">{escape(item["kind"])} · degree {item["degree"]}</span></a>'
        for item in graph_data["hubs"][:16]
    ) or "<div class='entry-link'>No connected pages yet.</div>"
    graph_orphan_cards = "".join(
        f'<a class="entry-link" href="{escape(item["url"])}"><strong>{escape(item["title"])}</strong><span class="muted">{escape(item["kind"])}</span></a>'
        for item in graph_data["orphans"][:16]
    ) or "<div class='entry-link'>No orphan pages.</div>"
    folder_counts = Counter(entry.folder or entry.source_name for entry in entries)
    source_counts = Counter(entry.source_name for entry in entries)
    folder_cards = "".join(
        f'<div class="entry-link"><strong>{escape(folder)}</strong><span class="muted">{count} note(s)</span></div>'
        for folder, count in folder_counts.most_common(18)
    )
    source_cards = "".join(
        f'<div class="mini-card"><strong>{escape(source)}</strong><span class="muted">{count} entries</span></div>'
        for source, count in source_counts.most_common(6)
    )
    index_body = f"""
    <div class="wide-grid">
      <main class="list">
        <section class="card hero">
          <span class="kicker">Command Desk</span>
          <h1>Your vault is where you write. This layer is where you connect, capture, and think.</h1>
          <p class="muted">Stop treating the wiki like a static export. Use it as the command surface for your Obsidian brain: ask questions, inspect linked context, capture outside material, and turn scattered notes into durable pages.</p>
          <div class="button-row">
            <a class="button" href="/chat/index.html" style="text-decoration:none;">Ask the wiki</a>
            <a class="button secondary" href="/sources/index.html" style="text-decoration:none;">Open capture</a>
            <a class="button secondary" href="/browse/index.html" style="text-decoration:none;">Browse library</a>
          </div>
          <div class="chip-list" style="margin-top:18px;">{''.join(topic_cards[:24]) or "<span class='muted'>No tags found.</span>"}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Default Loop</div>
              <h2 style="margin:6px 0 0;">How to actually use this day to day</h2>
            </div>
          </div>
          <div class="step-grid">
            <div class="step-card">
              <strong>1. Write in Obsidian</strong>
              <div>Your vault stays canonical. Meeting notes, journals, half-baked ideas, and linked notes all begin there.</div>
            </div>
            <div class="step-card">
              <strong>2. Open the companion app</strong>
              <div>Refresh the compiled layer when you want synthesis, search, and a calmer reading surface.</div>
              <div class="command-block">cd personal-wiki\npython3 -m personal_wiki.cli open --config personal_wiki/config.local.json</div>
            </div>
            <div class="step-card">
              <strong>3. Capture from here</strong>
              <div>Use the local UI for quick notes, pasted excerpts, PDFs, and URLs. Everything lands back in the same Obsidian-backed inbox.</div>
              <div class="command-block">Open Capture → paste a URL, upload a file, or write a quick note</div>
            </div>
          </div>
        </section>
        <section class="card">
          <div class="step-grid">
            <div class="step-card">
              <strong>Local app</strong>
              <div>This is the editable mode. Capture, upload, paste, and rebuild happen here against the local vault.</div>
            </div>
            <div class="step-card">
              <strong>Hosted site</strong>
              <div>The Vercel URL is the remote reading surface. Good for browse and ask, but it cannot write into your laptop vault.</div>
            </div>
            <div class="step-card">
              <strong>Best mental model</strong>
              <div>Obsidian is the notebook. This app is the reading room, capture inbox, and synthesis layer wrapped around it.</div>
            </div>
          </div>
        </section>
        <section class="card">
          <div class="stat-grid">
            <div class="stat"><strong>{len(entries)}</strong><span class="muted">notes indexed</span></div>
            <div class="stat"><strong>{len(articles)}</strong><span class="muted">absorbed articles</span></div>
            <div class="stat"><strong>{len(document_entries)}</strong><span class="muted">imported documents</span></div>
            <div class="stat"><strong>{len(tag_map)}</strong><span class="muted">tag topics</span></div>
            <div class="stat"><strong>{sum(len(items) for items in backlinks.values())}</strong><span class="muted">backlinks</span></div>
            <div class="stat"><strong>{len(graph_data["edges"])}</strong><span class="muted">graph edges</span></div>
          </div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Sources</div>
              <h2 style="margin:6px 0 0;">What is feeding the wiki</h2>
            </div>
          </div>
          <div class="content-grid">{source_cards}</div>
          <div class="content-grid" style="margin-top:12px;">{source_type_cards}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Capture Queue</div>
              <h2 style="margin:6px 0 0;">Recent outside material and quick captures</h2>
            </div>
            <a href="/sources/index.html">Open capture</a>
          </div>
          <div class="list">{recent_document_cards}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Connection Graph</div>
              <h2 style="margin:6px 0 0;">Most connected pages</h2>
            </div>
            <a href="/graph/index.html">Open graph</a>
          </div>
          <div class="list">{graph_hub_cards}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Topic Wikis</div>
              <h2 style="margin:6px 0 0;">Focused slices of the main corpus</h2>
            </div>
          </div>
          <div class="list">{''.join(topic_scope_cards) or "<div class='entry-link'>No topic-scoped sub-wikis configured yet.</div>"}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Bookmark Pulse</div>
              <h2 style="margin:6px 0 0;">What the imported feed looks like</h2>
            </div>
            <a href="/bookmarks/insights/index.html">Open analytics</a>
          </div>
          <div class="data-grid">{bookmark_metric_cards}</div>
          <div class="bar-list" style="margin-top:16px;">{bookmark_preview_bars}</div>
        </section>
        <section class="card">
          <h2>Absorbed Articles</h2>
          <div class="list">{article_cards}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Bookmarks</div>
              <h2 style="margin:6px 0 0;">Recent X bookmarks</h2>
            </div>
            <a href="/bookmarks/index.html">View all</a>
          </div>
          <div class="list">{bookmark_cards}</div>
        </section>
        <section class="card">
          <h2>Recent Notes</h2>
          <div class="list">{recent_note_cards}</div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <p class="meta">Default Flow</p>
          <h2>Write there. Review here. Capture from both.</h2>
          <p class="muted">The vault remains primary, but the local UI should be just as valid for outside documents and fast note capture when you are already in browser mode.</p>
        </section>
        <section class="card">
          <h2>Three places to start</h2>
          <div class="list">
            <a class="entry-link" href="/chat/index.html"><strong>Ask</strong><span class="muted">Get a synthesis first</span></a>
            <a class="entry-link" href="/browse/index.html"><strong>Browse</strong><span class="muted">Scan the whole library</span></a>
            <a class="entry-link" href="/sources/index.html"><strong>Capture</strong><span class="muted">Add notes, files, or URLs</span></a>
          </div>
        </section>
        <section class="card">
          <h2>Top Folders</h2>
          <div class="list">{folder_cards}</div>
        </section>
      </aside>
    </div>
    """
    articles_index_body = f"""
    <div class="grid">
      <main class="list">
        <section class="card hero">
          <p class="meta">Absorbed Archive</p>
          <h1>Concept pages synthesized from repeated notes</h1>
          <p class="muted">These are the durable pages generated from recurring folders and tags. They should be the fastest way to recall what you already know.</p>
        </section>
        <section class="card">
          <div class="chip-list">{''.join(topic_cards[:24]) or "<span class='muted'>No tags found.</span>"}</div>
        </section>
        <section class="card">
          <h2>All Articles</h2>
          <div class="list">{article_archive_cards}</div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <h2>Coverage</h2>
          <p class="meta">{len(articles)} article pages across folders and tags.</p>
        </section>
        <section class="card">
          <h2>Top Folders</h2>
          <div class="list">{folder_cards}</div>
        </section>
      </aside>
    </div>
    """
    browse_body = """
    <div class="split-panels">
      <main class="list">
        <section class="card hero">
          <span class="kicker">Browse Everything</span>
          <h1>Explore notes, articles, and imported bookmarks in one place.</h1>
          <p class="muted">Filter by source, type, and timeframe without leaving the local wiki.</p>
        </section>
        <section class="card">
          <div class="filter-bar">
            <input class="filter-input" data-browse-query placeholder="Search the library..." />
            <select class="filter-select" data-browse-kind>
              <option value="">All types</option>
              <option value="note">Notes</option>
              <option value="article">Articles</option>
            </select>
            <select class="filter-select" data-browse-source>
              <option value="">All sources</option>
            </select>
            <select class="filter-select" data-browse-sort>
              <option value="recent">Newest first</option>
              <option value="relevance">Best textual match</option>
              <option value="title">Title A-Z</option>
            </select>
          </div>
          <div class="results-grid" data-browse-results></div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <h2>Views</h2>
          <p class="muted">Use Browse for the whole library, Bookmarks for the X/Twitter import, and Articles for the absorbed concept layer.</p>
        </section>
        <section class="card">
          <h2>Tips</h2>
          <p class="muted">Filter by `x-bookmarks` to narrow on imported bookmarks or by `article` to read the synthesized layer only.</p>
        </section>
      </aside>
    </div>
    <script>
    const queryInput = document.querySelector('[data-browse-query]');
    const kindSelect = document.querySelector('[data-browse-kind]');
    const sourceSelect = document.querySelector('[data-browse-source]');
    const sortSelect = document.querySelector('[data-browse-sort]');
    const resultsBox = document.querySelector('[data-browse-results]');
    let browseItems = [];

    function tokenize(text) {
      return (text.toLowerCase().match(/[a-z0-9]+/g) || []);
    }

    function scoreItem(item, query) {
      const terms = tokenize(query);
      if (!terms.length) return 0;
      let score = 0;
      const hay = `${item.title} ${item.excerpt || ''} ${(item.tags || []).join(' ')} ${item.meta || ''}`.toLowerCase();
      for (const term of terms) {
        if (item.title.toLowerCase().includes(term)) score += 8;
        if ((item.source_name || '').toLowerCase().includes(term)) score += 4;
        if (((item.tags || []).join(' ')).toLowerCase().includes(term)) score += 3;
        if (hay.includes(term)) score += 1;
      }
      return score;
    }

    function render(items) {
      if (!items.length) {
        resultsBox.innerHTML = '<div class="empty-state">No results match the current filters.</div>';
        return;
      }
      resultsBox.innerHTML = items.map((item) => `
        <a class="entry-link ${item.source_type === 'fieldtheory_jsonl' ? 'bookmark-highlight' : ''}" href="${item.url}">
          <strong>${item.title}</strong>
          <span class="muted">${item.kind} · ${item.meta || ''}</span>
          <div>${item.excerpt || ''}</div>
          <div class="result-meta">
            <span class="pill">${item.source_name || item.source_type || 'unknown'}</span>
            ${(item.date ? `<span class="pill">${item.date.slice(0, 10)}</span>` : '')}
          </div>
        </a>
      `).join('');
    }

    function applyFilters() {
      const query = queryInput.value.trim();
      const kind = kindSelect.value;
      const source = sourceSelect.value;
      const sort = sortSelect.value;

      let rows = browseItems.filter((item) => {
        if (kind && item.kind !== kind) return false;
        if (source && item.source_name !== source) return false;
        if (query && scoreItem(item, query) === 0) return false;
        return true;
      });

      if (sort === 'title') {
        rows.sort((a, b) => a.title.localeCompare(b.title));
      } else if (sort === 'relevance' && query) {
        rows.sort((a, b) => scoreItem(b, query) - scoreItem(a, query));
      } else {
        rows.sort((a, b) => (b.date || '').localeCompare(a.date || ''));
      }

      render(rows.slice(0, 250));
    }

    async function initBrowse() {
      const response = await fetch('/search-index.json');
      browseItems = await response.json();
      const sources = [...new Set(browseItems.map((item) => item.source_name).filter(Boolean))].sort();
      for (const source of sources) {
        const option = document.createElement('option');
        option.value = source;
        option.textContent = source;
        sourceSelect.appendChild(option);
      }
      [queryInput, kindSelect, sourceSelect, sortSelect].forEach((node) => node.addEventListener('input', applyFilters));
      [kindSelect, sourceSelect, sortSelect].forEach((node) => node.addEventListener('change', applyFilters));
      applyFilters();
    }

    initBrowse();
    </script>
    """
    bookmarks_body = """
    <div class="split-panels">
      <main class="list">
        <section class="card hero">
          <span class="kicker">X Bookmarks</span>
          <h1>Your Field Theory bookmark archive, inside the wiki.</h1>
          <p class="muted">This view is specialized for the imported X/Twitter bookmark stream synced into <code>~/.ft-bookmarks/bookmarks.jsonl</code>.</p>
          <div class="hero-actions">
            <a class="button secondary" href="/bookmarks/insights/index.html" style="text-decoration:none;">Open bookmark analytics</a>
            <a class="button secondary" href="/browse/index.html" style="text-decoration:none;">Back to full library</a>
          </div>
        </section>
        <section class="card">
          <div class="data-grid">
            __BOOKMARK_METRIC_CARDS__
          </div>
        </section>
        <section class="card">
          <div class="filter-bar" style="grid-template-columns:minmax(0, 2fr) repeat(2, minmax(0, 1fr));">
            <input class="filter-input" data-bookmark-query placeholder="Search bookmarks by text, author, or topic..." />
            <select class="filter-select" data-bookmark-language>
              <option value="">All languages</option>
            </select>
            <select class="filter-select" data-bookmark-sort>
              <option value="recent">Newest first</option>
              <option value="likes">Most liked</option>
              <option value="saved">Most bookmarked</option>
              <option value="title">Title A-Z</option>
            </select>
          </div>
          <div class="results-grid" data-bookmark-results></div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <h2>Workflow</h2>
          <p class="muted">Run <code>ft sync</code>, then rebuild the wiki. New bookmarks will appear here automatically.</p>
        </section>
        <section class="card">
          <h2>Snapshot</h2>
          <div class="bar-list">__BOOKMARK_AUTHOR_BARS__</div>
        </section>
        <section class="card">
          <h2>Scope</h2>
          <p class="muted">These imports stay at the note layer only. They are excluded from absorb so your concept articles stay focused on your own durable notes.</p>
        </section>
      </aside>
    </div>
    <script>
    const bookmarkQuery = document.querySelector('[data-bookmark-query]');
    const bookmarkLanguage = document.querySelector('[data-bookmark-language]');
    const bookmarkSort = document.querySelector('[data-bookmark-sort]');
    const bookmarkResults = document.querySelector('[data-bookmark-results]');
    let bookmarkItems = [];

    function bookmarkScore(item, query) {
      const terms = (query.toLowerCase().match(/[a-z0-9]+/g) || []);
      if (!terms.length) return 1;
      let score = 0;
      const hay = `${item.title} ${item.excerpt || ''} ${(item.tags || []).join(' ')}`.toLowerCase();
      for (const term of terms) {
        if (hay.includes(term)) score += 1;
      }
      return score;
    }

    function renderBookmarkRows(items) {
      if (!items.length) {
        bookmarkResults.innerHTML = '<div class="empty-state">No bookmark matches the current filters.</div>';
        return;
      }
      bookmarkResults.innerHTML = items.map((item) => `
        <a class="entry-link bookmark-highlight" href="${item.url}">
          <strong>${item.title}</strong>
          <span class="muted">${item.meta || ''}</span>
          <div>${item.excerpt || ''}</div>
          <div class="result-meta">
            ${(item.date ? `<span class="pill">${item.date.slice(0, 10)}</span>` : '')}
            ${((item.tags || []).filter((tag) => tag.startsWith('lang-')).map((tag) => `<span class="pill">${tag.replace('lang-', '')}</span>`).join(''))}
            ${typeof item.likes === 'number' ? `<span class="pill">Likes ${item.likes}</span>` : ''}
            ${typeof item.bookmark_count === 'number' ? `<span class="pill">Saved ${item.bookmark_count}</span>` : ''}
          </div>
        </a>
      `).join('');
    }

    function applyBookmarkFilters() {
      const query = bookmarkQuery.value.trim();
      const language = bookmarkLanguage.value;
      const sort = bookmarkSort.value;
      let rows = bookmarkItems.filter((item) => {
        if (language && !(item.tags || []).includes(`lang-${language}`)) return false;
        if (query && bookmarkScore(item, query) === 0) return false;
        return true;
      });
      if (sort === 'title') {
        rows.sort((a, b) => a.title.localeCompare(b.title));
      } else if (sort === 'likes') {
        rows.sort((a, b) => (b.likes || 0) - (a.likes || 0) || (b.bookmark_count || 0) - (a.bookmark_count || 0));
      } else if (sort === 'saved') {
        rows.sort((a, b) => (b.bookmark_count || 0) - (a.bookmark_count || 0) || (b.likes || 0) - (a.likes || 0));
      } else {
        rows.sort((a, b) => (b.date || '').localeCompare(a.date || ''));
      }
      renderBookmarkRows(rows.slice(0, 250));
    }

    async function initBookmarks() {
      const response = await fetch('/search-index.json');
      const items = await response.json();
      bookmarkItems = items.filter((item) => item.source_type === 'fieldtheory_jsonl');
      const languages = [...new Set(bookmarkItems.flatMap((item) => (item.tags || []).filter((tag) => tag.startsWith('lang-')).map((tag) => tag.replace('lang-', ''))))].sort();
      for (const language of languages) {
        const option = document.createElement('option');
        option.value = language;
        option.textContent = language;
        bookmarkLanguage.appendChild(option);
      }
      [bookmarkQuery, bookmarkLanguage, bookmarkSort].forEach((node) => node.addEventListener('input', applyBookmarkFilters));
      [bookmarkLanguage, bookmarkSort].forEach((node) => node.addEventListener('change', applyBookmarkFilters));
      applyBookmarkFilters();
    }

    initBookmarks();
    </script>
    """
    bookmarks_body = (
        bookmarks_body.replace("__BOOKMARK_METRIC_CARDS__", bookmark_metric_cards)
        .replace("__BOOKMARK_AUTHOR_BARS__", bookmark_author_bars)
    )
    bookmark_insights_body = f"""
    <div class="wide-grid">
      <main class="list">
        <section class="card hero">
          <span class="kicker">Bookmark Analytics</span>
          <h1>How your X bookmark stream is shaping up.</h1>
          <p class="muted">This page is generated from the same local Field Theory import, but summarized so you can see who you save most often, which domains recur, and where the feed clusters over time.</p>
          <div class="hero-actions">
            <a class="button secondary" href="/bookmarks/index.html" style="text-decoration:none;">Back to bookmark browser</a>
            <a class="button secondary" href="/browse/index.html" style="text-decoration:none;">Open full library</a>
          </div>
        </section>
        <section class="card">
          <div class="data-grid">
            {bookmark_metric_cards}
            <div class="metric-card"><strong>{total_likes}</strong><span class="muted">total likes across saved posts</span></div>
            <div class="metric-card"><strong>{total_reposts}</strong><span class="muted">total reposts across saved posts</span></div>
            <div class="metric-card"><strong>{total_replies}</strong><span class="muted">total replies across saved posts</span></div>
            <div class="metric-card"><strong>{total_bookmark_counts}</strong><span class="muted">combined bookmark counts on saved posts</span></div>
          </div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">People</div>
              <h2 style="margin:6px 0 0;">Top authors</h2>
            </div>
          </div>
          <div class="bar-list">{bookmark_author_bars}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Links</div>
              <h2 style="margin:6px 0 0;">Most-linked domains</h2>
            </div>
          </div>
          <div class="bar-list">{bookmark_domain_bars}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Top posts</div>
              <h2 style="margin:6px 0 0;">Most-liked saved bookmarks</h2>
            </div>
          </div>
          <div class="list">{top_liked_bookmarks}</div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <h2>Languages</h2>
          <div class="bar-list">{bookmark_language_bars}</div>
        </section>
        <section class="card">
          <h2>By year</h2>
          <div class="bar-list">{bookmark_year_bars}</div>
        </section>
        <section class="card">
          <h2>Recent cadence</h2>
          <div class="timeline-list">{bookmark_month_timeline}</div>
        </section>
        <section class="card">
          <div class="callout">
            <strong>Why this exists</strong>
            <p class="muted" style="margin:8px 0 0;">The bookmarks stay out of absorb on purpose. They are useful as a discovery layer and a signal stream, but they should not drown your own durable notes and concept pages.</p>
          </div>
        </section>
      </aside>
    </div>
    """
    chat_body = """
    <div class="wide-grid">
      <main class="chat-shell">
        <section class="card hero">
          <span class="kicker">Ask The Wiki</span>
          <h1>Ask a question in plain language.</h1>
          <p class="muted">The answer comes from the compiled wiki only: absorbed articles first, then supporting notes underneath.</p>
        </section>
        <section class="card">
          <form class="chat-form" data-chat-form>
            <textarea class="chat-input" name="query" placeholder="What are my recurring ideas around co-lending, middleware, and platform strategy?"></textarea>
            <div class="button-row">
              <button class="button" type="submit">Ask</button>
              <button class="button secondary" type="button" data-clear-chat>Clear</button>
            </div>
          </form>
        </section>
        <section class="card">
          <p class="meta">Answer</p>
          <div class="answer-panel" data-chat-answer>Ask a question to get a synthesis grounded in your wiki corpus.</div>
        </section>
        <section class="card">
          <p class="meta">Sources</p>
          <div class="source-grid" data-chat-sources></div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <h2>Starter questions</h2>
          <div class="starter-list">
            <button class="starter" type="button" data-starter-question="What are the strongest recurring ideas in my co-lending notes?">What are the strongest recurring ideas in my co-lending notes?</button>
            <button class="starter" type="button" data-starter-question="What themes keep showing up in my AI agents notes?">What themes keep showing up in my AI agents notes?</button>
            <button class="starter" type="button" data-starter-question="What side-project patterns appear across my notes?">What side-project patterns appear across my notes?</button>
          </div>
        </section>
        <section class="card">
          <h2>How it works</h2>
          <p class="muted">This route calls the wiki API, ranks relevant notes and absorbed articles, and answers only from that retrieved context.</p>
        </section>
      </aside>
    </div>
    <script>
    const chatForm = document.querySelector('[data-chat-form]');
    const answerBox = document.querySelector('[data-chat-answer]');
    const sourceBox = document.querySelector('[data-chat-sources]');
    const clearButton = document.querySelector('[data-clear-chat]');
    const starterButtons = document.querySelectorAll('[data-starter-question]');

    function renderSources(items) {
      if (!items.length) {
        sourceBox.innerHTML = '<div class="entry-link">No supporting pages found.</div>';
        return;
      }
      sourceBox.innerHTML = items.map((item) => `
        <a class="entry-link" href="${item.url}">
          <strong>${item.title}</strong>
          <span class="muted">${item.kind} · ${item.folder || item.source_name || ''}</span>
          <div>${item.excerpt || ''}</div>
        </a>
      `).join('');
    }

    async function askWiki(query) {
      answerBox.textContent = 'Thinking through the wiki...';
      sourceBox.innerHTML = '';
      const response = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query }),
      });
      const payload = await response.json();
      answerBox.textContent = payload.answer || 'No answer returned.';
      renderSources(payload.sources || []);
    }

    if (chatForm) {
      chatForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        const query = new FormData(chatForm).get('query').toString().trim();
        if (!query) return;
        await askWiki(query);
      });
    }

    if (clearButton) {
      clearButton.addEventListener('click', () => {
        const textarea = chatForm.querySelector('textarea[name="query"]');
        textarea.value = '';
        answerBox.textContent = 'Ask a question to get a synthesis grounded in your wiki corpus.';
        sourceBox.innerHTML = '';
      });
    }

    for (const button of starterButtons) {
      button.addEventListener('click', async () => {
        const query = button.getAttribute('data-starter-question');
        const textarea = chatForm.querySelector('textarea[name="query"]');
        textarea.value = query;
        await askWiki(query);
      });
    }
    </script>
    """
    document_ext_bars = render_bar_rows(document_ext_counts, limit=8)
    sources_body = f"""
    <div class="wide-grid">
      <main class="list">
        <section class="card hero">
          <span class="kicker">Capture</span>
          <h1>Capture from the UI without breaking the Obsidian-first model.</h1>
          <p class="muted">This page writes back into the same vault-backed inbox. Use it for quick notes, pasted excerpts, PDFs, exports, and URLs you want indexed beside your notes.</p>
        </section>
        <section class="card">
          <div class="mode-banner" data-runtime-mode>
            Checking whether this is the local editable app or the hosted read-only site...
          </div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Capture Into Vault</div>
              <h2 style="margin:6px 0 0;">Quick note, URL, or file</h2>
            </div>
          </div>
          <form class="chat-form" data-add-form>
            <textarea class="chat-input" name="content" placeholder="Write a quick note, paste a markdown excerpt, or leave this blank if you are ingesting a file or URL."></textarea>
            <input class="filter-input" type="url" name="url" placeholder="Paste a URL to ingest, or leave blank if uploading a file" />
            <input class="filter-input" type="file" name="file" />
            <input class="filter-input" type="text" name="title" placeholder="Optional title override" />
            <input class="filter-input" type="text" name="tags" placeholder="Tags, comma separated" />
            <input class="filter-input" type="text" name="aliases" placeholder="Aliases, comma separated" />
            <label class="meta" style="display:flex;align-items:center;gap:10px;">
              <input type="checkbox" name="with_absorb" />
              Rerun absorb too
            </label>
            <div class="button-row">
              <button class="button" type="submit">Capture into wiki</button>
            </div>
          </form>
          <div class="callout" data-add-status style="margin-top:16px;">Use any one of the three inputs: quick note, URL, or file. The local app will write into the vault inbox and rebuild the wiki.</div>
        </section>
        <section class="card">
          <div class="data-grid">
            <div class="metric-card"><strong>{len(document_entries)}</strong><span class="muted">document inbox entries</span></div>
            <div class="metric-card"><strong>{len(add_log)}</strong><span class="muted">add operations logged</span></div>
            <div class="metric-card"><strong>{len(source_counts)}</strong><span class="muted">source names</span></div>
            <div class="metric-card"><strong>{len(source_type_counts)}</strong><span class="muted">source types</span></div>
            <div class="metric-card"><strong>{len(semantic_index.get("items", []))}</strong><span class="muted">semantic vectors cached</span></div>
          </div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Recent Captures</div>
              <h2 style="margin:6px 0 0;">Inbox activity</h2>
            </div>
          </div>
          <div class="list">{recent_import_cards}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Recent Docs</div>
              <h2 style="margin:6px 0 0;">Latest imported documents</h2>
            </div>
          </div>
          <div class="list">{recent_document_cards}</div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <h2>By source type</h2>
          <div class="content-grid">{source_type_cards or "<div class='empty-state'>No source types yet.</div>"}</div>
        </section>
        <section class="card">
          <h2>Document file types</h2>
          <div class="bar-list">{document_ext_bars}</div>
        </section>
        <section class="card">
          <div class="callout">
            <strong>What belongs here</strong>
            <p class="muted" style="margin:8px 0 0;">Use this page when you are already in the companion app and want to capture quickly without tabbing back into Obsidian. The output still lands in the same vault-backed inbox.</p>
          </div>
        </section>
      </aside>
    </div>
    <script>
    const addForm = document.querySelector('[data-add-form]');
    const addStatus = document.querySelector('[data-add-status]');
    const runtimeMode = document.querySelector('[data-runtime-mode]');
    const isLocalRuntime = ['127.0.0.1', 'localhost'].includes(window.location.hostname);
    if (runtimeMode) {{
      if (isLocalRuntime) {{
        runtimeMode.innerHTML = '<strong>Local editable mode</strong><div class="muted" style="margin-top:8px;">Quick notes, uploads, pasted excerpts, and URL ingest work here. Everything writes back into the Obsidian-backed inbox.</div><div class="command-block">python3 -m personal_wiki.cli open --config personal_wiki/config.local.json</div>';
      }} else {{
        runtimeMode.innerHTML = '<strong>Hosted read-only mode</strong><div class="muted" style="margin-top:8px;">This hosted site is for reading, browsing, and asking questions. To capture new notes or documents, open the local app on your laptop and use this same page there.</div><div class="command-block">cd personal-wiki\\npython3 -m personal_wiki.cli open --config personal_wiki/config.local.json</div>';
        if (addForm) addForm.style.display = 'none';
        if (addStatus) addStatus.textContent = 'This hosted site is read-only. Open the local app to capture notes or documents into your vault.';
      }}
    }}
    if (addForm && addStatus) {{
      addForm.addEventListener('submit', async (event) => {{
        event.preventDefault();
        const formData = new FormData(addForm);
        const content = (formData.get('content') || '').toString().trim();
        const hasUrl = (formData.get('url') || '').toString().trim();
        const fileValue = formData.get('file');
        const hasFile = fileValue && typeof fileValue === 'object' && fileValue.size > 0;
        if (!content && !hasUrl && !hasFile) {{
          addStatus.textContent = 'Write a note, choose a file, or paste a URL first.';
          return;
        }}
        addStatus.textContent = 'Capturing into the vault and rebuilding the wiki...';
        try {{
          const response = await fetch('/api/add', {{
            method: 'POST',
            body: formData,
          }});
          const payload = await response.json();
          if (!response.ok) {{
            throw new Error(payload.error || 'Add failed');
          }}
          const savedPath = payload.added && payload.added.saved_path ? payload.added.saved_path : 'saved';
          addStatus.innerHTML = `Captured <code>${{savedPath}}</code>. Rebuilt ${{payload.built && payload.built.entries ? payload.built.entries : ''}} entries. Refreshing this page...`;
          setTimeout(() => window.location.reload(), 1200);
        }} catch (error) {{
          addStatus.textContent = error instanceof Error ? error.message : String(error);
        }}
      }});
    }}
    </script>
    """
    graph_body = f"""
    <div class="wide-grid">
      <main class="list">
        <section class="card hero">
          <span class="kicker">Graph</span>
          <h1>How pages connect across the wiki.</h1>
          <p class="muted">Edges come from explicit wiki links, absorbed note-to-article connections, and lightweight related-page inference from shared tags and terms.</p>
        </section>
        <section class="card">
          <div class="data-grid">
            <div class="metric-card"><strong>{len(graph_data["nodes"])}</strong><span class="muted">nodes</span></div>
            <div class="metric-card"><strong>{len(graph_data["edges"])}</strong><span class="muted">edges</span></div>
            <div class="metric-card"><strong>{len(graph_data["hubs"])}</strong><span class="muted">top hubs tracked</span></div>
            <div class="metric-card"><strong>{len(graph_data["orphans"])}</strong><span class="muted">orphan candidates</span></div>
            <div class="metric-card"><strong>{len(semantic_index.get("items", []))}</strong><span class="muted">semantic pages indexed</span></div>
          </div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Hubs</div>
              <h2 style="margin:6px 0 0;">Most connected pages</h2>
            </div>
          </div>
          <div class="list">{graph_hub_cards}</div>
        </section>
        <section class="card">
          <div class="section-heading">
            <div>
              <div class="eyebrow">Explorer</div>
              <h2 style="margin:6px 0 0;">Inspect one node and its neighbors</h2>
            </div>
          </div>
          <div class="filter-bar" style="grid-template-columns:minmax(0,2fr) auto;">
            <input class="filter-input" data-graph-query placeholder="Search a page title..." />
            <button class="button secondary" type="button" data-graph-reset>Reset</button>
          </div>
          <div class="results-grid" data-graph-results></div>
          <div class="card" style="margin-top:16px; padding:18px;">
            <p class="meta">Selected node</p>
            <div data-graph-node class="empty-state">Pick a page to inspect its direct neighborhood.</div>
          </div>
        </section>
      </main>
      <aside class="list">
        <section class="card">
          <h2>Orphans</h2>
          <div class="list">{graph_orphan_cards}</div>
        </section>
      </aside>
    </div>
    <script>
    const graphQuery = document.querySelector('[data-graph-query]');
    const graphResults = document.querySelector('[data-graph-results]');
    const graphNode = document.querySelector('[data-graph-node]');
    const graphReset = document.querySelector('[data-graph-reset]');
    let graphPayloadData = null;

    function graphNeighbors(nodeId) {{
      const edges = graphPayloadData.edges.filter((edge) => edge.source === nodeId || edge.target === nodeId);
      const neighborIds = new Set();
      for (const edge of edges) {{
        neighborIds.add(edge.source === nodeId ? edge.target : edge.source);
      }}
      return graphPayloadData.nodes.filter((node) => neighborIds.has(node.id));
    }}

    function renderGraphNode(node) {{
      if (!node) {{
        graphNode.innerHTML = '<div class="empty-state">Pick a page to inspect its direct neighborhood.</div>';
        return;
      }}
      const neighbors = graphNeighbors(node.id);
      graphNode.innerHTML = `
        <div class="key-value-list">
          <div class="key-value"><strong>Title</strong><span>${{node.title}}</span></div>
          <div class="key-value"><strong>Kind</strong><span>${{node.kind}}</span></div>
          <div class="key-value"><strong>Degree</strong><span>${{node.degree}}</span></div>
        </div>
        <div class="list" style="margin-top:14px;">
          ${{neighbors.length ? neighbors.slice(0, 12).map((item) => `
            <a class="entry-link" href="${{item.url}}">
              <strong>${{item.title}}</strong>
              <span class="muted">${{item.kind}} · degree ${{item.degree}}</span>
            </a>
          `).join('') : '<div class="entry-link">No neighboring pages.</div>'}}
        </div>
      `;
    }}

    function renderGraphResults(items) {{
      graphResults.innerHTML = items.length ? items.map((item) => `
        <button class="starter" type="button" data-graph-id="${{item.id}}">
          <strong>${{item.title}}</strong><br />
          <span class="muted">${{item.kind}} · degree ${{item.degree}}</span>
        </button>
      `).join('') : '<div class="empty-state">No graph nodes match that query.</div>';
      for (const button of graphResults.querySelectorAll('[data-graph-id]')) {{
        button.addEventListener('click', () => {{
          const node = graphPayloadData.nodes.find((item) => item.id === button.getAttribute('data-graph-id'));
          renderGraphNode(node);
        }});
      }}
    }}

    async function initGraph() {{
      const response = await fetch('/graph.json');
      graphPayloadData = await response.json();
      const base = graphPayloadData.nodes.slice().sort((a, b) => b.degree - a.degree || a.title.localeCompare(b.title));
      function applyGraphQuery() {{
        const query = (graphQuery.value || '').trim().toLowerCase();
        const items = !query ? base.slice(0, 30) : base.filter((item) => item.title.toLowerCase().includes(query)).slice(0, 30);
        renderGraphResults(items);
      }}
      graphQuery.addEventListener('input', applyGraphQuery);
      graphReset.addEventListener('click', () => {{
        graphQuery.value = '';
        renderGraphNode(null);
        applyGraphQuery();
      }});
      applyGraphQuery();
    }}

    initGraph();
    </script>
    """
    (site_dir / "index.html").write_text(html_shell("Personal Wiki", index_body))
    (site_browse / "index.html").write_text(
        html_shell("Browse Library", browse_body, search_path="../search-index.json")
    )
    (site_bookmarks / "index.html").write_text(
        html_shell("X Bookmarks", bookmarks_body, search_path="../search-index.json")
    )
    (site_bookmark_insights / "index.html").write_text(
        html_shell("Bookmark Analytics", bookmark_insights_body, search_path="../../search-index.json")
    )
    (site_sources / "index.html").write_text(
        html_shell("Sources", sources_body, search_path="../search-index.json")
    )
    (site_graph / "index.html").write_text(
        html_shell("Graph", graph_body, search_path="../search-index.json")
    )
    (site_articles / "index.html").write_text(
        html_shell("Absorbed Articles", articles_index_body, search_path="../search-index.json")
    )
    (site_chat / "index.html").write_text(
        html_shell("Ask the Wiki", chat_body, search_path="../search-index.json")
    )
    (site_dir / "search-index.json").write_text(json.dumps(search_items, indent=2), encoding="utf-8")
    (site_dir / "graph.json").write_text(json.dumps(graph_data, indent=2, ensure_ascii=False), encoding="utf-8")
    (wiki_dir / "_backlinks.json").write_text(
        json.dumps(
            {
                page_refs[key].title: [page_refs[source_id].title for source_id in sorted(set(value)) if source_id in page_refs]
                for key, value in backlinks.items()
                if key in page_refs
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (wiki_dir / "_articles.json").write_text(
        json.dumps([article.to_frontmatter() for article in articles], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (wiki_dir / "_graph.json").write_text(json.dumps(graph_data, indent=2, ensure_ascii=False), encoding="utf-8")
    (wiki_entries / "_index.md").write_text(
        "# Entries Index\n\n"
        + "\n".join(
            f"- [{entry.title}](./{entry.slug}.md) [{entry.source_name}]"
            for entry in sorted(entries, key=lambda item: item.title.lower())
        )
        + "\n",
        encoding="utf-8",
    )
    (wiki_articles / "_index.md").write_text(
        "# Articles Index\n\n"
        + "\n".join(
            f"- [{article.title}](./{article.slug}.md) [{article.cluster_type}, {article.confidence}]"
            for article in sorted(articles, key=lambda item: item.title.lower())
        )
        + "\n",
        encoding="utf-8",
    )
    (wiki_sources / "_index.md").write_text(
        "# Sources Index\n\n## Source Names\n"
        + "\n".join(
            f"- {source}: {count} entries"
            for source, count in source_counts.most_common()
        )
        + "\n\n## Source Types\n"
        + "\n".join(
            f"- {source_type}: {count} entries"
            for source_type, count in source_type_counts.most_common()
        )
        + "\n\n## Recent Imports\n"
        + (
            "\n".join(
                f"- {item.get('imported_at', '')}: {item.get('title') or Path(str(item.get('saved_path') or '')).stem} [{item.get('source_kind', 'file')}]"
                for item in add_log[:40]
            )
            or "- None."
        )
        + "\n",
        encoding="utf-8",
    )
    (wiki_dir / "_log.md").write_text(
        "# Add Log\n\n"
        + (
            "\n".join(
                f"- {item.get('imported_at', '')}: {item.get('title') or Path(str(item.get('saved_path') or '')).stem} from {item.get('original_source') or item.get('saved_path')}"
                for item in add_log[:80]
            )
            or "- No document inbox activity yet."
        )
        + "\n",
        encoding="utf-8",
    )
    (wiki_dir / "_index.md").write_text(
        "# Personal Wiki Index\n\n## System Files\n"
        + "- [Sources](./sources/_index.md)\n"
        + "- [Add Log](./_log.md)\n"
        + "- [Graph](./_graph.json)\n\n## Topic Wikis\n"
        + (
            "\n".join(
                f"- [{summary['title']}](./wikis/{summary['slug']}/_index.md) [{summary['entries']} notes, {summary['articles']} articles]"
                for summary in topic_scope_summaries
            )
            or "- None configured."
        )
        + "\n\n## Articles\n"
        + "\n".join(
            f"- [{article.title}](/articles/{article.slug}.html) [{article.cluster_type}]"
            for article in sorted(articles, key=lambda item: item.title.lower())
        )
        + "\n\n## Notes\n"
        + "\n".join(
            f"- [{entry.title}](/entries/{entry.slug}.html) [{entry.source_name}]"
            for entry in sorted(entries, key=lambda item: item.title.lower())
        )
        + "\n",
        encoding="utf-8",
    )

    for topic in topic_wikis:
        scoped_entries = [entry for entry in entries if topic.slug in entry_scopes.get(entry.id, [])]
        scoped_articles = [article for article in articles if topic.slug in article_scopes.get(article.id, [])]
        if not scoped_entries and not scoped_articles:
            continue
        site_topic_root = site_wikis / topic.slug
        site_topic_browse = site_topic_root / "browse"
        site_topic_articles = site_topic_root / "articles"
        site_topic_chat = site_topic_root / "chat"
        wiki_topic_root = wiki_wikis / topic.slug
        for directory in (site_topic_root, site_topic_browse, site_topic_articles, site_topic_chat, wiki_topic_root):
            directory.mkdir(parents=True, exist_ok=True)

        scoped_items = [item for item in search_items if topic.slug in item.get("scopes", [])]
        article_cards_scope = "".join(
            f'<a class="entry-link" href="/articles/{article.slug}.html"><strong>{escape(article.title)}</strong><span class="muted">{escape(article.cluster_type)} · {escape(article.confidence)} confidence</span><div>{escape(article.summary)}</div></a>'
            for article in sorted(scoped_articles, key=lambda item: item.title.lower())
        ) or "<div class='entry-link'>No scoped articles yet.</div>"
        note_cards_scope = "".join(
            f'<a class="entry-link" href="/entries/{entry.slug}.html"><strong>{escape(entry.title)}</strong><span class="muted">{escape(entry.folder or entry.source_name)}</span><div>{escape(entry.excerpt)}</div></a>'
            for entry in sorted(scoped_entries, key=lambda item: item.date or "", reverse=True)[:24]
        ) or "<div class='entry-link'>No scoped notes yet.</div>"
        scope_index_body = f"""
        <div class="wide-grid">
          <main class="list">
            <section class="card hero">
              <span class="kicker">Topic Wiki</span>
              <h1>{escape(topic.title)}</h1>
              <p class="muted">{escape(topic.description or f"Focused slice of the global wiki for {topic.title}.")}</p>
              <div class="button-row">
                <a class="button" href="/wikis/{topic.slug}/chat/index.html" style="text-decoration:none;">Ask this topic</a>
                <a class="button secondary" href="/wikis/{topic.slug}/browse/index.html" style="text-decoration:none;">Browse this topic</a>
                <a class="button secondary" href="/wikis/{topic.slug}/articles/index.html" style="text-decoration:none;">Topic articles</a>
              </div>
            </section>
            <section class="card">
              <div class="stat-grid">
                <div class="stat"><strong>{len(scoped_entries)}</strong><span class="muted">notes in scope</span></div>
                <div class="stat"><strong>{len(scoped_articles)}</strong><span class="muted">articles in scope</span></div>
              </div>
            </section>
            <section class="card">
              <h2>Articles</h2>
              <div class="list">{article_cards_scope}</div>
            </section>
            <section class="card">
              <h2>Notes</h2>
              <div class="list">{note_cards_scope}</div>
            </section>
          </main>
          <aside class="list">
            <section class="card">
              <h2>Return</h2>
              <p><a href="/index.html">Back to the main wiki</a></p>
            </section>
          </aside>
        </div>
        """
        scope_browse_body = f"""
        <div class="split-panels">
          <main class="list">
            <section class="card hero">
              <span class="kicker">Topic Browse</span>
              <h1>{escape(topic.title)}</h1>
              <p class="muted">Search only within this topic-scoped projection.</p>
            </section>
            <section class="card">
              <div class="filter-bar">
                <input class="filter-input" data-scope-query placeholder="Search this topic wiki..." />
                <select class="filter-select" data-scope-kind>
                  <option value="">All types</option>
                  <option value="note">Notes</option>
                  <option value="article">Articles</option>
                </select>
              </div>
              <div class="results-grid" data-scope-results></div>
            </section>
          </main>
          <aside class="list">
            <section class="card">
              <h2>Scope</h2>
              <p class="muted">{escape(topic.description or topic.title)}</p>
            </section>
          </aside>
        </div>
        <script>
        const scopeQueryInput = document.querySelector('[data-scope-query]');
        const scopeKindSelect = document.querySelector('[data-scope-kind]');
        const scopeResults = document.querySelector('[data-scope-results]');
        let scopeItems = [];
        function scopeScore(item, query) {{
          const terms = (query.toLowerCase().match(/[a-z0-9]+/g) || []);
          if (!terms.length) return 1;
          let score = 0;
          const hay = `${{item.title}} ${{item.excerpt || ''}} ${{(item.tags || []).join(' ')}} ${{item.meta || ''}}`.toLowerCase();
          for (const term of terms) {{
            if (hay.includes(term)) score += 1;
          }}
          return score;
        }}
        function renderScopeItems(items) {{
          scopeResults.innerHTML = items.length ? items.map((item) => `
            <a class="entry-link" href="${{item.url}}">
              <strong>${{item.title}}</strong>
              <span class="muted">${{item.kind}} · ${{item.meta || ''}}</span>
              <div>${{item.excerpt || ''}}</div>
            </a>
          `).join('') : '<div class="empty-state">No matches in this topic wiki.</div>';
        }}
        function applyScopeFilters() {{
          const query = scopeQueryInput.value.trim();
          const kind = scopeKindSelect.value;
          const rows = scopeItems.filter((item) => (!kind || item.kind === kind) && (!query || scopeScore(item, query) > 0));
          renderScopeItems(rows.slice(0, 200));
        }}
        async function initScopeBrowse() {{
          const response = await fetch('../search-index.json');
          scopeItems = await response.json();
          [scopeQueryInput, scopeKindSelect].forEach((node) => node.addEventListener('input', applyScopeFilters));
          scopeKindSelect.addEventListener('change', applyScopeFilters);
          applyScopeFilters();
        }}
        initScopeBrowse();
        </script>
        """
        scope_articles_body = f"""
        <div class="grid">
          <main class="list">
            <section class="card hero">
              <span class="kicker">Topic Articles</span>
              <h1>{escape(topic.title)}</h1>
              <p class="muted">Absorbed articles that match this topic scope.</p>
            </section>
            <section class="card">
              <div class="list">{article_cards_scope}</div>
            </section>
          </main>
          <aside class="card">
            <h2>Return</h2>
            <p><a href="/wikis/{topic.slug}/index.html">Back to topic wiki</a></p>
          </aside>
        </div>
        """
        scope_chat_body = f"""
        <div class="wide-grid">
          <main class="chat-shell">
            <section class="card hero">
              <span class="kicker">Ask This Topic</span>
              <h1>{escape(topic.title)}</h1>
              <p class="muted">This asks the same wiki API, but only over pages tagged into this topic-scoped projection.</p>
            </section>
            <section class="card">
              <form class="chat-form" data-chat-form>
                <textarea class="chat-input" name="query" placeholder="Ask about {escape(topic.title).lower()}"></textarea>
                <div class="button-row">
                  <button class="button" type="submit">Ask</button>
                  <button class="button secondary" type="button" data-clear-chat>Clear</button>
                </div>
              </form>
            </section>
            <section class="card">
              <p class="meta">Answer</p>
              <div class="answer-panel" data-chat-answer>Ask a question to get a synthesis grounded in this topic wiki.</div>
            </section>
            <section class="card">
              <p class="meta">Sources</p>
              <div class="source-grid" data-chat-sources></div>
            </section>
          </main>
        </div>
        <script>
        const topicScope = {json.dumps(topic.slug)};
        const topicChatForm = document.querySelector('[data-chat-form]');
        const topicAnswerBox = document.querySelector('[data-chat-answer]');
        const topicSourceBox = document.querySelector('[data-chat-sources]');
        const topicClearButton = document.querySelector('[data-clear-chat]');
        function renderTopicSources(items) {{
          topicSourceBox.innerHTML = items.length ? items.map((item) => `
            <a class="entry-link" href="${{item.url}}">
              <strong>${{item.title}}</strong>
              <span class="muted">${{item.kind}} · ${{item.folder || item.source_name || ''}}</span>
              <div>${{item.excerpt || ''}}</div>
            </a>
          `).join('') : '<div class="entry-link">No supporting pages found.</div>';
        }}
        async function askTopicWiki(query) {{
          topicAnswerBox.textContent = 'Thinking through this topic wiki...';
          topicSourceBox.innerHTML = '';
          const response = await fetch('/api/chat', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ query, scope: topicScope }}),
          }});
          const payload = await response.json();
          topicAnswerBox.textContent = payload.answer || 'No answer returned.';
          renderTopicSources(payload.sources || []);
        }}
        topicChatForm.addEventListener('submit', async (event) => {{
          event.preventDefault();
          const query = new FormData(topicChatForm).get('query').toString().trim();
          if (!query) return;
          await askTopicWiki(query);
        }});
        topicClearButton.addEventListener('click', () => {{
          topicChatForm.querySelector('textarea[name="query"]').value = '';
          topicAnswerBox.textContent = 'Ask a question to get a synthesis grounded in this topic wiki.';
          topicSourceBox.innerHTML = '';
        }});
        </script>
        """
        (site_topic_root / "index.html").write_text(html_shell(topic.title, scope_index_body, search_path="./search-index.json"))
        (site_topic_root / "search-index.json").write_text(json.dumps(scoped_items, indent=2, ensure_ascii=False), encoding="utf-8")
        (site_topic_browse / "index.html").write_text(html_shell(f"{topic.title} Browse", scope_browse_body, search_path="../search-index.json"))
        (site_topic_articles / "index.html").write_text(html_shell(f"{topic.title} Articles", scope_articles_body, search_path="../search-index.json"))
        (site_topic_chat / "index.html").write_text(html_shell(f"{topic.title} Ask", scope_chat_body, search_path="../search-index.json"))
        (wiki_topic_root / "_search_index.json").write_text(json.dumps(scoped_items, indent=2, ensure_ascii=False), encoding="utf-8")
        (wiki_topic_root / "_articles.json").write_text(
            json.dumps([article.to_frontmatter() for article in scoped_articles], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        (wiki_topic_root / "_index.md").write_text(
            f"# {topic.title}\n\n"
            + (topic.description + "\n\n" if topic.description else "")
            + "## Articles\n"
            + (
                "\n".join(f"- [{article.title}](../../articles/{article.slug}.md) [{article.confidence}]" for article in sorted(scoped_articles, key=lambda item: item.title.lower()))
                or "- None."
            )
            + "\n\n## Notes\n"
            + (
                "\n".join(f"- [{entry.title}](../../entries/{entry.slug}.md) [{entry.source_name}]" for entry in sorted(scoped_entries, key=lambda item: item.title.lower()))
                or "- None."
            )
            + "\n",
            encoding="utf-8",
        )
    sync_obsidian_compiled_wiki(config, entries, articles)
    return {
        "entries": len(entries),
        "articles": len(articles),
        "tags": len(tag_map),
        "backlinks": sum(len(v) for v in backlinks.values()),
        "semantic_items": len(semantic_index.get("items", [])),
    }


def query_entries(config: dict[str, Any], query: str, limit: int = 8, scope: str | None = None) -> list[dict[str, Any]]:
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    topics = load_topic_wikis(config)
    entry_scopes, article_scopes = build_topic_memberships(entries, articles, topics)
    lexical_results = build_query_results(
        entries,
        articles,
        query,
        limit=limit,
        scope=scope,
        entry_scopes=entry_scopes,
        article_scopes=article_scopes,
    )
    semantic_hits = semantic_hits_for_query(config, query, scope=scope)
    return merge_query_results(lexical_results, semantic_hits, entries, articles, limit)
