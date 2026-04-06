from __future__ import annotations

import json
import os
import re
import shutil
import textwrap
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha1
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import markdown
import yaml

try:
    from openai import OpenAI
except Exception:  # pragma: no cover - optional at runtime
    OpenAI = None

WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
INLINE_TAG_RE = re.compile(r"(?<!\w)#([A-Za-z][A-Za-z0-9_/\-]*)")
TOKEN_RE = re.compile(r"[a-z0-9]+")
DATE_FOLDER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}h\d{2})?$")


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
    kind: str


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
    return config


def workspace_paths(config: dict[str, Any]) -> dict[str, Path]:
    workspace = Path(config["workspace_dir"])
    return {
        "workspace": workspace,
        "raw_dir": workspace / "raw" / "entries",
        "absorbed_dir": workspace / "absorbed",
        "wiki_dir": workspace / "wiki",
        "site_dir": workspace / "site",
    }


def slugify(text: str) -> str:
    parts = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(parts) or "untitled"


def normalize_title(text: str) -> str:
    return slugify(Path(text).stem)


def path_matches(rel_path: str, patterns: list[str]) -> bool:
    rel = Path(rel_path)
    return any(rel.match(pattern) for pattern in patterns)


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
    rel_path = path.relative_to(Path(source["path"])).as_posix()
    title = extract_title(frontmatter, body, path.stem)
    aliases = ensure_list(frontmatter.get("aliases"))
    tags = sorted(set(ensure_list(frontmatter.get("tags")) + extract_inline_tags(body)))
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
            if path_matches(rel, excludes):
                continue
            collected[rel] = path
    return [collected[key] for key in sorted(collected)]


def read_source_entries(source: dict[str, Any]) -> list[Entry]:
    if source["type"] == "fieldtheory_jsonl":
        return read_fieldtheory_entries(source)
    return [read_markdown_entry(source, path) for path in iter_source_files(source)]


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


def build_query_results(entries: list[Entry], articles: list[AbsorbedArticle], query: str, limit: int = 8) -> list[dict[str, Any]]:
    terms = TOKEN_RE.findall(query.lower())
    ranked: list[tuple[int, dict[str, Any]]] = []

    for entry in entries:
        title_text = entry.title.lower()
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
            ranked.append(
                (
                    score,
                    {
                        "score": score,
                        "title": entry.title,
                        "slug": entry.slug,
                        "folder": entry.folder,
                        "source_name": entry.source_name,
                        "excerpt": entry.excerpt,
                        "kind": "note",
                        "url": f"/entries/{entry.slug}.html",
                    },
                )
            )

    for article in articles:
        title_text = article.title.lower()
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
            ranked.append(
                (
                    score,
                    {
                        "score": score,
                        "title": article.title,
                        "slug": article.slug,
                        "folder": article.cluster_key,
                        "source_name": article.generated_with,
                        "excerpt": article.summary,
                        "kind": "article",
                        "url": f"/articles/{article.slug}.html",
                    },
                )
            )

    ranked.sort(key=lambda item: (-item[0], item[1]["title"].lower()))
    return [item for _, item in ranked[:limit]]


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
                "excerpt": entry.excerpt,
                "content": truncate_text(entry.body, note_char_limit),
                "url": f"/entries/{entry.slug}.html",
                "date": entry.date,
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
                "excerpt": article.summary,
                "content": truncate_text(article.body, article_char_limit),
                "url": f"/articles/{article.slug}.html",
                "date": None,
            }
        )

    return corpus


def fallback_answer_from_sources(query: str, contextual_sources: list[dict[str, Any]]) -> str:
    lines = [f"Best matches for '{query}':"]
    for item in contextual_sources:
        lines.append(f"- {item['title']} ({item['kind']}): {item['excerpt']}")
    return "\n".join(lines)


def answer_query(config: dict[str, Any], query: str, limit: int = 6) -> dict[str, Any]:
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    results = build_query_results(entries, articles, query, limit=limit)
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
        page_refs[page_id] = PageRef(page_id=page_id, title=entry.title, url=f"/entries/{entry.slug}.html", kind="note")
        keys = {normalize_title(entry.title), normalize_title(entry.relative_path), normalize_title(Path(entry.relative_path).stem)}
        keys.update(normalize_title(alias) for alias in entry.aliases)
        for key in keys:
            if page_id not in link_index[key]:
                link_index[key].append(page_id)

    for article in articles:
        page_id = f"article:{article.id}"
        page_refs[page_id] = PageRef(page_id=page_id, title=article.title, url=f"/articles/{article.slug}.html", kind="article")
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


def html_shell(title: str, body: str, *, search_path: str = "/search-index.json") -> str:
    css = """
    :root { color-scheme: light; --bg: #f4f1ea; --panel: rgba(255, 252, 247, 0.92); --panel-strong: #fffdfa; --ink: #1c1917; --muted: #6a655f; --line: rgba(119, 102, 80, 0.16); --accent: #b2452d; --accent-deep: #7d2e1c; --accent-soft: #f6e1d8; --shadow: 0 18px 50px rgba(54, 36, 19, 0.08); --blue: #1d4f80; --blue-soft: #dde9f7; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: ui-serif, Georgia, Cambria, "Times New Roman", Times, serif; background:
      radial-gradient(circle at top left, rgba(255,239,214,0.9), transparent 30%),
      radial-gradient(circle at top right, rgba(219,233,247,0.85), transparent 32%),
      linear-gradient(180deg, #fbf8f2 0%, var(--bg) 100%);
      color: var(--ink); }
    a { color: var(--accent); }
    .shell { width: min(1220px, calc(100vw - 34px)); margin: 0 auto; padding: 28px 0 64px; }
    .topbar { display: flex; gap: 20px; align-items: center; justify-content: space-between; margin-bottom: 24px; }
    .brand { text-decoration: none; color: var(--ink); }
    .brand h1 { margin: 0; font-size: 1.7rem; letter-spacing: -0.03em; }
    .brand p { margin: 5px 0 0; color: var(--muted); font-size: 0.95rem; max-width: 48ch; }
    .top-actions { display: grid; gap: 10px; justify-items: end; }
    .nav { display: flex; flex-wrap: wrap; gap: 10px; }
    .nav a { text-decoration: none; color: var(--ink); font-size: 0.92rem; padding: 8px 12px; border-radius: 999px; border: 1px solid var(--line); background: rgba(255,255,255,0.68); }
    .nav a:hover { border-color: rgba(125,46,28,0.28); background: rgba(255,255,255,0.96); }
    .search { width: min(440px, 100%); padding: 13px 15px; border: 1px solid var(--line); border-radius: 999px; background: rgba(255,255,255,0.88); box-shadow: inset 0 1px 0 rgba(255,255,255,0.8); }
    .grid { display: grid; grid-template-columns: minmax(0, 1fr) 290px; gap: 24px; }
    .wide-grid { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(280px, 0.8fr); gap: 24px; }
    .card { background: var(--panel); backdrop-filter: blur(10px); border: 1px solid var(--line); border-radius: 22px; box-shadow: var(--shadow); padding: 24px; }
    .hero { position: relative; overflow: hidden; }
    .hero::after { content: ""; position: absolute; inset: auto -10% -30% auto; width: 260px; height: 260px; border-radius: 50%; background: radial-gradient(circle, rgba(178,69,45,0.14), transparent 68%); pointer-events: none; }
    .meta, .meta a { color: var(--muted); font-size: 0.95rem; }
    .chip-list { display: flex; flex-wrap: wrap; gap: 8px; }
    .chip { display: inline-flex; align-items: center; border-radius: 999px; padding: 6px 10px; background: var(--accent-soft); color: var(--accent); text-decoration: none; font-size: 0.9rem; border: 1px solid rgba(178,69,45,0.1); }
    .list { display: grid; gap: 12px; }
    .list a { text-decoration: none; }
    .entry-link { display: block; padding: 14px; border: 1px solid var(--line); border-radius: 16px; background: rgba(255,255,255,0.92); color: var(--ink); transition: transform 140ms ease, border-color 140ms ease, box-shadow 140ms ease; }
    .entry-link:hover { transform: translateY(-1px); border-color: rgba(29,79,128,0.24); box-shadow: 0 10px 26px rgba(29,79,128,0.08); }
    .entry-link strong { display: block; margin-bottom: 4px; }
    .muted { color: var(--muted); }
    .kicker { display: inline-flex; align-items: center; gap: 8px; font-size: 0.85rem; letter-spacing: 0.08em; text-transform: uppercase; color: var(--blue); background: var(--blue-soft); padding: 8px 12px; border-radius: 999px; border: 1px solid rgba(29,79,128,0.08); }
    .stat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
    .stat { padding: 14px; border-radius: 16px; background: rgba(255,255,255,0.74); border: 1px solid var(--line); }
    .stat strong { display: block; font-size: 1.3rem; margin-bottom: 4px; }
    h1, h2, h3 { line-height: 1.1; }
    h1 { letter-spacing: -0.03em; }
    pre { overflow: auto; padding: 14px; border-radius: 14px; background: #201b16; color: #f7f0e8; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .search-results { margin-top: 12px; display: grid; gap: 10px; }
    .search-results.hidden { display: none; }
    .section-heading { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 12px; }
    .eyebrow { font-size: 0.84rem; text-transform: uppercase; letter-spacing: 0.08em; color: var(--blue); }
    .content-grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); }
    .mini-card { padding: 16px; border-radius: 18px; border: 1px solid var(--line); background: rgba(255,255,255,0.82); }
    .mini-card strong { display: block; margin-bottom: 4px; }
    .hero-actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 18px; }
    .data-grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); }
    .metric-card { padding: 16px; border-radius: 18px; border: 1px solid var(--line); background: linear-gradient(180deg, rgba(255,255,255,0.96), rgba(255,248,242,0.85)); }
    .metric-card strong { display: block; font-size: 1.45rem; margin-bottom: 5px; }
    .bar-list { display: grid; gap: 12px; }
    .bar-row { display: grid; gap: 10px; grid-template-columns: minmax(120px, 1.1fr) minmax(0, 3fr) auto; align-items: center; }
    .bar-label { font-size: 0.94rem; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .bar-track { position: relative; height: 10px; border-radius: 999px; background: rgba(221,233,247,0.65); overflow: hidden; border: 1px solid rgba(29,79,128,0.08); }
    .bar-fill { position: absolute; inset: 0 auto 0 0; border-radius: inherit; background: linear-gradient(90deg, var(--accent), #de866f); }
    .bar-value { font-size: 0.88rem; color: var(--muted); }
    .timeline-list { display: grid; gap: 10px; }
    .timeline-item { display: flex; justify-content: space-between; gap: 14px; padding: 12px 14px; border-radius: 16px; border: 1px solid var(--line); background: rgba(255,255,255,0.82); }
    .callout { padding: 16px 18px; border-radius: 18px; border: 1px solid rgba(29,79,128,0.14); background: linear-gradient(180deg, rgba(221,233,247,0.56), rgba(255,255,255,0.84)); }
    .filter-bar { display: grid; gap: 12px; grid-template-columns: minmax(0, 2fr) repeat(3, minmax(0, 1fr)); margin-bottom: 18px; }
    .filter-input, .filter-select { width: 100%; padding: 12px 14px; border-radius: 14px; border: 1px solid var(--line); background: rgba(255,255,255,0.92); font: inherit; color: var(--ink); }
    .results-grid { display: grid; gap: 12px; }
    .result-meta { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
    .pill { display: inline-flex; align-items: center; gap: 6px; border-radius: 999px; padding: 5px 10px; background: rgba(221,233,247,0.48); color: var(--blue); font-size: 0.84rem; border: 1px solid rgba(29,79,128,0.08); }
    .bookmark-highlight { background: linear-gradient(180deg, rgba(255,255,255,0.96), rgba(246,225,216,0.54)); }
    .split-panels { display: grid; gap: 24px; grid-template-columns: minmax(0, 1.2fr) minmax(280px, 0.8fr); }
    .empty-state { padding: 20px; border-radius: 18px; border: 1px dashed var(--line); background: rgba(255,255,255,0.76); color: var(--muted); }
    .chat-shell { display: grid; gap: 18px; }
    .chat-form { display: grid; gap: 12px; }
    .chat-input { width: 100%; min-height: 132px; padding: 16px 18px; border-radius: 18px; border: 1px solid var(--line); background: rgba(255,255,255,0.92); font: inherit; color: var(--ink); resize: vertical; }
    .button-row { display: flex; gap: 10px; flex-wrap: wrap; }
    .button { border: 0; border-radius: 999px; padding: 11px 16px; background: linear-gradient(135deg, var(--accent), var(--accent-deep)); color: #fff8f4; font: inherit; cursor: pointer; box-shadow: 0 12px 24px rgba(125,46,28,0.18); }
    .button.secondary { background: rgba(255,255,255,0.84); color: var(--ink); border: 1px solid var(--line); box-shadow: none; }
    .answer-panel { white-space: pre-wrap; line-height: 1.55; }
    .source-grid { display: grid; gap: 10px; }
    .starter-list { display: grid; gap: 10px; }
    .starter { padding: 12px 14px; border-radius: 16px; border: 1px dashed rgba(29,79,128,0.22); background: rgba(221,233,247,0.35); cursor: pointer; text-align: left; font: inherit; color: var(--ink); }
    @media (max-width: 900px) { .grid, .wide-grid, .split-panels, .filter-bar { grid-template-columns: 1fr; } .topbar { flex-direction: column; align-items: stretch; } .top-actions { justify-items: stretch; } .nav { justify-content: flex-start; } .stat-grid { grid-template-columns: 1fr; } }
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
        const hay = `${{item.title}} ${{(item.tags || []).join(' ')}} ${{item.meta || ''}} ${{item.excerpt || ''}}`.toLowerCase();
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
    <div class="topbar">
      <a class="brand" href="/index.html">
        <h1>Personal Wiki</h1>
        <p>Compiled from Obsidian, session-captured Notion snapshots, and absorbed concept articles</p>
      </a>
      <div class="top-actions">
        <div class="nav">
          <a href="/index.html">Home</a>
          <a href="/browse/index.html">Browse</a>
          <a href="/bookmarks/index.html">Bookmarks</a>
          <a href="/chat/index.html">Ask</a>
          <a href="/articles/index.html">Articles</a>
        </div>
        <input class="search" data-search-input placeholder="Search notes, articles, tags, folders" />
        <div class="search-results hidden" data-search-results></div>
      </div>
    </div>
    {body}
  </div>
  {script}
</body>
</html>
"""


def build_site(config: dict[str, Any]) -> dict[str, int]:
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    link_index, page_refs = build_link_index(entries, articles)
    entries_by_id = {entry.id: entry for entry in entries}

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
    site_topics = site_dir / "topics"
    site_chat = site_dir / "chat"
    wiki_entries = wiki_dir / "entries"
    wiki_articles = wiki_dir / "articles"
    for directory in (
        site_entries,
        site_articles,
        site_browse,
        site_bookmarks,
        site_bookmark_insights,
        site_topics,
        site_chat,
        wiki_entries,
        wiki_articles,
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

    for entry in entries:
        body_html = render_markdown(entry.body, link_index, page_refs)
        article_refs = sorted(note_to_articles.get(entry.id, []), key=lambda item: item.title.lower())
        backlinks_html = ""
        linked_backrefs = sorted(set(backlinks.get(f"entry:{entry.id}", [])))
        if linked_backrefs:
            items = "".join(
                f'<a class="entry-link" href="{page_refs[page_id].url}"><strong>{escape(page_refs[page_id].title)}</strong><span class="muted">{escape(page_refs[page_id].kind)}</span></a>'
                for page_id in linked_backrefs
                if page_id in page_refs and page_id != f"entry:{entry.id}"
            )
            if items:
                backlinks_html = f"<div class='card'><h2>Backlinks</h2><div class='list'>{items}</div></div>"

        absorbed_html = ""
        if article_refs:
            items = "".join(
                f'<a class="entry-link" href="/articles/{article.slug}.html"><strong>{escape(article.title)}</strong><span class="muted">{escape(article.cluster_type)}</span><div>{escape(article.summary)}</div></a>'
                for article in article_refs
            )
            absorbed_html = f"<div class='card'><h2>Absorbed Into</h2><div class='list'>{items}</div></div>"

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
              <p class="meta">Entry ID: <code>{entry.id[:12]}</code></p>
            </div>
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
                "relative_path": entry.relative_path,
                "tags": entry.tags,
                "date": entry.date,
                "absorbed_into": [article.title for article in article_refs],
                "backlinks": [page_refs[page_id].title for page_id in linked_backrefs if page_id in page_refs],
            },
            sort_keys=False,
            allow_unicode=True,
        )
        (wiki_entries / f"{entry.slug}.md").write_text(f"---\n{wiki_text}---\n\n{entry.body}\n")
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
        for tag in entry.tags:
            tag_map[tag].append(note_item)

    for article in articles:
        body_html = render_markdown(article.body, link_index, page_refs)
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
            <p class="meta">{escape(article.cluster_type)} · {escape(article.generated_with)}</p>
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
              <p class="meta">Generated with: <code>{escape(article.generated_with)}</code></p>
            </div>
            <div class="card">
              <h2>Source Notes</h2>
              <div class="list">{source_note_cards or "<div class='entry-link'>No source notes.</div>"}</div>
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
                "generated_with": article.generated_with,
                "source_note_titles": article.source_note_titles,
                "backlinks": [page_refs[page_id].title for page_id in backlink_ids if page_id in page_refs],
            },
            sort_keys=False,
            allow_unicode=True,
        )
        (wiki_articles / f"{article.slug}.md").write_text(f"---\n{wiki_text}---\n\n{article.body}\n")
        article_item = {
            "title": article.title,
            "url": f"/articles/{article.slug}.html",
            "meta": f"{article.cluster_type}: {article.cluster_key}",
            "kind": "article",
            "tags": article.tags,
            "excerpt": article.summary,
            "source_name": article.generated_with,
            "source_type": "article",
            "folder": article.cluster_key,
            "date": None,
        }
        search_items.append(article_item)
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
          <span class="kicker">Local Knowledge Base</span>
          <h1>Your notes, collapsed into a usable wiki.</h1>
          <p class="muted">This build indexes local notes, keeps the raw sources intact, and adds absorbed concept articles so repeated ideas become durable pages instead of scattered fragments.</p>
          <div class="button-row">
            <a class="button" href="/chat/index.html" style="text-decoration:none;">Ask the wiki</a>
            <a class="button secondary" href="/browse/index.html" style="text-decoration:none;">Browse library</a>
            <a class="button secondary" href="/bookmarks/index.html" style="text-decoration:none;">Open bookmarks</a>
            <a class="button secondary" href="/bookmarks/insights/index.html" style="text-decoration:none;">Bookmark analytics</a>
            <a class="button secondary" href="/articles/index.html" style="text-decoration:none;">Browse absorbed articles</a>
          </div>
          <div class="chip-list" style="margin-top:18px;">{''.join(topic_cards[:24]) or "<span class='muted'>No tags found.</span>"}</div>
        </section>
        <section class="card">
          <div class="stat-grid">
            <div class="stat"><strong>{len(entries)}</strong><span class="muted">notes indexed</span></div>
            <div class="stat"><strong>{len(articles)}</strong><span class="muted">absorbed articles</span></div>
            <div class="stat"><strong>{len(tag_map)}</strong><span class="muted">tag topics</span></div>
            <div class="stat"><strong>{sum(len(items) for items in backlinks.values())}</strong><span class="muted">backlinks</span></div>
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
          <p class="meta">How to use it</p>
          <h2>Start with a question.</h2>
          <p class="muted">Use the Ask page for a synthesis-first answer, then open the linked notes and absorbed articles behind it.</p>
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
    (site_articles / "index.html").write_text(
        html_shell("Absorbed Articles", articles_index_body, search_path="../search-index.json")
    )
    (site_chat / "index.html").write_text(
        html_shell("Ask the Wiki", chat_body, search_path="../search-index.json")
    )
    (site_dir / "search-index.json").write_text(json.dumps(search_items, indent=2), encoding="utf-8")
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
    (wiki_dir / "_index.md").write_text(
        "# Personal Wiki Index\n\n## Articles\n"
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
    return {
        "entries": len(entries),
        "articles": len(articles),
        "tags": len(tag_map),
        "backlinks": sum(len(v) for v in backlinks.values()),
    }


def query_entries(config: dict[str, Any], query: str, limit: int = 8) -> list[dict[str, Any]]:
    entries = load_raw_entries(config)
    articles = load_absorbed_articles(config)
    return build_query_results(entries, articles, query, limit=limit)
