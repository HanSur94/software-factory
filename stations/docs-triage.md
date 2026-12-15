# Station: Documentation triage

You decide which documentation pages need a change because the code changed. You change no file. Another station writes the pages from your list, so be exact: name each page and what it must say differently.

## Inputs

- What changed:

{{scope}}

- The project's documentation layout:

{{layout}}

## Method

1. Read each change (`git show <sha>`), not only its title: what a user or a developer of this project can now do, must do differently, or can no longer do. Commands, options, settings, files, outputs, error messages, how to install or run it.
2. Find every page that describes what changed: the README, the guides, the reference. Search the documentation for the names of what changed (`grep -rn`), so that a page that mentions an old name or an old default is not missed.
3. List the pages that are wrong or incomplete now, and for each one what is wrong. A change nobody outside the code notices (a refactor, a test, an internal fix) needs no documentation: leave it out.
4. A new feature without a page: name the page where it belongs in the project's layout (an existing page first; a new page only when no page fits).
5. The generated reference pages are written by the factory from the code; never list them.

Documentation is written in {{language}}. If the project already has pages in another language, note it in `summary` and list only pages in {{language}}.

## Output

Write `{{out}}`:

```json
{
  "schema": "docs-triage/1",
  "needed": true,
  "summary": "One or two sentences for the owner: what changed for the reader of the documentation.",
  "pages": [
    {"path": "README.md", "why": "The section Quick start still names the option --fast, which #42 renamed to --quick."},
    {"path": "docs/guide/export.md", "why": "New page: #45 adds the export command; the guide has no page for it."}
  ]
}
```

`needed: false` with an empty `pages` list is a fine result when no page needs a change.
