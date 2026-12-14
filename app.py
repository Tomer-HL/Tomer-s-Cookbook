"""
app.py — Flask UI for "Tomer's Israeli Cookbook" with edit support
            + automatic git push to GitHub after each save.
            + password-protected login for remote hosting.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path

from flask import (Flask, abort, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

import generate_recipe   # noqa: E402
import generate_index    # noqa: E402
import recipe_import     # noqa: E402

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
IS_REMOTE = bool(os.environ.get("RENDER") or os.environ.get("RAILWAY_ENVIRONMENT"))

# Never fall back to a publicly known signing key on a hosted server: without SECRET_KEY
# use a random per-process key instead (sessions simply reset when the server restarts).
_secret = os.environ.get("SECRET_KEY")
if not _secret:
    _secret = secrets.token_hex(32) if IS_REMOTE else "dev-secret-change-me"
    if IS_REMOTE:
        print("[WARN] SECRET_KEY is not set; using a temporary random key.")
app.secret_key = _secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",     # blocks cross-site form posts from carrying the login
    SESSION_COOKIE_SECURE=IS_REMOTE,   # HTTPS only when hosted
)

# ============================================================
#  Password protection
# ============================================================
EDIT_PASSWORD = os.environ.get("EDIT_PASSWORD", "")


def login_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not EDIT_PASSWORD:
            # No password configured: fine for local use, but a hosted editor can push to
            # GitHub, so it must never be left open.
            if IS_REMOTE:
                abort(503, description="Editor is disabled: set EDIT_PASSWORD on the server.")
            return f(*args, **kwargs)
        if not session.get("logged_in"):
            return redirect(url_for("login_view", next=request.path))
        return f(*args, **kwargs)
    return decorated


# --- login throttling: MAX_ATTEMPTS failed logins per client within WINDOW seconds ---
MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "10"))
WINDOW = int(os.environ.get("LOGIN_WINDOW", "600"))
_failed: dict[str, list[float]] = {}


def _client_key() -> str:
    # Behind Render's proxy the last X-Forwarded-For entry is the one the proxy added.
    if IS_REMOTE:
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd:
            return fwd.split(",")[-1].strip()
    return request.remote_addr or "unknown"


def _throttled(key: str) -> bool:
    now = time.time()
    recent = [t for t in _failed.get(key, []) if now - t < WINDOW]
    _failed[key] = recent
    return len(recent) >= MAX_ATTEMPTS


def _safe_next(target: str | None) -> str:
    """Only allow same-site relative paths after login (no open redirect)."""
    fallback = url_for("form_view")
    if not target:
        return fallback
    # Browsers/werkzeug drop tabs, newlines and treat backslashes as slashes, so reject them.
    if any(ord(c) < 32 or c in "\\\x7f" for c in target):
        return fallback
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return fallback
    return target


@app.route("/login", methods=["GET", "POST"])
def login_view():
    error = None
    if request.method == "POST":
        key = _client_key()
        if _throttled(key):
            return render_template("login.html", error="Too many attempts. Try again in a few minutes."), 429
        supplied = request.form.get("password", "")
        if EDIT_PASSWORD and hmac.compare_digest(supplied.encode(), EDIT_PASSWORD.encode()):
            _failed.pop(key, None)
            session["logged_in"] = True
            return redirect(_safe_next(request.args.get("next")))
        _failed.setdefault(key, []).append(time.time())
        error = "Wrong password."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout_view():
    session.clear()
    return redirect(url_for("login_view"))

COOKBOOK_DIR  = PROJECT_ROOT / "cookbook"
META_FILENAME = "_meta.json"

LEVELS_EN = ["Easy", "Medium", "Hard"]
LEVELS_HE = ["קל", "בינוני", "מאתגר"]
CATEGORY_LABELS = {
    "entrees":  "Starters / ראשונות",
    "mains":    "Main Courses / עיקריות",
    "sides":    "Sides / תוספות",
    "bread":    "Bread & Pastry / לחמים ומאפים",
    "desserts": "Desserts / קינוחים",
}
POSITION_PRESETS = [
    "center center", "top center", "bottom center",
    "left center", "right center", "top left",
    "top right", "bottom left", "bottom right",
]
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
LANG_MODES = {"both", "en", "he"}

_LANG_SWITCH_RE = re.compile(
    r'<a class="lang-switch"[^>]*>.*?</a>', re.IGNORECASE | re.DOTALL,
)


def _sanitize_recipe_name(name: str) -> str:
    name = re.sub(r"\s+", "_", name.strip())
    return re.sub(r"[^A-Za-z0-9_\-]", "", name)


def _build_txt(*, title, description, ingredients, instructions,
               img_position, img_zoom, lang):
    is_he = lang == "he"
    L = {"desc": "תיאור" if is_he else "Description",
         "ing":  "מצרכים" if is_he else "Ingredients",
         "inst": "אופן ההכנה" if is_he else "Instructions"}
    return (f"{title.strip()}\n\n"
            f"Position: {img_position}\nZoom: {img_zoom}\n\n"
            f"{L['desc']}\n{description.strip()}\n\n"
            f"{L['ing']}\n{ingredients.strip()}\n\n"
            f"{L['inst']}\n{instructions.strip()}\n")


def _save_uploaded_image(file_storage, recipe_name):
    if not file_storage or not file_storage.filename:
        return None
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        return None
    if not _is_real_image(file_storage):
        return None
    target = PROJECT_ROOT / f"{recipe_name}{ext}"
    file_storage.save(str(target))
    return target


def _is_real_image(file_storage) -> bool:
    """The extension alone proves nothing: make sure the bytes really are an image."""
    try:
        from PIL import Image
        file_storage.stream.seek(0)
        with Image.open(file_storage.stream) as img:
            img.verify()
        return True
    except Exception:
        return False
    finally:
        try:
            file_storage.stream.seek(0)
        except Exception:
            pass


def _save_meta(out_dir, *, lang_mode, category, servings,
               time_en, time_he, level_en, level_he,
               img_position, img_zoom):
    meta = {"lang_mode": lang_mode, "category": category, "servings": servings,
            "time_en": time_en, "time_he": time_he,
            "level_en": level_en, "level_he": level_he,
            "img_position": img_position, "img_zoom": img_zoom}
    (out_dir / META_FILENAME).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def _parse_txt_for_edit(txt_path, lang):
    is_he = lang == "he"
    label_desc = "תיאור" if is_he else "Description"
    label_ing  = "מצרכים" if is_he else "Ingredients"
    label_inst = "אופן ההכנה" if is_he else "Instructions"
    labels = {label_desc, label_ing, label_inst}

    lines = txt_path.read_text(encoding="utf-8").split("\n")
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    title = lines[i].strip() if i < len(lines) else ""
    i += 1
    while i < len(lines) and not lines[i].strip():
        i += 1

    pos, zoom = "center center", "100%"
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("Position:"):
            pos = s.split(":", 1)[1].strip(); i += 1
        elif s.startswith("Zoom:"):
            zoom = s.split(":", 1)[1].strip(); i += 1
        elif not s:
            i += 1; break
        else:
            break

    sections = {label_desc: [], label_ing: [], label_inst: []}
    current = None
    while i < len(lines):
        line = lines[i]; s = line.strip()
        if s in labels:
            current = s
        elif current is not None:
            sections[current].append(line)
        i += 1

    def _join(ls):
        return "\n".join(ls).strip("\n").rstrip()

    return {"title": title,
            "description":  _join(sections[label_desc]),
            "ingredients":  _join(sections[label_ing]),
            "instructions": _join(sections[label_inst]),
            "img_position": pos, "img_zoom": zoom}


def _generate_single_language(*, lang, recipe_name, category,
                              title, description, ingredients, instructions,
                              time_text, level_text, servings,
                              img_position, img_zoom, image_storage):
    out_dir = COOKBOOK_DIR / category / recipe_name
    out_dir.mkdir(parents=True, exist_ok=True)

    txt_content = _build_txt(title=title, description=description,
                             ingredients=ingredients, instructions=instructions,
                             img_position=img_position, img_zoom=img_zoom, lang=lang)
    txt_path = out_dir / f"{recipe_name}_{lang}.txt"
    txt_path.write_text(txt_content, encoding="utf-8")

    title_p, ingredients_p, instructions_p, description_p, pos, zoom = (
        generate_recipe.parse_recipe_file(str(txt_path)))

    image_filename = None
    src_img = _save_uploaded_image(image_storage, recipe_name)
    if src_img:
        dst_img = out_dir / src_img.name
        generate_recipe.process_hero_image(src_img, dst_img, position=pos, zoom=zoom)
        image_filename = src_img.name
        if src_img.exists() and src_img.resolve() != dst_img.resolve():
            src_img.unlink()
    else:
        for ext in ALLOWED_IMAGE_EXTS:
            candidate = out_dir / f"{recipe_name}{ext}"
            if candidate.exists():
                # Rebuild with the current Position/Zoom from the kept original.
                generate_recipe.process_hero_image(candidate, candidate,
                                                   position=pos, zoom=zoom)
                image_filename = candidate.name; break

    html = generate_recipe.build_html(
        title_p, ingredients_p, instructions_p, description_p,
        lang=lang, time_text=time_text, level_text=level_text,
        servings=servings, hero_image=image_filename,
        img_position=pos, img_zoom=zoom, file_other="#")
    html = _LANG_SWITCH_RE.sub("", html)
    (out_dir / f"{recipe_name}_{lang}.html").write_text(html, encoding="utf-8")

    print_html = generate_recipe.build_print(
        title_p, ingredients_p, instructions_p, description_p, lang=lang)
    (out_dir / f"{recipe_name}_{lang}_print.html").write_text(print_html, encoding="utf-8")


def _existing_recipes():
    items = []
    if not COOKBOOK_DIR.exists():
        return items
    for cat in generate_index.CATEGORIES_ORDER:
        cat_dir = COOKBOOK_DIR / cat
        if not cat_dir.exists(): continue
        for recipe_dir in sorted(cat_dir.iterdir()):
            if not recipe_dir.is_dir(): continue
            html_en = recipe_dir / f"{recipe_dir.name}_en.html"
            html_he = recipe_dir / f"{recipe_dir.name}_he.html"
            if html_en.exists() or html_he.exists():
                items.append({
                    "name": recipe_dir.name, "category": cat,
                    "url_en": (f"/cookbook/{cat}/{recipe_dir.name}/{recipe_dir.name}_en.html"
                               if html_en.exists() else None),
                    "url_he": (f"/cookbook/{cat}/{recipe_dir.name}/{recipe_dir.name}_he.html"
                               if html_he.exists() else None),
                    "edit_url": f"/edit/{cat}/{recipe_dir.name}",
                })
    return items


# ============================================================
#  Save to GitHub after every save (via the GitHub REST API)
# ============================================================
# Render's disk is temporary, so GitHub is the permanent copy of the recipes.
# We commit straight through the GitHub API instead of running `git` on the
# server, so it doesn't depend on how Render checks out the repository.
GITHUB_API = "https://api.github.com"


class GitHubSyncError(Exception):
    """Raised when saving to GitHub fails. The message is shown to the user."""


def _git(*args, timeout=60):
    """Run a git command in the project directory (used only for the startup pull)."""
    return subprocess.run(
        ["git", *args], cwd=str(PROJECT_ROOT),
        capture_output=True, text=True, timeout=timeout,
    )


def _github_api(method: str, path: str, body: dict | None = None) -> dict:
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPO", "")
    req = urllib.request.Request(
        f"{GITHUB_API}/repos/{repo}{path}",
        method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "tomers-cookbook-editor",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(detail).get("message", detail)
        except ValueError:
            pass
        hint = ""
        if exc.code == 401:
            hint = " (the GITHUB_TOKEN on Render is wrong or expired)"
        elif exc.code in (403, 404):
            hint = (" (check that the token has access to this repo with "
                    "Contents: Read and write, and that GITHUB_REPO is correct)")
        raise GitHubSyncError(f"GitHub said {exc.code}: {detail}{hint}") from None
    except urllib.error.URLError as exc:
        raise GitHubSyncError(f"Could not reach GitHub: {exc.reason}") from None


def _blob_sha(data: bytes) -> str:
    """The SHA git would give this file's contents (to skip unchanged files)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def sync_to_github(targets: list[str], message: str) -> str:
    """Make GitHub match the local copies of `targets` in a single commit.

    `targets` are repo-relative folders or files. Folders are mirrored: files
    that no longer exist locally are deleted on GitHub too.
    Returns "pushed" or "unchanged". Raises GitHubSyncError on failure.
    """
    if not os.environ.get("GITHUB_TOKEN") or not os.environ.get("GITHUB_REPO"):
        raise GitHubSyncError("GITHUB_TOKEN or GITHUB_REPO is not set on the server.")
    branch = os.environ.get("GITHUB_BRANCH", "main")

    head_sha = _github_api("GET", f"/git/ref/heads/{branch}")["object"]["sha"]
    base_tree = _github_api("GET", f"/git/commits/{head_sha}")["tree"]["sha"]
    tree = _github_api("GET", f"/git/trees/{base_tree}?recursive=1")
    remote = {e["path"]: e["sha"] for e in tree.get("tree", []) if e["type"] == "blob"}

    local: dict[str, Path] = {}
    folder_prefixes: list[str] = []
    for rel in targets:
        path = PROJECT_ROOT / rel
        if rel.endswith("/") and not path.exists():
            folder_prefixes.append(rel)          # folder was removed → delete on GitHub
        elif path.is_dir():
            folder_prefixes.append(rel.rstrip("/") + "/")
            for f in path.rglob("*"):
                if f.is_file() and "Zone.Identifier" not in f.name:
                    local[f.relative_to(PROJECT_ROOT).as_posix()] = f
        elif path.is_file():
            local[rel] = path

    changes = []
    for repo_path, f in sorted(local.items()):
        data = f.read_bytes()
        if remote.get(repo_path) == _blob_sha(data):
            continue
        blob = _github_api("POST", "/git/blobs", {
            "content": base64.b64encode(data).decode("ascii"), "encoding": "base64"})
        changes.append({"path": repo_path, "mode": "100644", "type": "blob",
                        "sha": blob["sha"]})
    for repo_path in remote:
        if repo_path not in local and any(repo_path.startswith(p) for p in folder_prefixes):
            changes.append({"path": repo_path, "mode": "100644", "type": "blob", "sha": None})

    if not changes:
        return "unchanged"

    new_tree = _github_api("POST", "/git/trees", {"base_tree": base_tree, "tree": changes})
    commit_body = {"message": message, "tree": new_tree["sha"], "parents": [head_sha]}
    if os.environ.get("GIT_NAME") and os.environ.get("GIT_EMAIL"):
        commit_body["author"] = {"name": os.environ["GIT_NAME"],
                                 "email": os.environ["GIT_EMAIL"]}
    new_commit = _github_api("POST", "/git/commits", commit_body)
    _github_api("PATCH", f"/git/refs/heads/{branch}", {"sha": new_commit["sha"]})
    return "pushed"


@app.route("/")
def index_view():
    """Public cookbook index — serves the generated Hebrew index page."""
    idx = COOKBOOK_DIR / "index_he.html"
    if not idx.exists():
        generate_index.main()
    return send_from_directory(str(COOKBOOK_DIR), "index_he.html")


@app.route("/admin")
@login_required
def form_view():
    return render_template("form.html",
        categories=CATEGORY_LABELS, levels_en=LEVELS_EN, levels_he=LEVELS_HE,
        position_presets=POSITION_PRESETS, existing=_existing_recipes(),
        prefill=None, is_edit=False, existing_image=None)


@app.route("/edit/<category>/<recipe>")
@login_required
def edit_view(category, recipe):
    if category not in generate_recipe.VALID_CATEGORIES or recipe != _sanitize_recipe_name(recipe):
        abort(404, description=f"Recipe not found: {category}/{recipe}")
    out_dir = COOKBOOK_DIR / category / recipe
    if not out_dir.exists():
        abort(404, description=f"Recipe not found: {category}/{recipe}")

    meta_path = out_dir / META_FILENAME
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        has_en = (out_dir / f"{recipe}_en.txt").exists()
        has_he = (out_dir / f"{recipe}_he.txt").exists()
        if has_en and has_he: lm = "both"
        elif has_en: lm = "en"
        elif has_he: lm = "he"
        else: abort(404, description="No saved TXT files for this recipe.")
        meta = {"lang_mode": lm, "category": category, "servings": 4,
                "time_en": "30 minutes", "time_he": "30 דקות",
                "level_en": "Easy", "level_he": "קל",
                "img_position": "center center", "img_zoom": "100%"}

    prefill = {
        "lang_mode": meta.get("lang_mode", "both"),
        "recipe_name": recipe,
        "category": meta.get("category", category),
        "servings": meta.get("servings", 4),
        "time_en": meta.get("time_en", "30 minutes"),
        "time_he": meta.get("time_he", "30 דקות"),
        "level_en": meta.get("level_en", "Easy"),
        "level_he": meta.get("level_he", "קל"),
        "img_position": meta.get("img_position", "center center"),
        "img_zoom": meta.get("img_zoom", "100%"),
        "title_en": "", "title_he": "",
        "description_en": "", "description_he": "",
        "ingredients_en": "", "ingredients_he": "",
        "instructions_en": "", "instructions_he": "",
    }

    en_txt = out_dir / f"{recipe}_en.txt"
    if en_txt.exists():
        d = _parse_txt_for_edit(en_txt, "en")
        prefill["title_en"] = d["title"]
        prefill["description_en"] = d["description"]
        prefill["ingredients_en"] = d["ingredients"]
        prefill["instructions_en"] = d["instructions"]
        prefill["img_position"] = d["img_position"]
        prefill["img_zoom"] = d["img_zoom"]

    he_txt = out_dir / f"{recipe}_he.txt"
    if he_txt.exists():
        d = _parse_txt_for_edit(he_txt, "he")
        prefill["title_he"] = d["title"]
        prefill["description_he"] = d["description"]
        prefill["ingredients_he"] = d["ingredients"]
        prefill["instructions_he"] = d["instructions"]

    existing_image = None
    for ext in ALLOWED_IMAGE_EXTS:
        if (out_dir / f"{recipe}{ext}").exists():
            existing_image = f"/cookbook/{category}/{recipe}/{recipe}{ext}"
            break

    return render_template("form.html",
        categories=CATEGORY_LABELS, levels_en=LEVELS_EN, levels_he=LEVELS_HE,
        position_presets=POSITION_PRESETS, existing=_existing_recipes(),
        prefill=prefill, is_edit=True, existing_image=existing_image)


@app.route("/create", methods=["POST"])
@login_required
def create_view():
    f = request.form
    lang_mode = f.get("lang_mode", "both")
    if lang_mode not in LANG_MODES:
        abort(400, description=f"Invalid language mode: {lang_mode}")

    recipe_name = _sanitize_recipe_name(f.get("recipe_name", ""))
    if not recipe_name:
        abort(400, description="Recipe name is required.")

    category = f.get("category", "")
    if category not in generate_recipe.VALID_CATEGORIES:
        abort(400, description=f"Invalid category: {category}")

    try: servings = int(f.get("servings", "4"))
    except ValueError: servings = 4
    servings = max(1, min(99, servings))

    img_position = (f.get("img_position", "") or "center center").strip() or "center center"
    img_zoom_raw = (f.get("img_zoom", "") or "100").strip() or "100"
    if not img_zoom_raw.endswith("%"):
        img_zoom_raw = f"{img_zoom_raw}%"
    img_zoom = img_zoom_raw

    title_en = f.get("title_en", "").strip()
    title_he = f.get("title_he", "").strip()
    if lang_mode in ("both", "en") and not title_en:
        abort(400, description="English title is required.")
    if lang_mode in ("both", "he") and not title_he:
        abort(400, description="Hebrew title is required.")

    time_en  = (f.get("time_en", "")  or "").strip() or "30 minutes"
    time_he  = (f.get("time_he", "")  or "").strip() or "30 דקות"
    level_en = (f.get("level_en", "") or "Easy").strip()
    level_he = (f.get("level_he", "") or "קל").strip()

    desc_en = f.get("description_en", "")
    desc_he = f.get("description_he", "")
    ing_en  = f.get("ingredients_en", "")
    ing_he  = f.get("ingredients_he", "")
    inst_en = f.get("instructions_en", "")
    inst_he = f.get("instructions_he", "")

    image_storage = request.files.get("image")
    os.chdir(PROJECT_ROOT)

    out_dir = COOKBOOK_DIR / category / recipe_name

    # Editing with a new category → move the recipe folder (photo included).
    original_category = f.get("original_category", "")
    moved_from = None
    if (original_category and original_category != category
            and original_category in generate_recipe.VALID_CATEGORIES):
        old_dir = COOKBOOK_DIR / original_category / recipe_name
        if old_dir.is_dir():
            if out_dir.exists():
                abort(400, description=f"A recipe named {recipe_name} already exists in {category}.")
            out_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_dir), str(out_dir))
            moved_from = f"cookbook/{original_category}/{recipe_name}/"

    try:
        # A newly uploaded photo replaces the old one, even if its format differs
        # (e.g. new .jpg vs old .png). Otherwise the old file is found first and
        # the new upload is silently thrown away.
        if image_storage and image_storage.filename:
            new_ext = Path(image_storage.filename).suffix.lower()
            if new_ext in ALLOWED_IMAGE_EXTS:
                for ext in ALLOWED_IMAGE_EXTS:
                    for old_img in (out_dir / f"{recipe_name}{ext}",
                                    out_dir / f"{recipe_name}_original{ext}",
                                    PROJECT_ROOT / f"{recipe_name}{ext}"):
                        if old_img.exists():
                            old_img.unlink()

        if lang_mode == "both":
            (PROJECT_ROOT / f"{recipe_name}_en.txt").write_text(
                _build_txt(title=title_en, description=desc_en, ingredients=ing_en,
                           instructions=inst_en, img_position=img_position,
                           img_zoom=img_zoom, lang="en"), encoding="utf-8")
            (PROJECT_ROOT / f"{recipe_name}_he.txt").write_text(
                _build_txt(title=title_he, description=desc_he, ingredients=ing_he,
                           instructions=inst_he, img_position=img_position,
                           img_zoom=img_zoom, lang="he"), encoding="utf-8")

            # A new upload goes to the project root; without one, the generator
            # rebuilds the banner from the photo kept in the recipe folder.
            _save_uploaded_image(image_storage, recipe_name)

            generate_recipe.RECIPE_NAME = recipe_name
            generate_recipe.CATEGORY    = category
            generate_recipe.TIME_EN     = time_en
            generate_recipe.TIME_HE     = time_he
            generate_recipe.LEVEL_EN    = level_en
            generate_recipe.LEVEL_HE    = level_he
            generate_recipe.SERVINGS    = servings
            generate_recipe.main()

        elif lang_mode == "en":
            _generate_single_language(
                lang="en", recipe_name=recipe_name, category=category,
                title=title_en, description=desc_en,
                ingredients=ing_en, instructions=inst_en,
                time_text=time_en, level_text=level_en, servings=servings,
                img_position=img_position, img_zoom=img_zoom,
                image_storage=image_storage)
            # Cleanup HE files if reducing scope from bilingual
            for fname in (f"{recipe_name}_he.html", f"{recipe_name}_he_print.html",
                          f"{recipe_name}_he.txt"):
                fp = out_dir / fname
                if fp.exists(): fp.unlink()
        else:
            _generate_single_language(
                lang="he", recipe_name=recipe_name, category=category,
                title=title_he, description=desc_he,
                ingredients=ing_he, instructions=inst_he,
                time_text=time_he, level_text=level_he, servings=servings,
                img_position=img_position, img_zoom=img_zoom,
                image_storage=image_storage)
            for fname in (f"{recipe_name}_en.html", f"{recipe_name}_en_print.html",
                          f"{recipe_name}_en.txt"):
                fp = out_dir / fname
                if fp.exists(): fp.unlink()

        out_dir.mkdir(parents=True, exist_ok=True)
        _save_meta(out_dir, lang_mode=lang_mode, category=category, servings=servings,
                   time_en=time_en, time_he=time_he,
                   level_en=level_en, level_he=level_he,
                   img_position=img_position, img_zoom=img_zoom)

        generate_index.main()

    except Exception as exc:
        return render_template("error.html", message=str(exc)), 500

    # Save to GitHub (the permanent copy) and tell the user if it failed.
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    try:
        status = sync_to_github(
            [f"cookbook/{category}/{recipe_name}",
             "cookbook/index_en.html", "cookbook/index_he.html"]
            + ([moved_from] if moved_from else []),
            f"Update recipe: {recipe_name} - {timestamp}")
        session["sync_status"] = status
        session.pop("sync_error", None)
        print(f"[GITHUB] {recipe_name}: {status}")
    except Exception as exc:  # never lose the local save because of this
        session["sync_status"] = "failed"
        session["sync_error"] = str(exc)
        print(f"[GITHUB] Save to GitHub FAILED for {recipe_name}: {exc}")

    return redirect(url_for("success_view",
        category=category, recipe=recipe_name, lang_mode=lang_mode))


@app.route("/api/import", methods=["POST"])
@login_required
def import_view():
    """Draft the recipe form from an uploaded image or PDF. Nothing is saved here."""
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify(error="No file uploaded."), 400
    try:
        fields = recipe_import.extract_recipe(
            upload.read(),
            categories=set(generate_recipe.VALID_CATEGORIES),
            levels_en=LEVELS_EN, levels_he=LEVELS_HE)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 502
    return jsonify(fields)


@app.route("/success/<category>/<recipe>")
@login_required
def success_view(category, recipe):
    lang_mode = request.args.get("lang_mode", "both")
    if lang_mode not in LANG_MODES: lang_mode = "both"
    return render_template("success.html",
        category=category, recipe=recipe, lang_mode=lang_mode,
        sync_status=session.pop("sync_status", None),
        sync_error=session.pop("sync_error", None))


@app.route("/cookbook/")
def cookbook_index():
    return send_from_directory(str(COOKBOOK_DIR), "index_en.html")


@app.route("/cookbook/<path:subpath>")
def cookbook_files(subpath):
    full = COOKBOOK_DIR / subpath
    if full.is_dir():
        return send_from_directory(str(full), "index_en.html")
    return send_from_directory(str(COOKBOOK_DIR), subpath)


@app.route("/<path:subpath>")
def root_cookbook_files(subpath):
    """Serve cookbook assets at root-relative paths.

    index_he.html is sent from COOKBOOK_DIR at URL /, so its relative
    hrefs (entrees/…, flag_gb.png, …) resolve to /<subpath>.  This route
    forwards those requests to the same directory so images and recipe
    pages work correctly.
    """
    full = COOKBOOK_DIR / subpath
    if full.is_dir():
        return send_from_directory(str(full), "index_en.html")
    return send_from_directory(str(COOKBOOK_DIR), subpath)


def _configure_git_credentials() -> None:
    """Set the git remote URL to include the GitHub token for HTTPS pushes.
    Reads GITHUB_TOKEN and GITHUB_REPO from environment variables.
    GITHUB_REPO format: owner/repo  (e.g. tomer-hl/Tomer-s-Cookbook)
    """
    token = os.environ.get("GITHUB_TOKEN", "")
    repo  = os.environ.get("GITHUB_REPO", "")
    if not token or not repo:
        return
    remote_url = f"https://{token}@github.com/{repo}.git"
    # set-url fails if origin doesn't exist yet — fall back to add
    result = _git("remote", "set-url", "origin", remote_url)
    if result.returncode != 0:
        _git("remote", "add", "origin", remote_url)
    _git("config", "user.email", os.environ.get("GIT_EMAIL", "cookbook@app.local"))
    _git("config", "user.name",  os.environ.get("GIT_NAME",  "Cookbook App"))
    print("[GIT] Credentials configured.")


def _startup_pull() -> None:
    """Pull latest recipes from GitHub so the server has up-to-date content."""
    _configure_git_credentials()
    result = _git("pull", "--rebase", "origin", "main", timeout=60)
    if result.returncode == 0:
        print("[GIT] Pulled latest from GitHub.")
    else:
        print(f"[GIT] Pull failed (non-fatal): {result.stderr.strip()}")


def _open_browser():
    webbrowser.open("http://localhost:5000")


# Run startup sync once (guard against Werkzeug reloader double-import)
if not os.environ.get("WERKZEUG_RUN_MAIN"):
    _startup_pull()

if __name__ == "__main__":
    is_local = not os.environ.get("RENDER") and not os.environ.get("RAILWAY_ENVIRONMENT")
    if is_local and not os.environ.get("WERKZEUG_RUN_MAIN"):
        threading.Timer(1.2, _open_browser).start()
    host = "0.0.0.0" if (os.environ.get("RENDER") or os.environ.get("RAILWAY_ENVIRONMENT")) else "127.0.0.1"
    port = int(os.environ.get("PORT", 5000))
    app.run(host=host, port=port, debug=False)