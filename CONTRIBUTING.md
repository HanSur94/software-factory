# Contributing

Thank you for wanting to make the Software Factory better. Questions, bugs and ideas are welcome as issues, changes as pull requests.

Deutsch: [CONTRIBUTING.de.md](CONTRIBUTING.de.md)

## How a contribution goes

1. For a larger change, open an issue first and say briefly what you plan.
2. Fork, create a branch and build the change.
3. Run the tests. They make no model calls and take a few minutes:

   ```bash
   pip install -r requirements.txt pytest
   python3 -m pytest -q
   ```

4. Open a pull request and say what changes and why.

## What we look for

- **Stay general:** The factory runs for any project. Nothing in the code may assume a certain project, machine or user. What is known about a project belongs in the project's profile (`.factory/profile.yaml`).
- **The control script decides, not an agent:** Order, rounds, budgets and parallel work stay in the Python code (`factory/pipeline.py`), so that they can be predicted and tested.
- **Tests for every change:** New behaviour gets a test under `tests/`. The tests use a stand-in `gh` and stand-in agents, never real models.
- **Security first:** Agents get no tokens, and changes to `.github/` and `.factory/` are thrown away. A contribution that loosens these limits needs a good reason.
- **Texts:** Short, clear sentences. Code comments are in English. A text for people is never written in the code: it stands under one key in `factory/i18n/de.json` and `factory/i18n/en.json`, and `tests/test_i18n.py` checks that both files have it. That holds for a translated page (`<html data-i18n>`) and for everything the factory writes on issues and pull requests (keys under `gh.`, in the project's language, `ui.language`). The board and the settings page are not translated yet and still carry German texts of their own.

## Licence

By contributing you agree that your contribution is under the project's [MIT licence](LICENSE).
