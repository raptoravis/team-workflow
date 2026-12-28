"""Select one independent cached bot set; new sets never overwrite existing sets."""

import re
import socket
from pathlib import Path, PureWindowsPath

from multica_api import load
from resources import save


def host_name():
    return socket.gethostname().split(".")[0].lower()


def default_set_id(args):
    mode = getattr(args, "mode", None)
    if mode == "admin" or (mode is None and getattr(args, "team", False)):
        return "admin"
    return "default"


def valid_set(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}",value):
        raise ValueError("Set ID must contain 1–48 letters, digits, hyphens or underscores")
    return value.lower()


def descriptor(home):
    file = home / "set.json"
    if file.is_symlink() or file.resolve()!=file:
        raise ValueError("Redirected installation-set descriptor")
    return load(file) if file.exists() else {}


def populated(home):
    return (home/"set.json").exists() or (home/"team.json").exists() or (home/"native.json").exists() or any(home.glob("local-node-*.json*"))


def family_name(meta, fallback):
    if meta.get("base_name"):
        return meta["base_name"]
    value=meta.get("base_dir",str(fallback))
    return PureWindowsPath(value).name if "\\" in value else Path(value).name


def select_set(args, repo, choose, interactive=False):
    requested = Path(args.state_dir or repo/".multica").absolute()
    if requested.resolve()!=requested:
        raise ValueError("Redirected set cache")
    meta = descriptor(requested)
    base_name=family_name(meta,requested)
    base=requested.parent/base_name
    if base.resolve()!=base or base.parent!=requested.parent or not (requested==base or requested.name.startswith(base.name+"--")):
        raise ValueError("Installation-set base directory is outside the selected cache family")
    explicit = getattr(args,"set_id",None)
    new = getattr(args,"new_set",False)
    cleanup = args.mode=="cleanup"
    if cleanup and new:
        raise ValueError("cleanup cannot create a new bot set")
    if requested!=base and not new and not explicit:
        explicit = meta.get("set_id") or requested.name[len(base.name)+2:]
    rows=[]
    for home in [base,*sorted(base.parent.glob(base.name+"--*"))]:
        if not home.is_dir() or home.is_symlink() or home.resolve()!=home or not populated(home):
            continue
        d=descriptor(home)
        if d and family_name(d,home)!=base.name:
            continue
        if home == base:
            id_ = d.get("set_id", "default")
            valid_dir_id = id_ in ("default", "admin")
        else:
            expected = home.name[len(base.name) + 2:]
            id_ = d.get("set_id", expected)
            valid_dir_id = id_ == expected
        if not valid_dir_id or any(r["id"]==id_ for r in rows):
            raise ValueError("Cached set ID does not match its directory; preserve it for inspection")
        manifests=list(home.glob("local-node-*.json"))
        settings=load(manifests[0]) if manifests else (load(home/"native.json") if (home/"native.json").exists() else {})
        label=f"{id_} · {settings.get('member','')} · {settings.get('machine',d.get('hostname',''))}"
        rows.append(dict(id=id_,name=label,home=str(home)))
    implicit_first = False
    if new:
        if explicit:
            id_=valid_set(explicit)
        else:
            seed_source = (getattr(args,"machine",None) or host_name()).lower()
            seed=valid_set(re.sub(r"[^a-z0-9_-]+","-",seed_source)[:36].strip("-_") or "set")
            id_=seed
            counter=2
            while any(r["id"]==id_ for r in rows) or (base.parent/(base.name+"--"+id_)).exists():
                id_ = f"{seed}-{counter}"
                counter += 1
        existing_match = next((r for r in rows if r["id"] == id_), None)
        if existing_match:
            home = Path(existing_match["home"])
        elif id_ in ("default", "admin") and not populated(base) and not (base.parent/(base.name+"--"+id_)).exists():
            home = base
        else:
            home = base.parent/(base.name+"--"+id_)
        if home.exists() and populated(home):
            d=descriptor(home)
            if not d or d.get("set_id")!=id_ or d.get("hostname")!=host_name():
                raise ValueError("The requested set already belongs to another/legacy installation; choose a new --set ID")
            args.reuse=True
            print("沿用已创建的指定套件并核对身份",id_)
        elif home.exists() and any(home.iterdir()):
            raise ValueError("New set cache directory is not empty")
        args.new_set=True
        if rows and not populated(home):
            summaries=[]
            for row in rows:
                parent=Path(row["home"])
                files=list(parent.glob("local-node-*.json"))
                source=files[0] if files else (parent/"team.json" if (parent/"team.json").exists() else parent/"native.json")
                if source.exists():
                    summaries.append(load(source))
            if summaries and len({(d.get("workspace"),d.get("project"),d.get("repository")) for d in summaries})==1:
                defaults = summaries[0]
                args.set_defaults = defaults
                for field in ("workspace","project","branch","profile","tech_lead"):
                    if not getattr(args, field, None) and defaults.get(field):
                        setattr(args, field, defaults[field])
    elif explicit:
        id_=valid_set(explicit)
        match=next((r for r in rows if r["id"]==id_),None)
        if not match:
            if cleanup and not rows:
                suffixed = base.parent/(base.name+"--"+id_)
                home = base if id_ in ("default", "admin") and not suffixed.exists() else suffixed
            else:
                raise ValueError("Unknown cached bot set; use --new-set to create it")
        else:
            home=Path(match["home"])
    elif not rows:
        id_,home=default_set_id(args),base
        implicit_first = True
    elif cleanup or getattr(args,"reuse",False):
        selected=choose("set","缓存套件",rows,"name",interactive=interactive)
        id_,home=selected["id"],Path(selected["home"])
    else:
        choices=[dict(id=r["id"],name="沿用 "+r["name"]) for r in rows]
        choices.append(dict(id="__new__",name="创建新的一套（保留现有套件与 bot；--new-set）"))
        selected=choose("set","沿用现有套件或新建",choices,"name",interactive=interactive)
        if selected["id"]=="__new__":
            args.new_set=True
            return select_set(args,repo,choose,interactive)
        id_=selected["id"]
        home=Path(next(r["home"] for r in rows if r["id"]==id_))
    args.set_id = id_
    args.set_base = str(base)
    args.state_dir = str(home)
    args._implicit_first_set = implicit_first
    stored=descriptor(home)
    if getattr(args,"apply",False) and stored.get("hostname") and stored["hostname"]!=host_name():
        raise ValueError("Cached set belongs to another computer; use --new-set with another --set ID")
    if not args.new_set and populated(home):
        args.reuse = True
    deferred = bool(implicit_first and getattr(args, "mode", None) is None and not getattr(args, "team", False))
    args._deferred_set_print = deferred
    if not deferred:
        print("配置套件",id_,"·",home)
    return home


def sync_first_set_id(args, home):
    if not getattr(args, "_implicit_first_set", False) or populated(home):
        return False
    desired = default_set_id(args)
    changed = getattr(args, "set_id", None) != desired
    args.set_id = desired
    if changed or getattr(args, "_deferred_set_print", False):
        args._deferred_set_print = False
        print("配置套件", desired, "·", home)
    return changed


def begin_set(home,args,config,owner):
    data=descriptor(home)
    for key in ("workspace","project","repo_dir","owner"):
        expected=owner if key=="owner" else str(config[key])
        if data and data.get(key)!=expected:
            raise ValueError("Installation-set identity changed")
    if data and data.get("hostname")!=host_name():
        raise ValueError("This set belongs to another computer; create a new set instead of rebinding it")
    ignore=home/".gitignore"
    if ignore.is_symlink() or ignore.resolve()!=ignore:
        raise ValueError("Redirected set ignore file")
    current=ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    if "set.json" not in current.splitlines():
        with ignore.open("a",encoding="utf-8") as stream:
            stream.write(("\n" if current and not current.endswith("\n") else "")+"set.json\n")
    if not data:
        data=dict(set_id=args.set_id,base_dir=args.set_base,base_name=Path(args.set_base).name,hostname=host_name(),owner=owner,
                  workspace=config["workspace"],project=config["project"],repo_dir=str(config["repo_dir"]),provisioning=True)
        for field in ("branch","profile","tech_lead","member","machine","postfix","node_postfix","installation_mode"):
            if field in config:
                data[field] = config[field]
        save(home/"set.json",data)


def complete_set(home, installation_mode=None, *, project_rsi=None):
    data=descriptor(home)
    if data:
        data["provisioning"]=False
        if installation_mode is not None:
            data["installation_mode"]=installation_mode
        if installation_mode == "admin" and project_rsi is not None:
            data["project_rsi_enabled"] = project_rsi
        save(home/"set.json",data)
