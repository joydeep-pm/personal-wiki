from __future__ import annotations

import argparse
import http.server
import json
from pathlib import Path

from .core import absorb_entries, answer_query, build_site, ingest_sources, load_config, query_entries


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
    subparsers.add_parser("all", help="Run ingest and build", parents=[config_parent])

    query = subparsers.add_parser("query", help="Run a local relevance query", parents=[config_parent])
    query.add_argument("text")
    query.add_argument("--limit", type=int, default=8)

    ask = subparsers.add_parser("ask", help="Answer a question from the local wiki", parents=[config_parent])
    ask.add_argument("text")
    ask.add_argument("--limit", type=int, default=6)

    serve = subparsers.add_parser("serve", help="Serve the generated site locally", parents=[config_parent])
    serve.add_argument("--port", type=int, default=4010)
    return parser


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

    if args.command == "query":
        results = query_entries(config, args.text, limit=args.limit)
        print(json.dumps(results, indent=2))

    if args.command == "ask":
        answer = answer_query(config, args.text, limit=args.limit)
        print(json.dumps(answer, indent=2))

    if args.command == "serve":
        directory = Path(config["workspace_dir"]) / "site"

        class WikiHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *handler_args, **handler_kwargs):
                super().__init__(*handler_args, directory=str(directory), **handler_kwargs)

            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/api/chat":
                    self.send_error(404, "Not found")
                    return

                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                    query = str(payload.get("query", "")).strip()
                    limit = int(payload.get("limit", 6))
                    if not query:
                        raise ValueError("query is required")
                    response_body = answer_query(config, query, limit=limit)
                    encoded = json.dumps(response_body, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except Exception as exc:
                    encoded = json.dumps({"error": str(exc)}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)

        with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), WikiHandler) as server:
            print(f"Serving {directory} at http://127.0.0.1:{args.port}/index.html")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    run()
