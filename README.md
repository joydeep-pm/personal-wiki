# Personal Wiki

File-first personal wiki builder for local markdown notes, imported documents, connected Notion snapshots, and X/Twitter bookmarks synced through Field Theory.

The project does four main things:

1. Ingests markdown notes from sources like Obsidian and local Notion snapshots.
2. Lets you add arbitrary files or URLs into a document inbox for normalization and indexing.
3. Optionally ingests X bookmarks from `~/.ft-bookmarks/bookmarks.jsonl`.
4. Synthesizes recurring notes into higher-level concept articles through an `absorb` phase.
5. Builds a semantic side index for local notes and articles when embeddings are available.
6. Builds a searchable local companion app with browse, capture, graph, article, chat, bookmark, bookmark-analytics, and optional topic-sub-wiki views.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configure

Start from one of the bundled config examples in `personal_wiki/config.example.json` or `personal_wiki/config.sample.json`, then point the sources at your own note roots.

If you want model-backed absorb and ask flows, export `OPENAI_API_KEY` in your shell before running the CLI.

## Run

```bash
python3 -m personal_wiki.cli ingest --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli absorb --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli build --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli all --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli open --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli add ~/Downloads/paper.pdf --tags research,pdf --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli add "https://example.com/report" --title "Example Report" --with-absorb --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli lint --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli lint --fix --config personal_wiki/config.sample.json
python3 -m personal_wiki.cli query "co lending"
python3 -m personal_wiki.cli query "agents" --scope ai-agents
python3 -m personal_wiki.cli ask "What themes keep repeating in my notes?"
python3 -m personal_wiki.cli serve --config personal_wiki/config.sample.json --port 4010
python3 -m personal_wiki.cli bundle-hosted --config personal_wiki/config.sample.json --output /tmp/personal-wiki-ui-deploy
```

The generated site includes:

- `/index.html`
- `/browse/index.html`
- `/sources/index.html` as the local `Capture` surface for quick notes, pasted excerpts, file uploads, and URLs
- `/graph/index.html`
- `/bookmarks/index.html`
- `/bookmarks/insights/index.html`
- `/articles/index.html`
- `/chat/index.html`
- `/wikis/<slug>/index.html`

If you want to host the actual wiki UI privately on Vercel without committing your personal corpus into GitHub, use `bundle-hosted` to generate a deploy bundle locally and then deploy that bundle directly with the Vercel CLI.

## Simplest workflow

1. Write notes in Obsidian.
2. Run `python3 -m personal_wiki.cli open --config personal_wiki/config.local.json`.
3. Use the local browser UI for `Ask`, `Browse`, and `Capture`.
4. Use `Capture` for quick notes, pasted excerpts, PDFs, files, or URLs that do not already live in Obsidian.
5. Captures are organized in the vault as:
   `raw/notes/` for quick notes, `raw/articles/` for clipped web pages, and `raw/inbox/` for miscellaneous files.
6. Treat the hosted Vercel URL as the read-only version for browsing and asking, not the place where you ingest new files.

More detailed package notes live in `personal_wiki/README.md`.
