# Security

The Software Factory lets agents write code in other people's repositories. We take gaps seriously through which an agent, an issue or a pull request gets at tokens, secrets or someone else's runners.

Deutsch: [SECURITY.de.md](SECURITY.de.md)

## Reporting a vulnerability

Please open **no public issue**. Report it privately with [Report a vulnerability](https://github.com/HanSur94/software-factory/security/advisories/new) on GitHub. Say how to trigger it and what someone can do with it. We answer as soon as we can and tell you what happens next.

## What is in scope

- Agents or checks that get at `GITHUB_TOKEN`, the Claude access or other secrets
- Ways in which an issue or a pull request runs code on a self-hosted runner without the owner agreeing
- Changes to `.github/` or `.factory/` that get through in spite of the lock
- Scenario text of the judge that reaches the implementer

## Note for operators

Self-hosted runners belong only on private repositories, or on repositories whose workflows run no pull requests from forks. The factory itself runs its tests on GitHub's own runners.
