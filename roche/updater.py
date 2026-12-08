"""Updates of Roche itself: look for new commits on the checkout's
upstream branch, tell the owners (Discord DM) and Muse (a hook alert)
once per new version, and apply one only when a person says so.

Applying is ``git pull --ff-only``, ``bin/install.sh`` and a daemon
restart. It refuses a checkout with local changes to tracked files or a
branch that cannot fast-forward: those need a person.

State (``$ROCHE_HOME/update.json``): last_check, the pending update
(commit, version, subjects) and what was already told about it.
"""

import json
import os
import re
import subprocess
import sys
import time

from roche import __version__, config

GIT_TIMEOUT = 60
MAX_SUBJECTS = 8


class UpdateError(Exception):
    pass


def state_path():
    return config.home() / "update.json"


def read_state() -> dict:
    try:
        st = json.loads(state_path().read_text())
        return st if isinstance(st, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def write_state(**fields) -> dict:
    config.ensure_home()
    st = read_state()
    st.update(fields)
    config.atomic_write(state_path(), json.dumps(st, ensure_ascii=False))
    return st


# -- git ----------------------------------------------------------------------
def git(*args: str, timeout: float = GIT_TIMEOUT) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        res = subprocess.run(["git", "-C", str(config.PACKAGE_DIR), *args], env=env,
                             capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise UpdateError("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise UpdateError(f"git {args[0]} took longer than {timeout:.0f} s") from None
    if res.returncode != 0:
        raise UpdateError(f"git {args[0]} failed: {(res.stderr or res.stdout).strip()[:300]}")
    return res.stdout.strip()


def upstream() -> str:
    try:
        return git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    except UpdateError:
        raise UpdateError("this checkout has no upstream branch to update from") from None


def local_changes() -> list[str]:
    out = git("status", "--porcelain", "--untracked-files=no")
    return [line[3:] for line in out.splitlines() if line.strip()]


def check(now: float | None = None) -> dict:
    """Fetch the upstream branch; record and return what is new."""
    now = time.time() if now is None else now
    up = upstream()
    remote, _, branch = up.partition("/")
    git("fetch", "--quiet", remote, branch)
    head, target = git("rev-parse", "HEAD"), git("rev-parse", up)
    behind = int(git("rev-list", "--count", f"HEAD..{up}") or 0)
    result = {"current": __version__, "head": head[:12], "upstream": up, "behind": behind}
    if behind:
        subjects = git("log", "--format=%s", f"-{MAX_SUBJECTS}", f"HEAD..{up}").splitlines()
        try:
            init = git("show", f"{up}:roche/__init__.py")
            m = re.search(r'__version__\s*=\s*"([^"]+)"', init)
            version = m[1] if m else target[:12]
        except UpdateError:
            version = target[:12]
        result.update(commit=target, version=version, subjects=subjects)
        write_state(last_check=now, pending={k: result[k] for k in
                                             ("commit", "version", "subjects", "behind")})
    else:
        write_state(last_check=now, pending=None)
    return result


def pending() -> dict | None:
    return read_state().get("pending") or None


def due(cfg, now: float | None = None) -> bool:
    if not cfg["update_check"]:
        return False
    now = time.time() if now is None else now
    return now - float(read_state().get("last_check") or 0) >= cfg["update_check_minutes"] * 60


def start_background_check() -> None:
    """Run ``roche update --check --notify`` detached, so the hook never
    waits for the network. Marks the check as started at once."""
    from roche import daemon

    write_state(last_check=time.time())
    daemon.spawn_cli("update", "--check", "--notify")


# -- telling people ------------------------------------------------------------
def summary(p: dict) -> str:
    lines = [f"Roche の新しい版があります: {__version__} → {p['version']}"
             f"（{p['behind']} 件の変更）"]
    lines += [f"・{s}" for s in p["subjects"]]
    if p["behind"] > len(p["subjects"]):
        lines.append(f"・ほか {p['behind'] - len(p['subjects'])} 件")
    return "\n".join(lines)


def dm_text(p: dict) -> str:
    return (summary(p) + "\n\n更新するなら、この DM に「更新して」と返信してください。"
            "Muse に頼んでも更新できます。")


def dm_embed(p: dict) -> dict:
    from roche import embeds

    changes = "\n".join(f"・{s}" for s in p["subjects"])
    if p["behind"] > len(p["subjects"]):
        changes += f"\n・ほか {p['behind'] - len(p['subjects'])} 件"
    return embeds.make("🆕 Roche の新しい版があります", changes or None, fields=[
        embeds.field("版", f"{__version__} → **{p['version']}**"),
        embeds.field("変更", f"{p['behind']} 件")],
        color="info",
        footer="更新するなら、この DM に「更新して」と返信してください（Muse に頼んでも更新できます）")


def notify_owners(cfg, client) -> list[str]:
    """DM each owner about the pending update, once per commit."""
    p = pending()
    st = read_state()
    if not p or cfg["update_notify"] not in ("dm", "both") or st.get("dm_told") == p["commit"]:
        return []
    from roche import embeds, rest
    from roche.store import Store

    told = []
    for uid in cfg["owner_ids"]:
        try:
            ch = client.post("/users/@me/channels", {"recipient_id": uid})
            embeds.send(client, ch["id"], dm_embed(p))
            with Store().transaction() as tx:
                tx.state["dm_channels"].setdefault(str(ch["id"]), {"user_id": str(uid),
                                                                   "name": ""})
            told.append(uid)
        except rest.DiscordError:
            continue
    if told:
        write_state(dm_told=p["commit"])
    return told


def muse_alert(cfg, *, dry: bool = False) -> str | None:
    """The alert that tells Muse, once per commit."""
    p = pending()
    if not p or cfg["update_notify"] not in ("muse", "both"):
        return None
    if read_state().get("muse_told") == p["commit"]:
        return None
    if not dry:
        write_state(muse_told=p["commit"])
    return (summary(p) + "\nTell the user about this update in your report and ask whether "
            "to update. Do not update on your own. If they say yes, run "
            "`roche update --apply`.")


# -- applying ------------------------------------------------------------------
def apply() -> dict:
    """Fast-forward, reinstall, restart. Raises UpdateError when a person
    has to step in."""
    changes = local_changes()
    if changes:
        raise UpdateError("the checkout has local changes (" + ", ".join(changes[:5])
                          + "): update it by hand with git")
    before = git("rev-parse", "HEAD")
    up = upstream()
    remote, _, branch = up.partition("/")
    git("pull", "--ff-only", "--quiet", remote, branch, timeout=120)
    after = git("rev-parse", "HEAD")
    res = subprocess.run(["bash", str(config.PACKAGE_DIR / "bin" / "install.sh")],
                         capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise UpdateError("bin/install.sh failed after the pull: "
                          + (res.stderr or res.stdout).strip()[-400:])
    write_state(pending=None, applied_at=time.time(), applied=after)
    return {"from": before[:12], "to": after[:12],
            "changes": int(git("rev-list", "--count", f"{before}..{after}") or 0)}
