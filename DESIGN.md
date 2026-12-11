---
name: sourceledger
description: Reading-focused documentation with a visible source-to-output trail.
colors:
  paper: "#f4f1ea"
  ink: "#1b1a18"
  muted: "#59554d"
  link: "#1e3f78"
  selection: "#e3eaf5"
  rule: "#cbc5b8"
  code: "#eae6dc"
  panel: "#1e3f78"
  on-panel: "#f4f1ea"
  signal: "#bfd5ff"
typography:
  display:
    fontFamily: '"Newsreader", Georgia, serif'
  body:
    fontFamily: '"IBM Plex Sans", Arial, sans-serif'
  code:
    fontFamily: '"IBM Plex Mono", ui-monospace, "Cascadia Code", monospace'
---

# Design system: sourceledger

Zensical supplies the reading layout, search, navigation and Python API reference.
The site serves the Markdown in `docs/` at the published `/sourceledger/` address.
`use_directory_urls = false` preserves the published `.html` page addresses.

## Colour and typography

`docs/assets/docs-tokens.css` defines the shared colour and font tokens.
`docs/assets/brand.css` applies the Monograph palette: warm paper, dark ink and Prussian blue links. Pale blue marks the selected navigation entry and text selection.
The provenance flow uses a deep blue panel with light blue source identifiers.
Muted blue text, rules and code surfaces support the reading hierarchy.
In light mode, code strings and constants use darker green and violet to keep 4.5:1 on the code surface.
Search keeps the theme's black foreground so its translucent result counts retain contrast.
The social card uses the same palette, with muted light blue text and blue rules on its panel.
Its ruled paper represents a ledger. Status colours retain their semantic meaning.
Links stay underlined. Keyboard focus remains visible.

The site serves Newsreader for display text, IBM Plex Sans for prose and IBM Plex Mono for code.
The [font notices](docs/assets/fonts/README.md) sit beside the local font files.

## Reading and navigation

The five top-level navigation entries remain Start here, Learn, Use, How it works and
Safe use. Related pages sit beneath these entries. A recipient arrives by a deep link to
`check-a-dataset.html`, under Safe use, so that URL stays stable.
The theme supplies the responsive drawer, search dialog and table of contents.
Breadcrumbs and previous and next links help readers move between pages. Code blocks have
copy buttons, and each Markdown page links to its GitHub editor.
`docs/assets/docs.js` gives the drawer and search native buttons and makes overflowing tables
reachable by keyboard. `docs/assets/docs.css` supplies the shared accessibility adjustments.

## Connected example

The home page connects the published source, recorded download and built output in one provenance flow.
Its three columns stack on a narrow screen. The revision table and validation result follow that flow.
The synthetic example changes the 2023 value from 419.31 to 419.32, and the table marks the changed cell.
The validation result wraps on a phone, has no copy button and carries a left rule in the flow panel's colour.
Both values and the checksums remain readable without JavaScript.
`tests/test_docs.py` checks this content against the real fetch, build and validation path.

The standalone example report uses the same synthetic sources as the report tests.
The home page and social card make no claims about users or adoption.

## Assets and previews

`docs/og-card.html` draws the social card in `docs/assets/og.png`.
`docs-overrides/main.html` supplies the link-preview metadata on every page.
`just og-card` regenerates the image and changes its URL hash so preview caches refresh.
`just docs` builds the whole site in strict mode and applies script hashes from
`docs/script-hashes.json` to each page’s Content Security Policy. Changes to inline scripts
require review of that allowlist. The policy is inserted before any scripts.
`just docs` checks the rendered preview metadata; `just docs-serve` previews it locally.

## Template source

The current Copier baseline is recorded in `.copier-answers.yml` under `_commit`.
The Zensical theme uses the local tokens and template overrides described above.
