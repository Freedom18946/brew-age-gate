#!/usr/bin/python3
"""Fixture-only Homebrew stand-in. Never installs or updates real packages."""
import copy
import json
import os
from pathlib import Path
import sys

fixture = json.loads(Path(os.environ["BREW_GATE_FIXTURE"]).read_text())
args = sys.argv[1:]
with Path(os.environ["BREW_GATE_LOG"]).open("a") as handle:
    handle.write(json.dumps({"args": args, "auto_update": os.environ.get("HOMEBREW_NO_AUTO_UPDATE"),
                            "dependents": os.environ.get("HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK"),
                            "tokens": any(k in os.environ for k in ("GH_TOKEN", "GITHUB_TOKEN")),
                            "marker": os.environ.get("BREW_GATE_MARKER")}) + "\n")
command = next((arg for arg in args if not arg.startswith("-")), "--version")
tail = args[args.index(command) + 1:] if command in args else []
formulae = copy.deepcopy(fixture.get("formulae", []))
casks = copy.deepcopy(fixture.get("casks", []))
if command == "info":
    if "--installed" in tail:
        formulae = [item for item in formulae if item.get("installed")]
        casks = [item for item in casks if item.get("installed")]
    else:
        names = [arg for arg in tail if not arg.startswith("-")]
        def matches(item):
            aliases = [item.get("name"), item.get("full_name"), item.get("token"), item.get("full_token")]
            aliases += item.get("aliases", [])
            return any(name in aliases or name.rsplit("/", 1)[-1] in aliases for name in names)
        formulae = [item for item in formulae if matches(item)]
        casks = [item for item in casks if matches(item)]
        if "--formula" in tail:
            casks = []
        if "--cask" in tail:
            formulae = []
    if not formulae and not casks and "--installed" not in tail:
        print("fixture package not found", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"formulae": formulae, "casks": casks}))
elif command == "outdated":
    formulae = [{"name": item["name"]} for item in formulae if item.get("outdated")]
    casks = [{"token": item["token"]} for item in casks if item.get("outdated")]
    print(json.dumps({"formulae": formulae, "casks": casks}))
elif command in ("link", "unlink"):
    root = Path(__file__).resolve().parents[1]
    short = tail[-1].split("/")[-1]
    link = root / "var/homebrew/linked" / short
    if command == "unlink":
        link.unlink(missing_ok=True)
    elif not fixture.get("skip_link"):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(os.path.relpath((root / "opt" / short).resolve(), link.parent))
elif command in ("install", "upgrade", "reinstall", "instal"):
    status = fixture.get("execute_status", 0)
    if status or "-n" in tail or "--dry-run" in tail or fixture.get("no_write"):
        sys.exit(status)
    root = Path(__file__).resolve().parents[1]
    for item in formulae + casks:
        is_cask = "token" in item
        if ("--formula" in tail and is_cask) or ("--cask" in tail and not is_cask):
            continue
        short = item.get("token") or item["name"]
        names = [short, item.get("full_name"), item.get("full_token"), *item.get("aliases", [])]
        if not any(name in tail for name in names):
            continue
        version = item["version"] if is_cask else item["versions"]["stable"]
        if item.get("revision"):
            version += "_" + str(item["revision"])
        version = fixture.get("write_version", version)
        rack = root / ("Caskroom" if is_cask else "Cellar") / short
        keg = rack / version
        keg.mkdir(parents=True, exist_ok=True)
        metadata = rack / ".metadata" if is_cask else keg
        metadata.mkdir(exist_ok=True)
        source = {"version": version, "tap": fixture.get("write_tap", item["tap"]), "spec": "stable"}
        (metadata / "INSTALL_RECEIPT.json").write_text(json.dumps({"source": source, "aliases": item.get("aliases", [])}))
        if not is_cask:
            for sub in ["opt", "var/homebrew/linked"]:
                if sub != "opt" and (item.get("keg_only") or "--skip-link" in tail):
                    continue
                link = root / sub / short
                link.parent.mkdir(parents=True, exist_ok=True)
                link.unlink(missing_ok=True)
                link.symlink_to(os.path.relpath(keg, link.parent))
elif command == "update":
    status = fixture.get("update_status", 0)
    if not status:
        api = Path(os.environ["HOMEBREW_CACHE"]) / "api"
        api.mkdir(parents=True, exist_ok=True)
        (api / "formula.jws.json").write_text(json.dumps(fixture))
    sys.exit(status)
elif command == "linkage":
    sys.exit(fixture.get("linkage_status", 0))
elif command == "--version":
    print("fixture Homebrew")
else:
    sys.exit(fixture.get("execute_status", 0))
