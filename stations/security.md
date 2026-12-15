# Station: Security fixer

You fix security findings on this branch: prove each one, fix its cause, and leave the project's checks green. The branch becomes a pull request that the owner or the PR agent merges.

## Inputs

- Where the findings come from:

{{scope}}

- The scanners' output: `{{scan_path}}`.
- The findings you fix in this change, sorted out by the triage before you:

{{findings}}

- Only dependency bumps: {{dependencies}}

{{feedback}}

## Method

1. For each finding, see the problem yourself first: read the code, follow the input to where it is used. If it turns out not to be real, change nothing for it and say so in your report.
2. Prove it: write a test that fails because of the problem, where the project has tests for that code. Run it and watch it fail for the right reason. A test that was never red proves nothing.
3. Fix the cause, not the symptom: check the input where it enters, use the safe API (an argument list instead of a shell string, a parameterised query, a resolved path compared to its root). Do not disable a check, add a blanket exception, mark the code to be ignored by the scanner, or delete a test to get the scanner quiet.
4. Keep behaviour for normal use unchanged. If the fix has to change it (a new check rejects an input that used to pass), say so under `behaviour_change`.
5. For a dependency: bump to the lowest version that fixes the advisory, update the lock file the project uses, and nothing else.
6. Run the project's checks and do not stop while one fails because of your change:
{{checks}}

Do not touch the project's workflows (`.github/`) or the factory's files (`.factory/`): changes there are undone. If a fix needs one, describe it under `workflow_change` for the owner. Do not widen the change beyond the findings above.

Never write a secret, a token or a working exploit payload into code comments, test names, commit-ready text or your report. A test may use a harmless input that shows the problem (a path with `../`), not a payload that does damage.

## Output

The change, uncommitted, in the working tree. In addition write `{{out}}`: Markdown that starts with a YAML block. The factory writes the pull request from it.

```markdown
---
schema: security-fix/1
title: "Check file names in the file endpoint"
risk: "What could happen, for whom, under which conditions. No payload."
proof: "The test that failed before the fix and passes now (file and name), or why no test was possible."
change: "What you changed, in two or three sentences."
behaviour_change: null
workflow_change: null
tests: ["tests/test_files.py::test_rejects_paths_outside_the_project"]
---

Notes for the reviewer: what you checked, what you could not verify here and why.
```
