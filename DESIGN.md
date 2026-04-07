# Design System — Personal Wiki

## Product Context
- **What this is:** An Obsidian-first second-brain companion that compiles notes, imported documents, bookmarks, and synthesized wiki pages into a calmer reading and command surface.
- **Who it's for:** One power user who thinks in notes, reads heavily, and wants better retrieval, capture, and synthesis without abandoning their existing vault.
- **Space/industry:** Personal knowledge management, research workflow, and AI-assisted note synthesis.
- **Project type:** Local-first web app companion with an optional hosted read mirror.

## Aesthetic Direction
- **Direction:** Editorial workbench
- **Decoration level:** Intentional
- **Mood:** Calm, literate, and high-signal. The product should feel like a private study and research desk, not a SaaS dashboard or AI toy.
- **Reference sites:** Obsidian, Capacities, Reflect, Heptabase, and editorial publishing layouts were used as category references, but this system deliberately centers Obsidian authorship instead of trying to replace it.

## Typography
- **Display/Hero:** `Newsreader` — gives reading views gravity and makes the product feel like a knowledge environment instead of admin software.
- **Body:** `Instrument Sans` — clear, compact, and modern without the overused default-product feel.
- **UI/Labels:** `Instrument Sans`
- **Data/Tables:** `Instrument Sans` with tabular numerals where possible
- **Code:** `JetBrains Mono`
- **Loading:** Google Fonts for `Newsreader`, `Instrument Sans`, and `JetBrains Mono`
- **Scale:** `12 / 14 / 16 / 20 / 28 / 42 / 64`

## Color
- **Approach:** Restrained
- **Primary:** `#1F4C5C` — trust, depth, navigation, primary actions
- **Secondary:** `#B66A3C` — warmth, emphasis, active highlights
- **Neutrals:** `#F5F1E8`, `#EFE7DA`, `#D6CBB8`, `#B8A88F`, `#66584B`, `#2C241D`
- **Semantic:** success `#2F6B4F`, warning `#B66A3C`, error `#A24732`, info `#1F4C5C`
- **Dark mode:** Not a priority. If added later, keep the same warm editorial feeling instead of switching to generic blue-black UI chrome.

## Spacing
- **Base unit:** 8px
- **Density:** Comfortable
- **Scale:** `2xs(4) xs(8) sm(12) md(16) lg(24) xl(32) 2xl(48) 3xl(64)`

## Layout
- **Approach:** Hybrid
- **Grid:** Persistent command rail + flexible reading stage; content pages use asymmetric main-plus-context layouts.
- **Max content width:** `1460px`
- **Border radius:** Default sharp corners. This product should feel precise and archival, not bubbly.

## Motion
- **Approach:** Minimal-functional
- **Easing:** enter `(ease-out)`, exit `(ease-in)`, move `(ease-in-out)`
- **Duration:** micro `(80ms)`, short `(140ms)`, medium `(220ms)`, long `(320ms)`

## Product Model
- **Canonical writing surface:** Obsidian
- **Local companion UI:** Search, ask, capture, upload, URL ingest, linked-doc review
- **Hosted UI:** Read-only mirror unless a real sync backend exists
- **Capture principle:** The local UI can add material too, but it must write back into the same vault-backed inbox rather than creating a parallel store

## Decisions Log
| Date | Decision | Rationale |
|------|----------|-----------|
| 2026-04-07 | Reset the UI around an editorial workbench | The previous interface felt like a generated dashboard and obscured the Obsidian-first model |
| 2026-04-07 | Keep Obsidian as the writing home | Replacing the vault with the app creates the wrong product center of gravity |
| 2026-04-07 | Turn Add Docs into Capture | The UI should support quick notes, uploads, excerpts, and URLs in one vault-backed intake surface |
