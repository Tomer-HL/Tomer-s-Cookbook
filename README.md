# Tomer's Israeli Cookbook

A bilingual (Hebrew / English) recipe site. Recipes are plain text files that a Python generator turns into static HTML pages, plus a small Flask editor for adding and changing recipes without touching code.

- **Public site (static, fast):** https://tomer-cookbook.netlify.app/
- **Editor (Flask on Render, free plan):** https://tomer-s-cookbook.onrender.com/admin — the first request after idle can take about a minute to wake up.

## How it fits together

```
recipe text (*_en.txt / *_he.txt + _meta.json)
        │  generate_recipe.py / the /create route
        ▼
cookbook/<category>/<Recipe>/<Recipe>_{en,he}.html (+ _print.html, hero image)
        │  generate_index.py
        ▼
cookbook/index_{en,he}.html ──► Netlify publishes the cookbook/ folder from `main`
```

- `generate_recipe.py` builds the four pages of one recipe (EN/HE, normal/print) and processes the hero image. Settings are at the top of the file.
- `generate_index.py` rebuilds both index pages from the recipe folders, plus `cookbook/sitemap.xml` (EN/HE alternates) and `cookbook/robots.txt`.
- `app.py` is the Flask editor: `/login`, `/admin`, `/edit/<category>/<recipe>`, `/create`. Saving writes the recipe files and commits them to GitHub through the GitHub API, and the push triggers a new Netlify deploy.
- `cookbook/_redirects` makes the generated absolute `/cookbook/...` links work on Netlify (the folder is the web root there).
- On start, `app.py` runs `git pull` so the hosted copy has the latest recipes.

## Run locally

```bash
pip install -r requirements.txt
python app.py              # opens http://localhost:5000 (no password needed locally)
python -m unittest discover -s tests -v   # auth tests
```

Categories: `entrees`, `mains`, `sides`, `bread`, `desserts`.

## Configuration and secrets

All settings are real environment variables (the app does not read a `.env` file); see [`.env.example`](.env.example) for the full list. Nothing secret is stored in the repository.

**Optional AI import:** the "Fill from a photo or PDF" button on `/create` uses the Gemini API (`GEMINI_API_KEY`, free key from aistudio.google.com/apikey, model `gemini-2.5-flash`). On the free tier, Google may use the uploaded content to improve its products. Without the key the button shows an error and the rest of the editor works as before.

On Render, `EDIT_PASSWORD` and `GITHUB_TOKEN` are set manually in the dashboard (`sync: false` in `render.yaml`), `SECRET_KEY` is generated. Use a long random `EDIT_PASSWORD` and a fine-grained GitHub token limited to this repository.

### Login protection

Every editor route requires login when hosted. Failed logins are limited per client (`LOGIN_MAX_ATTEMPTS` per `LOGIN_WINDOW` seconds, default 10 per 10 minutes). The counter lives in memory, so restarting the service on Render resets it. The `next` redirect after login only accepts local paths.

## Deploy

- **Netlify:** publishes from `main`; no build step.
- **Render:** `render.yaml` (`gunicorn app:app --workers 1 --threads 2`). Free plan services sleep after about 15 minutes without traffic.

## Repository layout

| Path | Purpose |
| --- | --- |
| `app.py` | Flask editor, login, GitHub sync |
| `generate_recipe.py`, `generate_index.py` | HTML generators |
| `templates/` | Editor pages (form, login, success, error) |
| `cookbook/` | The published site (recipes, images, index pages, `_redirects`) |
| `tests/` | Auth and redirect tests |
| `render.yaml` | Render service definition |
