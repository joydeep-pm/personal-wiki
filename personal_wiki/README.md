# Personal Wiki

This is a file-first personal wiki builder inspired by the absorb-style workflow in the referenced gist, adapted to a local markdown corpus.

It does seven things:

1. Ingests markdown from an Obsidian vault and local Notion snapshot folders.
2. Adds arbitrary files or URLs into `personal_wiki_workspace/sources/inbox` through `python3 -m personal_wiki.cli add`.
3. Optionally ingests X/Twitter bookmarks from Field Theory CLI JSONL exports.
4. Normalizes source notes into `personal_wiki_workspace/raw/entries`.
5. Runs an `absorb` phase that synthesizes durable concept articles from recurring folders and tags.
6. Compiles notes and absorbed articles into `personal_wiki_workspace/wiki` with `_index.md`, `_backlinks.json`, `_graph.json`, `_log.md`, and `_articles.json`.
7. Builds a semantic index for notes and articles when embeddings are available, then uses it to improve related-document suggestions and hybrid query ranking.
8. Builds a searchable static site in `personal_wiki_workspace/site`, including Sources and Graph views.
9. Optionally builds topic-scoped sub-wikis as filtered projections under `site/wikis/<slug>` and `wiki/wikis/<slug>`.

## Commands

```bash
python3 -m personal_wiki.cli ingest --config personal_wiki/config.local.json
python3 -m personal_wiki.cli absorb --config personal_wiki/config.local.json
python3 -m personal_wiki.cli build --config personal_wiki/config.local.json
python3 -m personal_wiki.cli all --config personal_wiki/config.local.json
python3 -m personal_wiki.cli open --config personal_wiki/config.local.json
python3 -m personal_wiki.cli add ~/Downloads/paper.pdf --tags research,pdf --config personal_wiki/config.local.json
python3 -m personal_wiki.cli add "https://example.com/report" --title "Example Report" --with-absorb --config personal_wiki/config.local.json
python3 -m personal_wiki.cli lint --config personal_wiki/config.local.json
python3 -m personal_wiki.cli lint --fix --config personal_wiki/config.local.json
python3 -m personal_wiki.cli query "voice journal architecture"
python3 -m personal_wiki.cli query "agent loop" --scope ai-agents
python3 -m personal_wiki.cli ask "What themes keep repeating in my product notes?"
python3 -m personal_wiki.cli ask "What keeps repeating in my co-lending notes?" --scope co-lending
python3 -m personal_wiki.cli serve --port 4010
python3 -m personal_wiki.cli bundle-hosted --config personal_wiki/config.local.json --output /tmp/personal-wiki-ui-deploy
```

When the local server is running, the generated site now includes:

- `/index.html`: the main wiki home
- `/browse/index.html`: a client-side library browser for notes, articles, and imported bookmarks
- `/sources/index.html`: the `Capture` page for quick notes, pasted excerpts, uploads, URLs, and recent inbox activity
- `/graph/index.html`: graph explorer for explicit links, absorbed edges, and related-page inference
- `/bookmarks/index.html`: a dedicated X/Twitter bookmark view
- `/bookmarks/insights/index.html`: precomputed bookmark analytics for authors, domains, languages, and time windows
- `/articles/index.html`: absorbed article archive
- `/chat/index.html`: chat-with-your-wiki page backed by `POST /api/chat`
- `/wikis/<slug>/index.html`: optional topic-scoped sub-wiki home

## Recommended day-to-day flow

1. Keep Obsidian as the authoring surface.
2. Run `python3 -m personal_wiki.cli open --config personal_wiki/config.local.json` when you want the latest wiki locally.
3. Use `Ask`, `Browse`, and `Articles` for reading and synthesis.
4. Use `Capture` when you want to add quick notes, pasted excerpts, files, or URLs into the same Obsidian-backed vault structure.
5. The raw layer is organized as `raw/notes/` for quick captures, `raw/articles/` for clipped web pages, and `raw/inbox/` for miscellaneous files.
6. Treat the hosted Vercel deployment as the read-only version.

## Hosted private deployment

If you want the actual wiki UI hosted on Vercel without committing your private corpus into GitHub:

1. Refresh the local wiki build:

```bash
python3 -m personal_wiki.cli all --config personal_wiki/config.local.json
```

2. Generate a hosted deploy bundle from your local corpus:

```bash
python3 -m personal_wiki.cli bundle-hosted \
  --config personal_wiki/config.local.json \
  --output /tmp/personal-wiki-ui-deploy \
  --vercel-link-dir personal-wiki
```

3. Deploy that bundle directly to your private Vercel project:

```bash
vercel deploy /tmp/personal-wiki-ui-deploy --prod --scope your-team --yes --force --archive=tgz
```

The hosted bundle includes:

- the real generated wiki UI from `personal_wiki_workspace/site`
- `query-corpus.json` for hosted retrieval
- `api/chat.mjs` so hosted `Ask` works too
- `vercel.json` that packages the query corpus with the serverless function

If you define `topic_wikis` in config, the hosted `Ask` endpoint also accepts a `scope` and the generated topic pages call the API in scoped mode.

If the bundle contains your real notes and bookmarks, keep Vercel Authentication enabled on the project unless you explicitly want that corpus public.

## Source Model

- `obsidian-vault`: local markdown from the active Obsidian vault
- `notion-export`: local markdown exported from Notion into the vault
- `notion-connected`: session-captured Notion pages saved as markdown snapshots
- `fieldtheory_jsonl`: X/Twitter bookmarks synced by `fieldtheory-cli` into `~/.ft-bookmarks/bookmarks.jsonl`
- `document_tree`: implicit inbox source under `personal_wiki_workspace/sources/inbox`

## Document inbox

- `python3 -m personal_wiki.cli add <path-or-url>` routes captures by type: quick notes go to `raw/notes/`, clipped HTML pages go to `raw/articles/`, and miscellaneous files go to `raw/inbox/`.
- Supported extracted types are markdown, text, HTML, PDF, and DOCX. Unknown `text/*` files are also ingested as plain text.
- `add` rebuilds ingest + site by default, and `--with-absorb` also reruns article synthesis.
- Imported documents show up in search, Browse, Sources, and the Graph view, and they participate in linked-document suggestions.
- HTML URL capture now writes a clipper-style markdown note with source metadata into `raw/articles/`.
- The local Capture page now includes a UI form for quick notes, pasted excerpts, file upload, and URL ingest via the local `serve` API.

## Semantic retrieval

- The semantic layer writes cache/index files under `personal_wiki_workspace/semantic/`.
- It skips the large bookmark stream by default and focuses on local notes, imported docs, and absorbed articles.
- When `OPENAI_API_KEY` is present, the builder uses `text-embedding-3-small` to create vectors and the query layer uses them for hybrid retrieval.
- Without an API key, the semantic index still exists structurally, but the system falls back to lexical ranking and related-document heuristics.

## Field Theory integration

1. Install and sync your bookmarks:

```bash
npm install -g fieldtheory
ft sync
```

2. Add this source to your config if it is not already present:

```json
{
  "type": "fieldtheory_jsonl",
  "label": "x-bookmarks",
  "path": "~/.ft-bookmarks/bookmarks.jsonl"
}
```

3. Rebuild the wiki:

```bash
python3 -m personal_wiki.cli all --config personal_wiki/config.local.json
```

The importer turns each synced X bookmark into a wiki entry with the post text, author metadata, engagement stats, media links, and the original x.com URL.

The generated bookmark UI includes:

- a searchable bookmark browser with language and engagement-aware sorting
- a separate analytics page for top authors, linked domains, language mix, and recent bookmark cadence

## Absorb behavior

- If `OPENAI_API_KEY` is available in the shell, `absorb` will try to synthesize articles with the configured model.
- Only the top configured clusters use the model by default; the rest fall back deterministically so rebuilds stay fast and predictable.
- If no API key is present, or the model call fails or times out, the pipeline falls back to deterministic article generation so the wiki still builds cleanly.
- The current default absorb model is configured in the JSON config and can be changed there.
- Field Theory bookmark entries are excluded from absorb by default so thousands of bookmarks do not swamp the concept-article layer.

## Reused llm-wiki ideas

- Absorbed articles now carry richer frontmatter including `aliases`, `confidence`, and `source_count`.
- Exported markdown in `personal_wiki_workspace/wiki` now uses dual-linking for internal references: `[[Name]] ([Name](...))`.
- `lint` checks unresolved or ambiguous internal links, empty summaries, and missing generated index files.
- `lint --fix` safely patches generated wiki markdown to strip unresolved or ambiguous internal link markup without mutating your raw source notes.
- `topic_wikis` lets you define filtered sub-wikis without losing the global wiki.

## Notion snapshots

- Connected Notion pages are stored as local markdown in `personal_wiki_data/notion_connected`.
- Those files are treated like any other wiki source during ingest.
- If a fetched Notion page contains obvious secrets or connector noise, sanitize it before saving the snapshot so the wiki does not index sensitive material.
