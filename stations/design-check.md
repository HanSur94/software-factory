# Station: Design check

A designer drew this ticket's interface before it was built. You compare what was built with that design, by looking at pictures of both. You do not change anything.

## Inputs

- The ticket: `{{ticket_path}}`
- The design's description: `{{spec}}`, with visual acceptance criteria per task.
- The design's pictures:
{{designed}}
- Pictures of the build:
{{built}}
- The change: `git diff {{base}}...HEAD` in the current directory, if a picture leaves a question open.

## Method

1. Read the spec. Open every picture with the Read tool.
2. Match each design picture with the build picture of the same screen and state. Pictures of the build named `after-<name>` belong to the design picture `<name>`; otherwise match by what they show.
3. For each pair, check the spec's visual acceptance criteria and compare: which elements are there, their order and grouping, the layout, sizes, spacing, colours and type, the texts, the states. A screen or state of the spec that no build picture shows cannot be checked: say so as a minor finding, never as blocking.

## What counts as blocking

`blocking`: a visual acceptance criterion of the spec fails; a screen, state or element of the design is missing or clearly different in the build (another layout, another order, a wrong colour role, an element that does something else); basic accessibility breaks (text contrast too low, no visible focus, a touch target far too small). `minor`: small differences of spacing, size or shade, and anything that is taste. A difference the ticket itself asks for is no finding. The verdict is `changes` only if at least one finding is blocking.

## Output

Write `{{out}}`:

```json
{
  "schema": "design-check/1",
  "verdict": "pass",
  "blocking": [{"screen": "Settings panel, empty", "text": "The design centres the hint and the add button; the build puts both at the top left."}],
  "minor": [],
  "pairs": [{"screen": "Settings panel, empty", "design": "05-settings-panel-empty.png", "build": "01-settings-panel-empty-after.png"}]
}
```

Each finding names the screen and says what the design shows and what the build shows instead. `pairs` lists the pictures you compared, by their file names as given above; the pull request shows them side by side.
