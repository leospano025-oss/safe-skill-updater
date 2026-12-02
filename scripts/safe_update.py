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
import argparse, datetime, difflib, hashlib, os, shutil, stat, subprocess, sys, traceback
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
    }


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
                    reason = ", ".join(active[:5]) + (" + allowed-tools/hooks" if fm else "")
                    sections["rolled_back"].append(f"{name}: {reason}")
                else:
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
                    sections["removed"].append(f"{name}: {', '.join(active[:5])} (saved in `{dest}`)")
                else:
                    sections["new"].append(f"{name} (text only: read its instructions)")
    except Exception as e:  # the report is written anyway
        sections["errors"].append(f"{e}\n```\n{traceback.format_exc()[-1500:]}\n```")
    finally:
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
