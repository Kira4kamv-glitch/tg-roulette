#!/usr/bin/env python3
"""Syncs the bot's SQLite DB to a private GitHub repo so state survives runs.
Usage: python3 save_state.py        (one save)
       python3 save_state.py loop   (save every SAVE_INTERVAL seconds)
Env: STATE_PAT (token with repo scope), STATE_REPO=owner/repo, STATE_DIR, SAVE_INTERVAL
"""
import os, shutil, subprocess, time, sys

DB         = os.path.expanduser("~/.config/tg-roulette/bot.db")
STATE_DIR  = os.environ.get("STATE_DIR", "/tmp/tg-state")
PAT        = os.environ.get("STATE_PAT", "")
STATE_REPO = os.environ.get("STATE_REPO", "Kira4kamv-glitch/tg-roulette-state")
URL        = f"https://x-access-token:{PAT}@github.com/{STATE_REPO}.git"

def sh(c): return subprocess.run(c, shell=True, capture_output=True, text=True)

def ensure_clone():
    if not os.path.isdir(os.path.join(STATE_DIR, ".git")):
        shutil.rmtree(STATE_DIR, ignore_errors=True)
        r = sh(f"git clone {URL} {STATE_DIR}")
        if r.returncode != 0:
            # empty/new repo — initialise
            os.makedirs(STATE_DIR, exist_ok=True)
            sh(f"cd {STATE_DIR} && git init -q && git remote add origin {URL}")

def save_once():
    if not os.path.exists(DB): return
    ensure_clone()
    shutil.copyfile(DB, os.path.join(STATE_DIR, "bot.db"))
    sh(f"cd {STATE_DIR} && git add -A && git -c user.email=bot@local -c user.name=bot commit -m state >/dev/null 2>&1")
    sh(f"cd {STATE_DIR} && git pull --rebase --autostash >/dev/null 2>&1")
    r = sh(f"cd {STATE_DIR} && git push origin HEAD:main 2>&1")
    if r.returncode == 0:
        print("state pushed")
    else:
        print("state push failed:", r.stdout[-300:], r.stderr[-300:])

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "loop":
        iv = int(os.environ.get("SAVE_INTERVAL", "90"))
        while True:
            try: save_once()
            except Exception as e: print("save err", e)
            time.sleep(iv)
    else:
        save_once()
