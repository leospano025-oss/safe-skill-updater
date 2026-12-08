# safe-skill-updater

![safe-skill-updater: text-only changes stay, updates that bring code roll back for review](assets/cover.jpg)

[![License: MIT](https://img.shields.io/badge/license-MIT-34C759)](LICENSE)
![Works with Claude Code and Codex](https://img.shields.io/badge/works%20with-Claude%20Code%20%7C%20Codex-0B1220)
![Python 3.8+, standard library only](https://img.shields.io/badge/python-3.8%2B%20%C2%B7%20no%20dependencies-FFB020)

**Update your AI agent skills without letting unreviewed code in.**

Skills for Claude Code, Codex and other agents run with the agent's full permissions. `npx skills update` installs whatever the author pushed, including new scripts. This skill updates everything, keeps text-only improvements and rolls back any update that brings code, so nothing executable reaches your machine without a review.

```bash
npx skills add leospano025-oss/safe-skill-updater
```

Then ask your agent: *"update my skills safely"*.

## How it works

```
backup every skill ──▶ npx skills update ──▶ compare each skill with its backup
                                                  │
     only text/images/data changed ───────────────┼──▶ keep (instruction diffs go in the report)
     code, executables, links, hooks,             │
     new allowed-tools in SKILL.md ───────────────┼──▶ roll back, mark "pending review"
     new skill that contains code ────────────────┼──▶ remove, keep a copy in the backup
     skill deleted upstream ──────────────────────┴──▶ restore
```

Every run writes `~/.claude/skills-update-report.md`. The agent then summarizes it, reads every change to a skill's instructions, and (if you agree) reviews held-back code statically before applying it.

## Why an allowlist

Instead of guessing which file types are dangerous, only known-inert files (`.md`, `.txt`, images, fonts, `.csv`, `.pdf`, plain `.json`/`.yaml`) count as safe. Anything else (a new `.py`, `.go`, `.wasm`, a file with no extension, an executable bit, a symlink, a `hooks.json`) holds the update back.

## Run it directly

```bash
python scripts/safe_update.py            # update safely
python scripts/safe_update.py --dry-run  # back up and compare only, change nothing
python -m unittest discover -s tests -v  # run the tests
```

Requirements: Python 3.8+ (standard library only) and Node.js for `npx`. Works on Windows (including skill folders linked with junctions), macOS and Linux.

| Variable | Default |
|---|---|
| `SKILLS_ROOTS` | `~/.claude/skills`, `~/.agents/skills`, `~/.codex/skills` (separated by `os.pathsep`) |
| `SKILLS_REPORT` | `~/.claude/skills-update-report.md` |
| `SKILLS_BACKUPS` | `~/.claude/skills-backups` |
| `SKILLS_KEEP_BACKUPS` | `3` |
| `SKILLS_CLI_VERSION` | `1.10.0` (pinned on purpose) |
| `SKILLS_LOCKS` | `~/.agents/.skill-lock.json`: rolled-back skills get their old lock entry back, so a later `npx skills update <name>` really installs the reviewed version |

## Limits

- `npx` runs the skills CLI before the comparison, which is why its version is pinned.
- It stops code arriving through updates. It does not rate the quality of instructions you already have; changed instructions are shown as diffs for you or your agent to read.

## En español

Actualiza las skills de tus agentes de IA sin dejar entrar código sin revisar: mantiene los cambios de solo texto, deshace las actualizaciones que traen código y te deja un informe. Instálala con `npx skills add leospano025-oss/safe-skill-updater` y pide a tu agente *"actualiza mis skills de forma segura"*.

## License

MIT © 2026 Leonardo Spano
