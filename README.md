# Personal Wiki

File-first personal wiki builder for local markdown notes, connected Notion snapshots, and X/Twitter bookmarks synced through Field Theory.

The project does four main things:

1. Ingests markdown notes from sources like Obsidian and local Notion snapshots.
2. Optionally ingests X bookmarks from `~/.ft-bookmarks/bookmarks.jsonl`.
3. Synthesizes recurring notes into higher-level concept articles through an `absorb` phase.
4. Builds a searchable local site with browse, article, chat, bookmark, and bookmark-analytics views.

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
python3 -m personal_wiki.cli query "co lending"
python3 -m personal_wiki.cli ask "What themes keep repeating in my notes?"
python3 -m personal_wiki.cli serve --config personal_wiki/config.sample.json --port 4010
python3 -m personal_wiki.cli bundle-hosted --config personal_wiki/config.sample.json --output /tmp/personal-wiki-ui-deploy
```

The generated site includes:

- `/index.html`
- `/browse/index.html`
- `/bookmarks/index.html`
- `/bookmarks/insights/index.html`
- `/articles/index.html`
- `/chat/index.html`

If you want to host the actual wiki UI privately on Vercel without committing your personal corpus into GitHub, use `bundle-hosted` to generate a deploy bundle locally and then deploy that bundle directly with the Vercel CLI.

More detailed package notes live in `personal_wiki/README.md`.
