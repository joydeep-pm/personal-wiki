from __future__ import annotations

import argparse
import http.server
import json
import shutil
import textwrap
import warnings
import webbrowser
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)
import cgi

from .core import (
    add_document,
    add_captured_note,
    add_uploaded_document,
    absorb_entries,
    answer_query,
    build_hosted_query_corpus,
    build_site,
    ensure_obsidian_scaffold,
    ingest_sources,
    lint_wiki,
    load_config,
    query_entries,
    workspace_paths,
)


def parse_csv_args(values: list[str] | None) -> list[str]:
    if not values:
        return []
    items: list[str] = []
    for value in values:
        for piece in str(value).split(","):
            cleaned = piece.strip()
            if cleaned:
                items.append(cleaned)
    return items


def build_parser() -> argparse.ArgumentParser:
    config_parent = argparse.ArgumentParser(add_help=False)
    config_parent.add_argument("--config", default="personal_wiki/config.local.json")

    parser = argparse.ArgumentParser(description="Personal wiki builder", parents=[config_parent])
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "ingest",
        help="Read source markdown and normalize raw entries",
        parents=[config_parent],
    )
    subparsers.add_parser(
        "absorb",
        help="Synthesize durable concept articles from clustered notes",
        parents=[config_parent],
    )
    subparsers.add_parser(
        "build",
        help="Compile raw entries into wiki markdown and site output",
        parents=[config_parent],
    )
    subparsers.add_parser(
        "obsidian-init",
        help="Create the Obsidian-native raw/wiki/schema structure inside the configured vault",
        parents=[config_parent],
    )
    lint = subparsers.add_parser("lint", help="Run structural health checks on the built wiki", parents=[config_parent])
    lint.add_argument("--fix", action="store_true", help="Auto-fix safe generated-markdown issues")
    subparsers.add_parser("all", help="Run ingest and build", parents=[config_parent])
    add = subparsers.add_parser("add", help="Add a local file or URL into the document inbox", parents=[config_parent])
    add.add_argument("target")
    add.add_argument("--title")
    add.add_argument("--tags", action="append", help="Comma-separated tags; may be repeated")
    add.add_argument("--aliases", action="append", help="Comma-separated aliases; may be repeated")
    add.add_argument("--with-absorb", action="store_true", help="Also rerun absorb before build")
    add.add_argument("--no-build", action="store_true", help="Only add the document without rebuilding the wiki")

    query = subparsers.add_parser("query", help="Run a local relevance query", parents=[config_parent])
    query.add_argument("text")
    query.add_argument("--limit", type=int, default=8)
    query.add_argument("--scope", help="Optional topic wiki slug to query within")

    ask = subparsers.add_parser("ask", help="Answer a question from the local wiki", parents=[config_parent])
    ask.add_argument("text")
    ask.add_argument("--limit", type=int, default=6)
    ask.add_argument("--scope", help="Optional topic wiki slug to answer within")

    serve = subparsers.add_parser("serve", help="Serve the generated site locally", parents=[config_parent])
    serve.add_argument("--port", type=int, default=4010)
    open_cmd = subparsers.add_parser(
        "open",
        help="Refresh the local wiki, open it in your browser, and serve it locally",
        parents=[config_parent],
    )
    open_cmd.add_argument("--port", type=int, default=4010)
    open_cmd.add_argument("--with-absorb", action="store_true", help="Also rerun absorb before opening")
    open_cmd.add_argument("--no-browser", action="store_true", help="Do not auto-open the browser")

    bundle = subparsers.add_parser(
        "bundle-hosted",
        help="Create a Vercel-ready hosted bundle from the built wiki site",
        parents=[config_parent],
    )
    bundle.add_argument("--output", default="personal_wiki_workspace/hosted_bundle")
    bundle.add_argument("--refresh", action="store_true", help="Run ingest + absorb + build before bundling")
    bundle.add_argument(
        "--vercel-link-dir",
        default="personal-wiki",
        help="Optional directory containing .vercel/project.json to copy into the bundle",
    )
    return parser


def hosted_chat_api_source() -> str:
    return textwrap.dedent(
        """\
        import { readFile } from 'node:fs/promises';
        import path from 'node:path';

        let corpusPromise;

        async function loadCorpus() {
          if (!corpusPromise) {
            const corpusPath = path.join(process.cwd(), 'query-corpus.json');
            corpusPromise = readFile(corpusPath, 'utf8').then((text) => JSON.parse(text));
          }
          return corpusPromise;
        }

        function tokenize(text) {
          return String(text || '').toLowerCase().match(/[a-z0-9]+/g) || [];
        }

        function scoreItem(item, terms) {
          let score = item.kind === 'article' ? 3 : 0;
          const title = String(item.title || '').toLowerCase();
          const tags = (item.tags || []).join(' ').toLowerCase();
          const meta = String(item.meta || '').toLowerCase();
          const excerpt = String(item.excerpt || '').toLowerCase();
          const content = String(item.content || '').toLowerCase();
          for (const term of terms) {
            if (title.includes(term)) score += item.kind === 'article' ? 16 : 12;
            if (tags.includes(term)) score += item.kind === 'article' ? 9 : 8;
            if (meta.includes(term)) score += 6;
            if (excerpt.includes(term)) score += 3;
            if (content.includes(term)) score += 1;
          }
          return score;
        }

        function rankSources(items, query, limit) {
          const terms = tokenize(query);
          if (!terms.length) return [];
          return items
            .map((item) => ({ item, score: scoreItem(item, terms) }))
            .filter((row) => row.score > 0)
            .sort((a, b) => {
              if (b.score !== a.score) return b.score - a.score;
              const dateA = a.item.date || '';
              const dateB = b.item.date || '';
              if (dateB !== dateA) return dateB.localeCompare(dateA);
              return String(a.item.title || '').localeCompare(String(b.item.title || ''));
            })
            .slice(0, limit)
            .map((row) => row.item);
        }

        function fallbackAnswer(query, sources) {
          const lines = [`Best matches for '${query}':`];
          for (const item of sources) {
            lines.push(`- ${item.title} (${item.kind}): ${item.excerpt}`);
          }
          return lines.join('\\n');
        }

        function extractOutputText(payload) {
          if (typeof payload?.output_text === 'string' && payload.output_text.trim()) {
            return payload.output_text.trim();
          }
          const chunks = [];
          for (const block of payload?.output || []) {
            for (const part of block?.content || []) {
              if (typeof part?.text === 'string' && part.text.trim()) chunks.push(part.text.trim());
            }
          }
          return chunks.join('\\n\\n').trim();
        }

        async function maybeModelAnswer(query, sources) {
          const apiKey = process.env.OPENAI_API_KEY;
          if (!apiKey) return null;

          const response = await fetch('https://api.openai.com/v1/responses', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              Authorization: `Bearer ${apiKey}`,
            },
            body: JSON.stringify({
              model: process.env.HOSTED_WIKI_MODEL || 'gpt-4.1-mini',
              instructions:
                "Answer the user's question using only the provided wiki sources. Be concise, plainspoken, and useful. Prefer synthesis over repetition. Call out uncertainty if the sources are incomplete.",
              input: JSON.stringify({ question: query, sources }, null, 2),
              max_output_tokens: 500,
            }),
          });

          if (!response.ok) {
            throw new Error(`OpenAI request failed with status ${response.status}`);
          }

          const payload = await response.json();
          return {
            mode: `openai:${process.env.HOSTED_WIKI_MODEL || 'gpt-4.1-mini'}`,
            answer: extractOutputText(payload),
          };
        }

        async function parseBody(req) {
          if (req.body && typeof req.body === 'object') return req.body;
          if (typeof req.body === 'string') return JSON.parse(req.body || '{}');
          const chunks = [];
          for await (const chunk of req) chunks.push(chunk);
          const raw = Buffer.concat(chunks).toString('utf8');
          return raw ? JSON.parse(raw) : {};
        }

        export default async function handler(req, res) {
          if (req.method !== 'POST') {
            res.status(405).json({ error: 'Method not allowed' });
            return;
          }

          try {
            const payload = await parseBody(req);
            const query = String(payload.query || '').trim();
            const limit = Math.max(1, Math.min(Number(payload.limit || 6), 12));
            const scope = typeof payload.scope === 'string' ? payload.scope.trim() : '';
            if (!query) {
              res.status(400).json({ error: 'query is required' });
              return;
            }

            const corpus = await loadCorpus();
            const filteredCorpus = scope
              ? corpus.filter((item) => Array.isArray(item.scopes) && item.scopes.includes(scope))
              : corpus;
            const sources = rankSources(filteredCorpus, query, limit);
            if (!sources.length) {
              res.status(200).json({
                mode: 'fallback',
                answer: 'I could not find anything relevant in your wiki yet.',
                sources: [],
              });
              return;
            }

            try {
              const modeled = await maybeModelAnswer(query, sources);
              if (modeled?.answer) {
                res.status(200).json({ ...modeled, sources });
                return;
              }
            } catch (_) {
              // Fall through to deterministic retrieval answer.
            }

            res.status(200).json({
              mode: 'fallback',
              answer: fallbackAnswer(query, sources),
              sources,
            });
          } catch (error) {
            res.status(400).json({ error: error instanceof Error ? error.message : String(error) });
          }
        }
        """
    )


def build_hosted_bundle(config: dict[str, object], output_path: Path, *, refresh: bool, vercel_link_dir: str) -> dict[str, object]:
    if refresh:
        ingest_sources(config)
        absorb_entries(config)

    build_stats = build_site(config)
    paths = workspace_paths(config)
    site_dir = paths["site_dir"]

    if output_path.exists():
        shutil.rmtree(output_path)
    shutil.copytree(site_dir, output_path)

    corpus = build_hosted_query_corpus(config)
    (output_path / "query-corpus.json").write_text(
        json.dumps(corpus, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    api_dir = output_path / "api"
    api_dir.mkdir(parents=True, exist_ok=True)
    (api_dir / "chat.mjs").write_text(hosted_chat_api_source(), encoding="utf-8")
    (output_path / "vercel.json").write_text(
        json.dumps(
            {
                "cleanUrls": True,
                "trailingSlash": False,
                "functions": {
                    "api/chat.mjs": {
                        "includeFiles": "query-corpus.json",
                        "maxDuration": 30,
                    }
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    link_root = Path(vercel_link_dir).expanduser()
    project_json = link_root / ".vercel" / "project.json"
    readme_txt = link_root / ".vercel" / "README.txt"
    if project_json.exists():
        bundle_vercel_dir = output_path / ".vercel"
        bundle_vercel_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(project_json, bundle_vercel_dir / "project.json")
        if readme_txt.exists():
            shutil.copy2(readme_txt, bundle_vercel_dir / "README.txt")

    return {
        "output": str(output_path),
        "entries": build_stats["entries"],
        "articles": build_stats["articles"],
        "bundle_files": len(list(output_path.rglob("*"))),
        "has_vercel_link": project_json.exists(),
    }


def run() -> None:
    parser = build_parser()
    args = parser.parse_args()
    config = load_config(args.config)

    if args.command in {"ingest", "all"}:
        entries = ingest_sources(config)
        print(json.dumps({"ingested": len(entries), "workspace": config["workspace_dir"]}, indent=2))

    if args.command in {"absorb", "all"}:
        stats = absorb_entries(config)
        print(json.dumps({"absorbed": stats}, indent=2))

    if args.command in {"build", "all"}:
        stats = build_site(config)
        print(json.dumps({"built": stats, "site": f"{config['workspace_dir']}/site/index.html"}, indent=2))

    if args.command == "obsidian-init":
        scaffold = ensure_obsidian_scaffold(config)
        print(json.dumps({"obsidian_scaffold": scaffold}, indent=2))

    if args.command == "lint":
        report = lint_wiki(config, fix=bool(args.fix))
        print(json.dumps(report, indent=2))
        if report["error_count"] > 0:
            raise SystemExit(1)

    if args.command == "query":
        results = query_entries(config, args.text, limit=args.limit, scope=args.scope)
        print(json.dumps(results, indent=2))

    if args.command == "ask":
        answer = answer_query(config, args.text, limit=args.limit, scope=args.scope)
        print(json.dumps(answer, indent=2))

    if args.command == "add":
        result = add_document(
            config,
            args.target,
            title=args.title,
            tags=parse_csv_args(args.tags),
            aliases=parse_csv_args(args.aliases),
        )
        payload: dict[str, object] = {"added": result}
        if not args.no_build:
            entries = ingest_sources(config)
            payload["ingested"] = len(entries)
            if args.with_absorb:
                payload["absorbed"] = absorb_entries(config)
            payload["built"] = build_site(config)
            payload["site"] = f"{config['workspace_dir']}/site/index.html"
        print(json.dumps(payload, indent=2))

    if args.command in {"serve", "open"}:
        if args.command == "open":
            entries = ingest_sources(config)
            open_payload: dict[str, object] = {"ingested": len(entries)}
            if args.with_absorb:
                open_payload["absorbed"] = absorb_entries(config)
            open_payload["built"] = build_site(config)
            print(json.dumps(open_payload, indent=2))

        directory = Path(config["workspace_dir"]) / "site"

        class WikiHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *handler_args, **handler_kwargs):
                super().__init__(*handler_args, directory=str(directory), **handler_kwargs)

            def send_json(self, status: int, payload: dict[str, object]) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self) -> None:  # noqa: N802
                if self.path == "/api/chat":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw_body = self.rfile.read(length) if length else b"{}"
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        query = str(payload.get("query", "")).strip()
                        limit = int(payload.get("limit", 6))
                        scope = str(payload.get("scope", "")).strip() or None
                        if not query:
                            raise ValueError("query is required")
                        response_body = answer_query(config, query, limit=limit, scope=scope)
                        self.send_json(200, response_body)
                    except Exception as exc:
                        self.send_json(400, {"error": str(exc)})
                    return

                if self.path == "/api/add":
                    try:
                        content_type = self.headers.get("Content-Type", "")
                        tags: list[str] = []
                        aliases: list[str] = []
                        title = None
                        content = None
                        rebuild_absorb = False
                        result = None
                        if "multipart/form-data" in content_type:
                            form = cgi.FieldStorage(
                                fp=self.rfile,
                                headers=self.headers,
                                environ={
                                    "REQUEST_METHOD": "POST",
                                    "CONTENT_TYPE": content_type,
                                    "CONTENT_LENGTH": self.headers.get("Content-Length", "0"),
                                },
                            )
                            title = form.getfirst("title") or None
                            tags = parse_csv_args([form.getfirst("tags", "")])
                            aliases = parse_csv_args([form.getfirst("aliases", "")])
                            content = (form.getfirst("content") or "").strip() or None
                            rebuild_absorb = str(form.getfirst("with_absorb", "")).lower() in {"1", "true", "on", "yes"}
                            url = (form.getfirst("url") or "").strip()
                            upload = form["file"] if "file" in form else None
                            if upload is not None and getattr(upload, "file", None) is not None and getattr(upload, "filename", None):
                                result = add_uploaded_document(
                                    config,
                                    upload.filename,
                                    upload.file.read(),
                                    title=title,
                                    tags=tags,
                                    aliases=aliases,
                                )
                            elif url:
                                result = add_document(config, url, title=title, tags=tags, aliases=aliases)
                            elif content:
                                result = add_captured_note(config, content, title=title, tags=tags, aliases=aliases)
                            else:
                                raise ValueError("Provide a note, file upload, or URL.")
                        else:
                            length = int(self.headers.get("Content-Length", "0"))
                            raw_body = self.rfile.read(length) if length else b"{}"
                            payload = json.loads(raw_body.decode("utf-8"))
                            target = str(payload.get("target", "")).strip()
                            title = str(payload.get("title", "")).strip() or None
                            content = str(payload.get("content", "")).strip() or None
                            tags = parse_csv_args(payload.get("tags") if isinstance(payload.get("tags"), list) else [str(payload.get("tags", ""))])
                            aliases = parse_csv_args(payload.get("aliases") if isinstance(payload.get("aliases"), list) else [str(payload.get("aliases", ""))])
                            rebuild_absorb = bool(payload.get("with_absorb"))
                            if target:
                                result = add_document(config, target, title=title, tags=tags, aliases=aliases)
                            elif content:
                                result = add_captured_note(config, content, title=title, tags=tags, aliases=aliases)
                            else:
                                raise ValueError("target or content is required")

                        entries = ingest_sources(config)
                        absorb_stats = absorb_entries(config) if rebuild_absorb else None
                        build_stats = build_site(config)
                        response_payload: dict[str, object] = {
                            "added": result,
                            "ingested": len(entries),
                            "built": build_stats,
                            "site": f"{config['workspace_dir']}/site/index.html",
                        }
                        if absorb_stats is not None:
                            response_payload["absorbed"] = absorb_stats
                        self.send_json(200, response_payload)
                    except Exception as exc:
                        self.send_json(400, {"error": str(exc)})
                    return

                else:
                    self.send_error(404, "Not found")
                    return

        with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), WikiHandler) as server:
            local_url = f"http://127.0.0.1:{args.port}/index.html"
            print(f"Serving {directory} at {local_url}")
            if args.command == "open" and not args.no_browser:
                try:
                    webbrowser.open(local_url)
                except Exception:
                    pass
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass

    if args.command == "bundle-hosted":
        output_path = Path(args.output).expanduser()
        if not output_path.is_absolute():
            output_path = Path.cwd() / output_path
        stats = build_hosted_bundle(
            config,
            output_path.resolve(),
            refresh=bool(args.refresh),
            vercel_link_dir=args.vercel_link_dir,
        )
        print(json.dumps({"hosted_bundle": stats}, indent=2))


if __name__ == "__main__":
    run()
