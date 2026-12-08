"""Safely update installed agent skills (Claude Code, Codex, any `npx skills` agent).

1. Back up every real skill folder (keeps the last N backups).
2. Run a pinned `npx skills@<version> update -g -y` (skills.sh security audit stays on).
3. Compare each skill with its backup:
   - only inert files changed (md, txt, images...) -> keep. If SKILL.md instructions
     changed, the diff goes in the report for review.
   - active content (any file outside the inert allowlist, executables, links,
     hook/settings/MCP config, new `allowed-tools` / `hooks` in SKILL.md)
     -> restore the previous version, list it as pending review.
   - new skills with active content -> remove them (a copy stays in the backup).
   - skills deleted upstream -> restore them.
4. Always write the report, even if something fails.

Known limit: `npx` runs the skills CLI before the comparison, so its version is pinned.
Requires Python 3.8+ and Node.js (npx). Standard library only.
"""
import argparse, datetime, difflib, hashlib, json, os, shutil, stat, subprocess, sys, tempfile, traceback
from pathlib import Path

HOME = Path.home()
INERT = {".md", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".csv", ".pdf",
         ".json", ".yaml", ".yml", ".woff", ".woff2", ".ttf", ".otf"}
ACTIVE_NAMES = ("hook", "settings", "mcp", "plugin")  # json/yaml named like this = active config


def config():
    roots = [Path(p) for p in os.environ.get("SKILLS_ROOTS", "").split(os.pathsep) if p]
    if not roots:
        roots = [HOME / ".claude" / "skills", HOME / ".agents" / "skills", HOME / ".codex" / "skills"]
    return {
        "roots": roots,
        "report": Path(os.environ.get("SKILLS_REPORT", HOME / ".claude" / "skills-update-report.md")),
        "backups": Path(os.environ.get("SKILLS_BACKUPS", HOME / ".claude" / "skills-backups")),
        "cli": "skills@" + os.environ.get("SKILLS_CLI_VERSION", "1.10.0"),
        "keep": max(1, int(os.environ.get("SKILLS_KEEP_BACKUPS", "3"))),
        "locks": [Path(p) for p in os.environ.get("SKILLS_LOCKS", "").split(os.pathsep) if p]
                 or [HOME / ".agents" / ".skill-lock.json"],
    }


def read_lock(path: Path):
    """The parsed lock file; an empty lock if it does not exist; raises ValueError if it is not valid."""
    if not path.exists():
        return {"skills": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not (isinstance(data, dict) and isinstance(data.get("skills"), dict)):
        raise ValueError(f"{path} is not a skills lock file")
    return data


def sync_locks(locks_before: dict, reverted, kept):
    """Make the lock files match what is really on disk after a rollback.

    The CLI records the new version in the lock even when we restore the old files,
    so a later `npx skills update <name>` would think the skill is current and do nothing.
    Every reverted skill (rolled back, restored or removed) gets its old entry back, or loses
    it if it had none. A name kept updated in another root is left alone.
    """
    errors = []
    for path, old in locks_before.items():
        try:
            if not path.exists():
                continue
            now = read_lock(path)
            changed = False
            for name in set(reverted) - set(kept):
                entry = old["skills"].get(name)
                if entry is None and name in now["skills"]:
                    del now["skills"][name]
                    changed = True
                elif entry is not None and now["skills"].get(name) != entry:
                    now["skills"][name] = entry
                    changed = True
            if changed:
                fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(json.dumps(now, indent=2, ensure_ascii=False) + "\n")
                os.replace(tmp, path)
        except (OSError, ValueError) as e:
            errors.append(f"lock {path} not synced: {e}")
    return errors


def is_link(p: Path) -> bool:
    """Symlink or Windows junction (works on Python < 3.12)."""
    if p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()):
        return True
    return os.path.realpath(p) != os.path.join(os.path.realpath(p.parent), p.name)


def real_skills(root: Path) -> dict:
    """Real skill folders. Linked ones point to another root and are checked there."""
    if not root.is_dir():
        return {}
    return {s.name: s for s in sorted(root.iterdir()) if s.is_dir() and not is_link(s)}


def fingerprints(folder: Path) -> dict:
    """{relative path: fingerprint}. Links and executables are marked in the fingerprint."""
    out = {}
    for f in folder.rglob("*"):
        rel = str(f.relative_to(folder)).replace("\\", "/")
        if is_link(f):
            out[rel] = "LINK->" + os.readlink(f) if f.is_symlink() else "LINK"
        elif f.is_file():
            executable = os.name != "nt" and bool(f.stat().st_mode & stat.S_IXUSR)
            out[rel] = ("X:" if executable else "") + hashlib.sha1(f.read_bytes()).hexdigest()
    return out


def is_active(rel: str, fingerprint) -> bool:
    """True if the file can run or change the agent's configuration."""
    p = Path(rel)
    if fingerprint and (fingerprint.startswith("LINK") or fingerprint.startswith("X:")):
        return True
    suffix = p.suffix.lower()
    if suffix not in INERT:
        return True
    return suffix in {".json", ".yaml", ".yml"} and any(n in p.name.lower() for n in ACTIVE_NAMES)


def active_frontmatter(skill_md: Path) -> str:
    """The `allowed-tools` and `hooks` lines of the SKILL.md frontmatter (with indented children)."""
    if not skill_md.is_file():
        return ""
    lines = skill_md.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    out, inside = [], False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line and not line[0].isspace():
            inside = line.split(":")[0].strip().lower() in ("allowed-tools", "hooks")
        if inside:
            out.append(line)
    return "\n".join(out)


def diff(old: Path, new: Path, limit=40) -> str:
    a = old.read_text(encoding="utf-8", errors="replace").splitlines() if old.is_file() else []
    b = new.read_text(encoding="utf-8", errors="replace").splitlines() if new.is_file() else []
    d = list(difflib.unified_diff(a, b, "before", "after", lineterm="", n=1))
    return "\n".join(d[:limit] + (["... (truncated)"] if len(d) > limit else []))


def remove(p: Path):
    """Delete a skill without following links (a junction/symlink is removed, not its target)."""
    if is_link(p):
        try:
            os.unlink(p)
        except OSError:
            os.rmdir(p)  # directory junctions and symlinks on Windows
    elif p.is_dir():
        shutil.rmtree(p)
    elif p.exists():
        os.unlink(p)


def restore(target: Path, source: Path):
    remove(target)
    shutil.copytree(source, target, symlinks=True)


def run_update(cli: str):
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    if not npx:
        raise RuntimeError("npx not found (install Node.js)")
    r = subprocess.run([npx, "-y", cli, "update", "-g", "-y"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=900)
    return r.returncode, (r.stdout + r.stderr)[-3000:]


def main(argv=None, update=run_update) -> int:
    ap = argparse.ArgumentParser(description="Safely update installed agent skills.")
    ap.add_argument("--dry-run", action="store_true",
                    help="back up and compare against the current state; never update or change skills")
    args = ap.parse_args(argv)
    cfg = config()
    now = datetime.datetime.now()
    backup = cfg["backups"] / now.strftime("%Y%m%d-%H%M%S-%f")
    sections = {k: [] for k in ("updated", "instructions", "rolled_back", "new", "removed", "restored", "errors")}
    output, code = "", 0
    locks_before, reverted, kept = {}, [], []
    try:
        # 1. Verified backup
        before = {}
        for i, root in enumerate(cfg["roots"]):
            before[root] = {}
            for name, skill in real_skills(root).items():
                dest = backup / f"{i}_{root.parent.name}" / name
                shutil.copytree(skill, dest, symlinks=True)
                fp = fingerprints(skill)
                if fingerprints(dest) != fp:
                    raise RuntimeError(f"backup of {name} does not match; nothing was updated")
                before[root][name] = (dest, fp)
        for j, lock in enumerate(cfg["locks"]):
            locks_before[lock] = read_lock(lock)  # an invalid lock stops the run before updating
            if lock.exists():
                (backup / "locks").mkdir(parents=True, exist_ok=True)
                shutil.copy2(lock, backup / "locks" / f"{j}_{lock.name}")

        # 2. Update with a pinned CLI
        if args.dry_run:
            output = "(dry run: update skipped)"
        else:
            code, output = update(cfg["cli"])

        # 3. Compare
        for i, root in enumerate(cfg["roots"]):
            now_skills = real_skills(root)
            for name, (saved, old) in before[root].items():
                if name not in now_skills:
                    if not args.dry_run:
                        restore(root / name, saved)
                    reverted.append(name)
                    sections["restored"].append(name)
                    continue
                skill = now_skills[name]
                new = fingerprints(skill)
                if new == old:
                    continue
                changed = sorted(k for k in set(new) | set(old) if new.get(k) != old.get(k))
                active = [k for k in changed if is_active(k, new.get(k) or old.get(k))]
                fm = active_frontmatter(skill / "SKILL.md") != active_frontmatter(saved / "SKILL.md")
                if active or fm:
                    if not args.dry_run:
                        restore(skill, saved)
                    reverted.append(name)
                    reason = ", ".join(active[:5]) + (" + allowed-tools/hooks" if fm else "")
                    sections["rolled_back"].append(f"{name}: {reason}")
                else:
                    kept.append(name)
                    sections["updated"].append(f"{name} ({len(changed)} text files)")
                    if "SKILL.md" in changed:
                        sections["instructions"].append(
                            f"**{name}**\n```diff\n{diff(saved / 'SKILL.md', skill / 'SKILL.md')}\n```")
            for name, skill in now_skills.items():
                if name in before[root]:
                    continue
                fp = fingerprints(skill)
                active = [k for k, v in fp.items() if is_active(k, v)]
                if active or active_frontmatter(skill / "SKILL.md"):
                    dest = backup / "removed" / f"{i}_{name}"
                    shutil.copytree(skill, dest, symlinks=True)
                    if not args.dry_run:
                        remove(skill)
                    reverted.append(name)
                    sections["removed"].append(f"{name}: {', '.join(active[:5])} (saved in `{dest}`)")
                else:
                    kept.append(name)
                    sections["new"].append(f"{name} (text only: read its instructions)")
    except Exception as e:  # the report is written anyway
        sections["errors"].append(f"{e}\n```\n{traceback.format_exc()[-1500:]}\n```")
    finally:
        if not args.dry_run:  # also after an error, for the skills already reverted
            sections["errors"] += sync_locks(locks_before, reverted, kept)
        # 4. Backup retention and report
        if cfg["backups"].is_dir():
            for old_backup in sorted(p for p in cfg["backups"].iterdir() if p.is_dir())[:-cfg["keep"]]:
                shutil.rmtree(old_backup, ignore_errors=True)
        titles = {
            "errors": "Errors (check these before trusting the rest)",
            "rolled_back": "Pending review: brought code, active config or new permissions (previous version kept)",
            "removed": "New skills removed because they contain code",
            "restored": "Deleted upstream and restored",
            "instructions": "SKILL.md instructions changed (update kept, read the diff)",
            "new": "New text-only skills",
            "updated": "Updated (text only)",
        }
        mode = " (dry run)" if args.dry_run else ""
        lines = [f"# Skills update report{mode} - {now:%Y-%m-%d %H:%M}", "",
                 f"CLI: `{cfg['cli']}` - Backup: `{backup}`", ""]
        for key, title in titles.items():
            items = sections[key]
            body = items if key == "instructions" else [f"- {x}" for x in items]
            lines += [f"## {title}", *(body or ["- none"]), ""]
        lines += ["## CLI output", "```", output.strip(), "```", ""]
        cfg["report"].parent.mkdir(parents=True, exist_ok=True)
        cfg["report"].write_text("\n".join(lines), encoding="utf-8")
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
        print("\n".join(lines[:-4]))
        print(f"Report: {cfg['report']}")
    return 0 if code == 0 and not sections["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
