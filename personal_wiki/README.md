# Personal Wiki

This is a file-first personal wiki builder inspired by the absorb-style workflow in the referenced gist, adapted to a local markdown corpus.

It does five things:

1. Ingests markdown from an Obsidian vault and local Notion snapshot folders.
2. Optionally ingests X/Twitter bookmarks from Field Theory CLI JSONL exports.
3. Normalizes source notes into `personal_wiki_workspace/raw/entries`.
4. Runs an `absorb` phase that synthesizes durable concept articles from recurring folders and tags.
5. Compiles notes and absorbed articles into `personal_wiki_workspace/wiki` with `_index.md`, `_backlinks.json`, and `_articles.json`.
6. Builds a searchable static site in `personal_wiki_workspace/site`.

## Commands

```bash
python3 -m personal_wiki.cli ingest --config personal_wiki/config.local.json
python3 -m personal_wiki.cli absorb --config personal_wiki/config.local.json
python3 -m personal_wiki.cli build --config personal_wiki/config.local.json
python3 -m personal_wiki.cli all --config personal_wiki/config.local.json
python3 -m personal_wiki.cli query "voice journal architecture"
python3 -m personal_wiki.cli ask "What themes keep repeating in my product notes?"
python3 -m personal_wiki.cli serve --port 4010
python3 -m personal_wiki.cli bundle-hosted --config personal_wiki/config.local.json --output /tmp/personal-wiki-ui-deploy
```

When the local server is running, the generated site now includes:

- `/index.html`: the main wiki home
- `/browse/index.html`: a client-side library browser for notes, articles, and imported bookmarks
- `/bookmarks/index.html`: a dedicated X/Twitter bookmark view
- `/bookmarks/insights/index.html`: precomputed bookmark analytics for authors, domains, languages, and time windows
- `/articles/index.html`: absorbed article archive
- `/chat/index.html`: chat-with-your-wiki page backed by `POST /api/chat`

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

If the bundle contains your real notes and bookmarks, keep Vercel Authentication enabled on the project unless you explicitly want that corpus public.

## Source Model

- `obsidian-vault`: local markdown from the active Obsidian vault
- `notion-export`: local markdown exported from Notion into the vault
- `notion-connected`: session-captured Notion pages saved as markdown snapshots
- `fieldtheory_jsonl`: X/Twitter bookmarks synced by `fieldtheory-cli` into `~/.ft-bookmarks/bookmarks.jsonl`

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

## Notion snapshots

- Connected Notion pages are stored as local markdown in `personal_wiki_data/notion_connected`.
- Those files are treated like any other wiki source during ingest.
- If a fetched Notion page contains obvious secrets or connector noise, sanitize it before saving the snapshot so the wiki does not index sensitive material.
