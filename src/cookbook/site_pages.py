"""HTML report rendering and related assets."""

from __future__ import annotations

import html
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .i18n import DEFAULT_LOCALE, Translator
from .import_reasons import REASONS
from .models import Recipe
from .recipe_state_repository import MAX_CAPTION_LENGTH
from .type_repository import LINK_MARKERS

# Stored as a recipe's type when none is chosen. It is data, not a UI string, so it
# stays the same in every locale.
_UNKNOWN_TYPE = "לא ידוע"

# Thumbs icon for rating buttons and the card badge. The thumbs-down button and badge flip it in CSS.
_THUMB_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="1.2em" height="1.2em" '
    'fill="currentColor" aria-hidden="true"><path d="M1 21h4V9H1v12zm22-11c0-1.1-.9-2-2-2h-6.31l.95-4.57.03-.32'
    'c0-.41-.17-.79-.44-1.06L14.17 1 7.59 7.59C7.22 7.95 7 8.45 7 9v10c0 1.1.9 2 2 2h9c.83 0 1.54-.5 1.84-1.22'
    'l3.02-7.05c.09-.23.14-.47.14-.73v-2z"/></svg>'
)


def _recipe_name_from_url(recipe_url: str) -> str:
    """Derive a readable recipe name from the final segment of its URL."""

    path_segments = [segment for segment in urlsplit(recipe_url).path.split("/") if segment]
    if not path_segments:
        return "Recipe"
    name = unquote(path_segments[-1]).replace("-", " ").replace("_", " ")
    return " ".join(name.split()) or "Recipe"


def title_from_caption(caption: str) -> str:
    """The first non-blank caption line, cut to the title field's length."""

    caption_lines = [line.strip() for line in caption.splitlines() if line.strip()]
    return caption_lines[0][:160] if caption_lines else ""


def _title_for_recipe(recipe: Recipe, titles: dict[str, str]) -> str:
    """Prefer a user-provided title, then use the first caption line."""

    if recipe.title.strip():
        return recipe.title.strip()

    sidecar_title = titles.get(recipe.id, "").strip()
    if sidecar_title:
        return sidecar_title

    return title_from_caption(recipe.caption)


_RECIPE_STATE_SCRIPT = r"""
        const persistenceStatus = document.createElement("p");
        persistenceStatus.setAttribute("role", "status");
        persistenceStatus.hidden = true;
        document.querySelector("main").prepend(persistenceStatus);
        const hosted = location.protocol.startsWith("http");
        let revision = 0;
        let blocked = false;
        let pendingSave = Promise.resolve();
        const backupKey = `${storageKey}-backup-${Date.now()}`;
        const persistSnapshot = async (snapshot, replaces) => {
          if (blocked) throw new Error(@@recipes_reload_blocked@@);
          // Filter out added_via from all recipes in overrides before sending
          const cleanSnapshot = { ...snapshot, overrides: {} };
          for (const [id, recipe] of Object.entries(snapshot.overrides)) {
            const { added_via, ...cleaned } = recipe;
            cleanSnapshot.overrides[id] = cleaned;
          }
          const response = await fetch("/api/recipe-state", {
            method: "PUT", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ state: cleanSnapshot, revision, replaces }),
          }).catch(() => { throw new Error(@@recipes_save_failed@@); });
          if (!response.ok) {
            blocked = true;
            throw new Error(response.status === 409
              ? @@recipes_conflict@@
              : @@recipes_save_failed@@);
          }
          revision = (await response.json()).revision;
        };
        if (hosted) {
          try {
            const response = await fetch("/api/recipe-state", { cache: "no-store" });
            if (!response.ok) throw new Error();
            const persisted = await response.json();
            revision = persisted.revision;
            if (revision === 0 && (Object.keys(state.overrides).length || state.custom.length)) {
              await persistSnapshot(state);
            } else {
              state = persisted.state;
            }
          } catch {
            persistenceStatus.hidden = false;
            persistenceStatus.textContent = @@recipes_load_failed@@;
            document.querySelectorAll("button, input, textarea, select").forEach((control) => control.disabled = true);
            return;
          }
        }
        const statusVersions = new WeakMap();
        const showSaveStatus = (target, message, temporary = false) => {
          clearTimeout(target.saveTimer);
          target.textContent = message;
          if (temporary) target.saveTimer = setTimeout(() => { target.textContent = ""; }, 2000);
        };
        // ``replaces`` ({id, by}) asks the server to replace a manual recipe in the same transaction.
        const save = (target, replaces) => {
          const version = (statusVersions.get(target) || 0) + 1;
          statusVersions.set(target, version);
          const report = (message, temporary = false) => {
            if (statusVersions.get(target) === version) showSaveStatus(target, message, temporary);
          };
          const snapshot = JSON.parse(JSON.stringify(state));
          let backupSaved = true;
          try {
            localStorage.setItem(hosted ? backupKey : storageKey, JSON.stringify(snapshot));
          } catch {
            backupSaved = false;
          }
          if (!hosted) {
            report(backupSaved ? @@saved@@ : @@recipes_browser_save_failed@@, backupSaved);
            return Promise.resolve(backupSaved);
          }
          report(@@saving@@);
          pendingSave = pendingSave.then(async () => {
            try {
              await persistSnapshot(snapshot, replaces);
              report(@@saved@@, true);
              return true;
            } catch (error) {
              blocked = true;
              report(backupSaved ? error.message : @@recipes_save_unrecoverable@@);
              return false;
            }
          });
          return pendingSave;
        };
"""


_FORMAT_SCRIPT = r"""
        const fmt = (template, values) => template.replace(/\{(\w+)\}/g, (_, key) => values[key]);
"""


_IMPORT_POST_SCRIPT = r"""
      (() => {
        const controls = document.getElementById("import-controls");
        const button = document.getElementById("import-post");
        const status = document.getElementById("import-status");
        const progress = document.getElementById("import-progress");
        const count = document.getElementById("import-count");
        const importedCount = document.getElementById("import-imported");
        if (!location.protocol.startsWith("http")) {
          controls.hidden = true;
          return;
        }
        let timer;
        let wasRunning = false;
        let reloadScheduled = false;
        const safeCount = (value) => (Number.isSafeInteger(value) && value >= 0 ? value : 0);
        const showProgress = (reviewed = 0, total = 0, imported = 0, waitSeconds = 0) => {
          progress.hidden = false;
          // The total is read once, before later pages can show more posts, so never show reviewed > total.
          const shownTotal = safeCount(total) > 0 ? Math.max(safeCount(total), safeCount(reviewed)) : 0;
          const reviewedText = shownTotal > 0
            ? @@import_reviewed_of@@.replace("{count}", safeCount(reviewed)).replace("{total}", shownTotal)
            : @@import_reviewed@@.replace("{count}", safeCount(reviewed));
          count.textContent = reviewedText;
          importedCount.hidden = safeCount(imported) === 0;
          importedCount.textContent = @@import_imported@@.replace("{count}", safeCount(imported));
          status.textContent = safeCount(waitSeconds) > 0
            ? @@import_waiting@@.replace("{minutes}", String(Math.ceil(waitSeconds / 60)))
            : "";
        };
        const messages = {
          running: @@import_running@@,
          succeeded: "",
          empty: @@import_empty@@,
          failed: @@import_failed@@,
          timeout: @@import_timeout@@,
          error: @@import_error@@,
        };
        // One entry per reason code the job can send, built on the server from REASONS.
        const reasons = @@import_reasons@@;
        const describe = (result) => {
          let text;
          if (result.code === "incomplete") {
            const reason = reasons[result.reason_code];
            text = reason
              ? @@import_incomplete_reason@@.replace("{reason}", reason)
              : @@import_incomplete@@;
          } else {
            text = messages[result.code] ?? result.message;
          }
          const imported = safeCount(result.imported_posts);
          return result.status === "failed" && imported > 0
            ? `${text} ${@@import_imported@@.replace("{count}", imported)}`
            : text;
        };
        const show = (result) => {
          if (!["idle", "running", "succeeded", "empty", "failed"].includes(result.status)) throw new Error();
          clearTimeout(timer);
          button.disabled = result.status === "running";
          button.setAttribute("aria-busy", String(button.disabled));
          progress.hidden = !button.disabled;
          if (button.disabled) {
            showProgress(result.reviewed_posts, result.total_posts, result.imported_posts, result.wait_seconds);
          } else {
            status.textContent = describe(result);
          }
          if (result.status === "running") wasRunning = true;
          if (result.status === "succeeded" && wasRunning && !reloadScheduled) {
            reloadScheduled = true;
            try {
              if (/^[A-Za-z0-9_-]{1,64}$/.test(result.imported_recipe_id ?? "")) {
                sessionStorage.setItem("cookbook-imported-recipe", result.imported_recipe_id);
              }
            } catch {}
            setTimeout(() => location.reload(), 1000);
          }
          if (button.disabled) timer = setTimeout(check, 2000);
        };
        const check = async () => {
          try {
            const response = await fetch("/api/import-post", { cache: "no-store" });
            if (!response.ok) throw new Error();
            show(await response.json());
          } catch {
            button.disabled = true;
            status.textContent = @@import_status_unavailable@@;
            timer = setTimeout(check, 3000);
          }
        };
        button.addEventListener("click", async () => {
          button.disabled = true;
          button.setAttribute("aria-busy", "true");
          showProgress();
          try {
            const response = await fetch("/api/import-post", {
              method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
            });
            if (!response.ok && response.status !== 409) throw new Error();
            show(await response.json());
          } catch {
            // Check whether the server accepted the job; never retry a POST automatically.
            await check();
          }
        });
        check();
      })();
"""


def _import_reasons_js(translator: Translator) -> str:
    """The reason-code to text map for the import script, so it cannot drift from REASONS."""

    reasons = {code: translator.text(f"import_reason_{code}") for code in REASONS}
    return json.dumps(reasons, ensure_ascii=False).replace("</", "<\\/")


def render_html(
    recipes: list[Recipe],
    favicon_href: str,
    titles: dict[str, str] | None = None,
    locale: str = DEFAULT_LOCALE,
) -> str:
    """Render fetched recipes into a standalone HTML document."""

    t = Translator(locale)
    titles = titles or {}
    base_recipes: list[dict[str, object]] = []
    for recipe in recipes:
        title = _title_for_recipe(recipe, titles)
        recipe_url = recipe.recipe_url.strip()
        recipe_urls = [recipe_url] if recipe_url else []
        recipe_name = recipe.recipe_name.strip() or (_recipe_name_from_url(recipe_url) if recipe_url else "")
        base_recipes.append(
            {
                "id": recipe.id,
                "title": title,
                "sourceUrl": recipe.post.url if recipe.post else "",
                "source": recipe.source,
                "sourceName": recipe.source_name,
                "recipeUrl": recipe_url,
                "recipeName": recipe_name,
                "recipeUrls": recipe_urls,
                "recipeNames": [recipe_name] if recipe_name else [],
                "imageUrl": recipe.image_url,
                "ingredients": [],
                "instructions": "",
                "prerequisiteId": "",
                "notes": "",
                "added_via": recipe.added_via,
            }
        )

    base_recipes_json = json.dumps(base_recipes, ensure_ascii=False).replace("<", "\\u003c")
    captions_json = json.dumps(
        {recipe.id: recipe.caption for recipe in recipes if recipe.caption.strip()}, ensure_ascii=False
    ).replace("<", "\\u003c")
    safe_favicon_href = html.escape(favicon_href, quote=True)
    card_template = (
        '<header class="card-header"><h2 class="card-title" dir="auto"><a class="recipe-detail-link"></a></h2>'
        '<span class="rating-badge" role="img" hidden></span>'
        f'<div class="card-meta" aria-label="{t.html("recipe_links")}">'
        f'<span class="meta-label">{t.html("filter_source")}</span><p class="link-row source-link"></p>'
        f'<span class="meta-label">{t.html("recipes")}</span><div class="recipe-links"></div></div></header>'
        f'<details class="recipe-disclosure recipe-prerequisite-panel"><summary>{t.html("prerequisite")}</summary>'
        f'<div class="recipe-prerequisite">'
        f'<select aria-label="{t.html("prerequisite")}"></select>'
        f'<a class="prerequisite-link">{t.html("to_recipe")}</a>'
        '<span class="prerequisite-status" aria-live="polite"></span></div></details>'
        f'<section class="recipe-ingredients"><h3>{t.html("ingredients")}</h3>'
        '<table class="ingredients-table"><thead><tr>'
        f'<th scope="col">{t.html("ingredient_name")}</th>'
        f'<th scope="col">{t.html("ingredient_varieties")}</th>'
        f'<th scope="col">{t.html("ingredient_amount")}</th>'
        '</tr></thead><tbody></tbody></table></section>'
        f'<section class="recipe-instructions"><h3>{t.html("instructions")}</h3><pre dir="auto"></pre></section>'
        f'<details class="recipe-disclosure recipe-notes"><summary>{t.html("notes")}</summary>'
        f'<textarea dir="auto" aria-label="{t.html("recipe_notes")}"></textarea>'
        '<p class="recipe-notes-status" aria-live="polite"></p></details>'
        f'<button class="edit-recipe" type="button">{t.html("edit_recipe")}</button>'
        '<div class="recipe-quick-actions" hidden>'
        f'<section class="recipe-rating" role="group" aria-label="{t.html("rating")}">'
        f'<button type="button" class="rate-up" aria-pressed="false" aria-label="{t.html("rate_up")}">{_THUMB_SVG}</button>'
        f'<button type="button" class="rate-down" aria-pressed="false" aria-label="{t.html("rate_down")}">{_THUMB_SVG}</button>'
        '<p class="rating-status" aria-live="polite"></p></section>'
        f'<section class="recipe-made-dates" aria-label="{t.html("made_dates")}">'
        f'<div class="made-dates-input">'
        f'<button type="button" class="mark-made" aria-label="{t.html("mark_made")}">{t.html("mark_made")}</button>'
        f'</div>'
        f'<details class="recipe-disclosure made-date-other"><summary>{t.html("made_other_date")}</summary><div class="made-date-other-input"><input type="date" class="made-date-input" max="9999-12-31" aria-label="{t.html("made_date_input")}" /><button type="button" class="add-made-date">{t.html("add_made_date")}</button></div></details>'
        f'<p class="made-dates-status" aria-live="polite"></p>'
        f'<details class="recipe-disclosure made-dates-history"><summary>{t.html("made_dates")} <span class="made-dates-count"></span></summary>'
        f'<ol class="made-dates-list" role="list"></ol></details>'
        f'</section>'
        '</div>'
        '<div class="card-image"></div>'
    )

    return f"""<!doctype html>
<html lang="{t.lang}" dir="{t.direction}">
  <head>
    <meta charset=\"UTF-8\" />
    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\" />
    <title>{t.html('app_title')}</title>
    <link rel=\"icon\" type=\"image/svg+xml\" href=\"{safe_favicon_href}\" />
    <style>
      body {{
        margin: 0;
        font-family: -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, sans-serif;
        background: #0f1115;
        color: #eceef3;
      }}
      main {{
        max-width: 980px;
        margin: 0 auto;
        padding: 24px 16px 48px;
      }}
      h1 {{
        margin: 0 0 8px;
      }}
      .page-header {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 8px; }}
      .header-actions {{ display: flex; flex-wrap: wrap; gap: 8px; }}
      .import-feedback {{ margin: 8px 0 16px; }}
      .import-feedback p {{ margin: 0 0 6px; }}
      #import-progress:not([hidden]) {{ display: flex; align-items: center; gap: 12px; }}
      .import-spinner {{ width: 40px; height: 40px; color: #8db7ff; animation: import-spin 1.4s linear infinite; }}
      @keyframes import-spin {{ to {{ transform: rotate(360deg); }} }}
      @media (prefers-reduced-motion: reduce) {{ .import-spinner {{ animation: none; }} }}
      button:disabled {{ opacity: .6; cursor: wait; }}
      .page-header h1 {{ margin: 0; }}
      .no-filter-results {{ color: #929baa; }}
      .recipe-search {{ display: flex; flex-wrap: wrap; align-items: flex-end; gap: 12px; margin: 0 0 16px; padding: 12px; border: 1px solid #303644; border-radius: 9px; background: #12151b; }}
      .recipe-search label {{ display: flex; flex-direction: column; gap: 4px; flex: 1 1 160px; }}
      .recipe-search select {{ padding: 9px 10px; font: inherit; color: inherit; border: 1px solid #303644; border-radius: 8px; background: #0f1115; }}
      .link-row {{
        margin: 0 0 10px;
      }}
      .shopping-list-link {{
        position: fixed;
        right: max(16px, env(safe-area-inset-right));
        bottom: max(16px, env(safe-area-inset-bottom));
        z-index: 10;
        border-radius: 999px;
        padding: 12px 18px;
        background: #8db7ff;
        color: #101218;
        font-weight: 700;
        text-decoration: none;
        box-shadow: 0 6px 22px rgb(0 0 0 / 40%);
      }}
      .shopping-list-link:hover {{ background: #a8c8ff; }}
      .shopping-list-link:focus-visible {{ outline: 3px solid #eceef3; outline-offset: 3px; }}
      .card-header {{ display: grid; grid-template-columns: repeat(2, max-content); justify-content: start; justify-items: start; align-items: center; gap: 10px; margin-bottom: 14px; }}
      .card-header .card-meta {{ grid-column: 1 / -1; }}
      .card-meta {{ display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 7px 12px; width: fit-content; max-width: 100%; border: 1px solid #303644; border-radius: 9px; padding: 10px 12px; background: #12151b; }}
      .meta-label {{ color: #929baa; font-size: .82rem; font-weight: 600; line-height: 1.45; }}
      .source-link {{ min-width: 0; }}
      .recipe-links {{ display: grid; gap: 5px; min-width: 0; }}
      .card-meta .link-row {{ margin: 0; overflow-wrap: anywhere; }}
      .card-meta a {{ text-underline-offset: 3px; }}
      .card-title a {{ color: inherit; text-decoration: none; }}
      .card-title a:hover {{ color: #a8c8ff; }}
      .grid .card-meta,
      .grid .recipe-prerequisite-panel,
      .grid .recipe-quick-actions,
      .grid .recipe-ingredients,
      .grid .recipe-instructions,
      .grid .recipe-notes,
      .grid .edit-recipe {{ display: none; }}
      .card-image {{ width: min(220px, 100%); aspect-ratio: 1 / 1; }}
      .card-image:empty {{ display: none; }}
      .card-image a {{ display: block; width: 100%; height: 100%; }}
      .card-image img {{ width: 100%; height: 100%; max-height: none; margin: 0; object-fit: cover; }}
      .recipe-page .edit-recipe {{ display: none; }}
      .recipe-page .recipe-ingredients,
      .recipe-page .recipe-instructions {{ display: none; }}
      .recipe-page .recipe-form {{ margin-top: 16px; border: 1px solid #303644; border-radius: 10px; background: #12151b; }}
      .recipe-page .recipe-form h2 {{ font-size: 1.05rem; }}
      .recipe-notes {{ margin: 14px 0; padding: 12px; border-radius: 8px; background: #101218; }}
      .recipe-disclosure > summary {{ cursor: pointer; color: #cbd1dc; font-weight: 600; list-style: none; }}
      .recipe-disclosure > summary::-webkit-details-marker {{ display: none; }}
      .recipe-disclosure[open] > summary {{ margin-bottom: 8px; }}
      .recipe-disclosure > summary:focus-visible {{ outline: 2px solid #8db7ff; outline-offset: 3px; }}
      .recipe-prerequisite-panel {{ margin: 14px 0; padding: 12px; border-radius: 8px; background: #101218; }}
      .recipe-prerequisite-panel .recipe-prerequisite {{ margin: 0; }}
      .recipe-quick-actions:not([hidden]) {{ display: flex; flex-wrap: wrap; align-items: flex-start; gap: 8px 16px; margin: 14px 0; }}
      .recipe-notes textarea {{ box-sizing: border-box; width: 100%; min-height: 110px; resize: vertical; border: 1px solid #3a414f; border-radius: 7px; padding: 10px 12px; background: #171a21; color: #eceef3; font: inherit; }}
      .recipe-notes-status {{ min-height: 1.25em; margin: 6px 0 0; color: #92d3a2; font-size: .85rem; }}
      .recipe-made-dates {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }}
      .made-dates-input {{ display: flex; gap: 8px; margin-bottom: 0; }}
      .mark-made {{ padding: 8px 12px; background: #8db7ff; color: #101218; font-weight: 600; border-radius: 6px; border: 0; cursor: pointer; }}
      .mark-made:disabled {{ opacity: 0.6; cursor: not-allowed; }}
      .made-date-other[open] {{ flex-basis: 100%; }}
      .made-date-other-input {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
      .made-date-input {{ padding: 7px 10px; border: 1px solid #3a414f; border-radius: 6px; background: #171a21; color: #eceef3; font: inherit; color-scheme: dark; }}
      .add-made-date {{ padding: 8px 12px; background: #8db7ff; color: #101218; font-weight: 600; border-radius: 6px; border: 0; cursor: pointer; }}
      .add-made-date:disabled {{ opacity: 0.6; cursor: not-allowed; }}
      .made-dates-status {{ min-height: 0; margin: 0; color: #92d3a2; font-size: .85rem; }}
      .made-dates-history[open] {{ flex-basis: 100%; }}
      .made-dates-list {{ list-style: none; padding: 0; margin: 0; }}
      .made-dates-list li {{ display: flex; justify-content: space-between; align-items: center; padding: 6px 0; border-bottom: 1px solid #3a414f; }}
      .made-dates-list li:last-child {{ border-bottom: 0; }}
      .remove-made-date {{ padding: 4px 8px; background: transparent; color: #8db7ff; border: 0; cursor: pointer; font-weight: 600; }}
      .remove-made-date:hover {{ color: #a8c8ff; }}
      .made-date-confirm {{ display: inline-flex; align-items: center; gap: 6px; }}
      .confirm-remove-made-date {{ padding: 4px 8px; background: transparent; color: #e58a8f; border: 0; cursor: pointer; font-weight: 600; }}
      .confirm-remove-made-date:hover {{ color: #f0a5a9; }}
      .cancel-remove-made-date {{ padding: 4px 8px; background: transparent; color: #8db7ff; border: 0; cursor: pointer; font-weight: 600; }}
      .cancel-remove-made-date:hover {{ color: #a8c8ff; }}
      .rating-badge {{ display: inline-flex; align-items: center; font-size: 1.2em; }}
      .rating-badge[hidden] {{ display: none; }}
      .rating-badge.up {{ color: #92d3a2; }}
      .rating-badge.down {{ color: #e58a8f; }}
      .rating-badge.down svg {{ transform: scaleY(-1); }}
      .recipe-rating {{ margin: 0; }}
      .recipe-rating button {{ display: inline-flex; align-items: center; margin-inline-end: 8px; padding: 6px 10px; background: transparent; color: #eceef3; border: 1px solid #3a414f; border-radius: 6px; cursor: pointer; }}
      .recipe-rating button:disabled {{ opacity: 0.6; cursor: not-allowed; }}
      .recipe-rating [aria-pressed="true"] {{ background: #1d2636; }}
      .recipe-rating .rate-up[aria-pressed="true"] {{ color: #92d3a2; border-color: #92d3a2; }}
      .recipe-rating .rate-down[aria-pressed="true"] {{ color: #e58a8f; border-color: #e58a8f; }}
      .recipe-rating .rate-down svg {{ transform: scaleY(-1); }}
      .rating-status {{ min-height: 0; margin: 4px 0 0; color: #92d3a2; font-size: .85rem; }}
      .recipe-instructions {{ margin: 14px 0; padding: 12px; border-radius: 8px; background: #101218; }}
      .recipe-instructions h3 {{ margin: 0 0 8px; font-size: 1rem; }}
      .recipe-instructions pre {{ margin: 0; }}
      .recipe-ingredients {{ margin: 14px 0; padding: 12px; border-radius: 8px; background: #101218; }}
      .recipe-ingredients h3 {{ margin: 0 0 8px; font-size: 1rem; }}
      .ingredients-table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
      .ingredients-table th, .ingredients-table td {{ padding: 8px 10px; border: 1px solid #3a414f; text-align: start; overflow-wrap: anywhere; }}
      .ingredients-table th {{ background: #242936; color: #eceef3; }}
      .ingredients-table td {{ color: #cbd1dc; }}
      .recipe-prerequisite {{ display: flex; align-items: center; gap: 10px; margin: 12px 0; color: #cbd1dc; white-space: nowrap; }}
      .recipe-prerequisite select {{ width: min(240px, 100%); min-width: 0; flex: 0 1 240px; border: 1px solid #aeb6c4; border-radius: 7px; padding: 9px 11px; background: #f3f5f8; color: #20242c; font: inherit; }}
      .recipe-prerequisite select:focus {{ outline: 3px solid rgb(141 183 255 / 35%); border-color: #8db7ff; }}
      .prerequisite-link {{ flex: none; color: #8db7ff; }}
      @media (max-width: 480px) {{ .card-meta {{ width: auto; grid-template-columns: 1fr; gap: 4px; }} .meta-label:not(:first-child) {{ margin-top: 5px; }} .recipe-prerequisite {{ flex-wrap: wrap; white-space: normal; }} .recipe-prerequisite select {{ flex-basis: 100%; }} }}
      .card {{
        background: #171a21;
        border: 1px solid #2a2f3a;
        border-radius: 12px;
        padding: 16px;
      }}
      .card-title {{
        margin: 0;
        font-size: 1.2rem;
        line-height: 1.25;
      }}
      .grid {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 3px; }}
      .grid > p {{ grid-column: 1 / -1; }}
      /* No display here: filtering relies on the hidden attribute. */
      .grid .card {{ position: relative; aspect-ratio: 1 / 1; min-width: 0; overflow: hidden; padding: 0; border: 0; border-radius: 0; }}
      .grid .card-image {{ width: 100%; }}
      .grid .card-image img {{ border-radius: 0; }}
      .grid .card-header {{ position: absolute; inset: 0; display: flex; align-items: flex-end; gap: 6px; margin: 0; padding: 8px; background: linear-gradient(to top, rgb(0 0 0 / 80%) 40%, transparent 75%); }}
      .grid .card-title {{ flex: 1; min-width: 0; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; overflow-wrap: anywhere; font-size: clamp(.75rem, 2.4vw, 1rem); }}
      /* The title link covers the whole tile, so .card-title and the link must stay unpositioned. */
      .grid .recipe-detail-link::after {{ content: ""; position: absolute; inset: 0; }}
      .grid .recipe-detail-link:focus-visible {{ outline: none; }}
      .grid .recipe-detail-link:focus-visible::after {{ outline: 3px solid #8db7ff; outline-offset: -3px; }}
      .grid .no-photo .card-header {{ flex-direction: column; align-items: stretch; justify-content: center; background: none; }}
      .grid .no-photo .card-title {{ flex: none; text-align: center; -webkit-line-clamp: 4; }}
      .grid .no-photo .rating-badge {{ align-self: center; }}
      @media (hover: hover) and (not (any-pointer: coarse)) {{
        .grid .card:not(.no-photo):not(:hover):not(:focus-within) .card-header {{ opacity: 0; }}
      }}
      button {{ border: 0; border-radius: 7px; padding: 9px 13px; background: #8db7ff; color: #101218; font: inherit; font-weight: 600; cursor: pointer; }}
      .edit-recipe {{ display: block; margin: 0 0 10px; margin-inline-end: auto; padding: 0; background: transparent; color: #8db7ff; font-weight: 400; text-decoration: underline; }}
      .edit-recipe:hover {{ color: #a8c8ff; }}
      .edit-recipe:focus-visible {{ outline: 2px solid #8db7ff; outline-offset: 3px; }}
      dialog {{ width: min(520px, calc(100% - 32px)); border: 1px solid #3a414f; border-radius: 12px; padding: 0; background: #171a21; color: #eceef3; }}
      dialog::backdrop {{ background: rgba(0, 0, 0, 0.72); }}
      dialog.recipe-page {{ width: min(900px, calc(100% - 32px)); max-height: calc(100% - 32px); }}
      .recipe-page .card {{ border: 0; }}
      .close-recipe-page {{ margin: 16px 16px 0; }}
      .recipe-form {{ display: grid; gap: 14px; padding: 22px; }}
      .recipe-form h2 {{ margin: 0; }}
      .recipe-form label {{ display: grid; gap: 6px; color: #cbd1dc; }}
      .recipe-form input {{ box-sizing: border-box; width: 100%; border: 1px solid #3a414f; border-radius: 7px; padding: 10px 12px; background: #101218; color: #eceef3; font: inherit; }}
      .type-combobox {{ position: relative; }}
      .type-error {{ margin: 6px 0 0; color: #ff9b9b; font-size: .9rem; }}
      .type-combobox ul {{ position: absolute; inset-inline: 0; top: 100%; z-index: 5; box-sizing: border-box; margin: 4px 0 0; padding: 4px; list-style: none; max-height: 220px; overflow-y: auto; border: 1px solid #3a414f; border-radius: 8px; background: #171a21; box-shadow: 0 8px 24px rgba(0, 0, 0, .45); }}
      .type-combobox li {{ padding: 8px 10px; border-radius: 6px; cursor: pointer; text-align: start; }}
      .type-combobox li:hover, .type-combobox li[aria-selected="true"] {{ background: #252b38; }}
      .type-combobox li.new {{ color: #8db7ff; }}
      .recipe-form select {{ box-sizing: border-box; width: 100%; border: 1px solid #3a414f; border-radius: 7px; padding: 10px 12px; background: #101218; color: #eceef3; font: inherit; }}
      .recipe-form textarea {{ box-sizing: border-box; width: 100%; min-height: 110px; resize: vertical; border: 1px solid #3a414f; border-radius: 7px; padding: 10px 12px; background: #101218; color: #eceef3; font: inherit; }}
      #recipe-caption {{ field-sizing: content; }}
      .ingredients-editor {{ display: grid; gap: 8px; }}
      .ingredients-editor > span {{ color: #cbd1dc; }}
      .ingredients-editor-table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
      .ingredients-editor-table th, .ingredients-editor-table td {{ padding: 5px; border: 1px solid #3a414f; text-align: start; }}
      .ingredients-editor-table th {{ color: #cbd1dc; font-weight: 600; }}
      .ingredients-editor-table th:last-child, .ingredients-editor-table td:last-child {{ width: 42px; }}
      .ingredients-editor-table input {{ min-width: 0; padding: 8px; }}
      .remove-ingredient {{ padding: 7px 9px; background: #7d2c32; color: #fff; }}
      .add-ingredient {{ justify-self: start; background: #2a2f3a; color: #eceef3; }}
      .form-actions {{ display: flex; justify-content: flex-end; gap: 8px; }}
      .danger-actions {{ display: flex; gap: 8px; margin-inline-end: auto; }}
      .secondary-button {{ background: #2a2f3a; color: #eceef3; }}
      .danger-button {{ background: #7d2c32; color: #fff; }}
      .save-status {{ min-height: 1.25em; margin: 0; color: #92d3a2; font-size: .9rem; }}
      img {{
        display: block;
        width: 100%;
        max-height: 640px;
        object-fit: contain;
        border-radius: 10px;
        margin: 0 0 14px;
        background: #101218;
      }}
      a {{
        color: #8db7ff;
      }}
      pre {{
        white-space: pre-wrap;
        word-break: break-word;
        margin: 0;
        font-family: inherit;
        line-height: 1.45;
      }}
    </style>
  </head>
  <body>
    <a class="shopping-list-link" href="shopping_list.html" aria-label="{t.html('shopping_list_open')}">{t.html('shopping_list')}</a>
    <main>
      <div class="page-header">
        <h1>{t.html('app_title')}</h1>
        <div class="header-actions">
          <button id="add-recipe" type="button">{t.html('add_recipe')}</button>
          <div id="import-controls">
            <button id="import-post" type="button" disabled aria-label="{t.html('import_new_posts')}">{t.html('import_new_posts')}</button>
          </div>
        </div>
      </div>
      <div class="import-feedback">
        <div id="import-progress" hidden role="status" aria-live="polite" aria-label="{t.html('import_progress')}">
          <svg class="import-spinner" viewBox="0 0 40 40" aria-hidden="true" focusable="false">
            <circle cx="20" cy="20" r="16" fill="none" stroke="currentColor" stroke-width="4" opacity="0.2" />
            <path d="M20 4a16 16 0 0 1 16 16" fill="none" stroke="currentColor" stroke-width="4" stroke-linecap="round" />
          </svg>
          <span id="import-count">{t.html('import_reviewed').replace('{count}', '0')}</span>
          <span id="import-imported" hidden></span>
        </div>
        <p id="import-status" role="status" aria-live="polite"></p>
      </div>
      <div class="recipe-search" id="recipe-search" role="search" aria-label="{t.html('search_recipes')}">
        <label>{t.html('filter_type')} <select id="search-type"><option value="">{t.html('filter_all')}</option></select></label>
        <label>{t.html('filter_source')} <select id="search-source"><option value="">{t.html('filter_all')}</option></select></label>
        <label id="search-made-control" hidden>{t.html('filter_made_label')} <select id="search-made" disabled>
            <option value="all">{t.html('filter_all')}</option>
            <option value="made">{t.html('filter_made')}</option>
            <option value="not_made">{t.html('filter_not_made')}</option>
          </select>
        </label>
      </div>
      <section class=\"grid\" id=\"recipe-grid\"></section>
      <p class="no-filter-results" id="no-filter-results" hidden>{t.html('no_filter_results')}</p>
    </main>
    <dialog class="recipe-page" id="recipe-page">
      <button class="secondary-button close-recipe-page" id="close-recipe-page" type="button">{t.html('back_to_all_recipes')}</button>
      <div id="recipe-page-card"></div>
    </dialog>
    <dialog id="recipe-dialog">
      <form class="recipe-form" id="recipe-form">
        <h2 id="recipe-form-title">{t.html('add_recipe_title')}</h2>
        <input id="recipe-id" type="hidden" />
        <label>{t.html('recipe_name')} <input id="recipe-title" type="text" maxlength="160" dir="auto" required /></label>
        <div class="type-field">
          <label for="recipe-type">{t.html('recipe_type')}</label>
          <div class="type-combobox">
            <input id="recipe-type" type="text" role="combobox" aria-expanded="false" aria-controls="recipe-type-list" aria-autocomplete="list" autocomplete="off" maxlength="60" dir="auto" placeholder="{t.html('recipe_type_placeholder')}" />
            <ul id="recipe-type-list" role="listbox" aria-label="{t.html('recipe_types')}" hidden></ul>
          </div>
          <p class="type-error" id="type-error" role="alert" hidden></p>
        </div>
        <label>{t.html('recipe_link')} <input id="recipe-url" type="url" dir="ltr" placeholder="https://..." /></label>
        <label>{t.html('source_link')} <input id="source-url" type="url" dir="ltr" placeholder="https://..." /></label>
        <button type="button" id="reimport-source" class="secondary-button" hidden>{t.html('reimport_source')}</button>
        <label>{t.html('image_link')} <input id="image-url" type="text" dir="ltr" placeholder="https://..." /></label>
        <div class="ingredients-editor">
          <span>{t.html('ingredients')}</span>
          <table class="ingredients-editor-table">
            <thead><tr><th scope="col">{t.html('ingredient_name')}</th><th scope="col">{t.html('ingredient_varieties')}</th><th scope="col">{t.html('ingredient_amount')}</th><th scope="col"><span class="visually-hidden">{t.html('ingredient_actions')}</span></th></tr></thead>
            <tbody id="ingredients-editor-body"></tbody>
          </table>
          <button class="add-ingredient" id="add-ingredient" type="button">{t.html('add_ingredient')}</button>
        </div>
        <label>{t.html('instructions')} <textarea id="recipe-instructions" maxlength="10000" dir="auto" placeholder="{t.html('instructions_placeholder')}"></textarea></label>
        <label>{t.html('caption')} <textarea id="recipe-caption" dir="auto"></textarea></label>
        <p class="save-status" id="save-status" aria-live="polite"></p>
        <button type="button" id="full-search" class="secondary-button" hidden>{t.html('reimport_source_full_search')}</button>
        <div class="form-actions">
          <div class="danger-actions">
            <button class="danger-button" id="not-recipe" type="button">{t.html('not_recipe')}</button>
            <button class="danger-button" id="delete-recipe" type="button">{t.html('delete')}</button>
          </div>
          <button class="secondary-button" id="cancel-recipe" type="button">{t.html('cancel')}</button>
          <button type="submit">{t.html('save')}</button>
        </div>
      </form>
    </dialog>
    <script>
      (async () => {{
        const storageKey = "cookbook-recipe-changes-v1";
        {_FORMAT_SCRIPT}
        const scrollStorageKey = "cookbook-main-scroll-position";
        const baseRecipes = {base_recipes_json};
        const captions = Object.assign(Object.create(null), {captions_json});
        const captionLimit = {MAX_CAPTION_LENGTH};
        const grid = document.getElementById("recipe-grid");
        const dialog = document.getElementById("recipe-dialog");
        const recipePage = document.getElementById("recipe-page");
        const recipePageCard = document.getElementById("recipe-page-card");
        const form = document.getElementById("recipe-form");
        const formTitle = document.getElementById("recipe-form-title");
        const idInput = document.getElementById("recipe-id");
        const titleInput = document.getElementById("recipe-title");
        const recipeUrlInput = document.getElementById("recipe-url");
        const sourceUrlInput = document.getElementById("source-url");
        const imageUrlInput = document.getElementById("image-url");
        let resolvedInstagram = null;
        let instagramResolution = null;
        let instagramResolutionTimer = null;
        let lookedUpUrl = "";
        let runFullSearch = null;
        let editorSession = 0;
        let editorLocked = false;
        let reloadAfterEditor = false;
        const ingredientsEditorBody = document.getElementById("ingredients-editor-body");
        const instructionsInput = document.getElementById("recipe-instructions");
        const captionInput = document.getElementById("recipe-caption");
        let loadedCaption = "";
        const adoptCaption = (data) => {{ if (typeof data.caption === "string") captions[data.id] = data.caption; }};
        // An edit is stored only when it differs from the post's own caption. Several texts are all kept.
        const unixLines = (text) => text.replace(/\\r\\n?/g, "\\n");
        const setCaption = (recipe, ...texts) => {{
          const seen = new Set([unixLines(captions[recipe.id] || "")]);
          const own = texts.filter((text) => {{
            if (!(text || "").trim() || seen.has(unixLines(text))) return false;
            seen.add(unixLines(text));
            return true;
          }});
          if (own.length) recipe.caption = own.join("\\n\\n"); else delete recipe.caption;
        }};
        const typeInput = document.getElementById("recipe-type");
        const typeList = document.getElementById("recipe-type-list");
        const unknownType = {json.dumps(_UNKNOWN_TYPE, ensure_ascii=False)};
        let typeNames = [];
        const recipeType = (recipe) => (recipe.type || "").trim() || unknownType;
        const knownTypes = (extra) => [...new Set([unknownType, extra, ...typeNames, ...[...grid.querySelectorAll("[data-recipe-id]")].map((card) => recipeType(recipeFromCard(card)))].filter(Boolean))].sort((a, b) => a === unknownType ? 1 : b === unknownType ? -1 : a.localeCompare(b, {t.lang_js}));
        let typeItems = [];
        let typeActive = -1;
        let typeFiltering = false;
        const typeError = document.getElementById("type-error");
        const typeLinkMarkers = {json.dumps(LINK_MARKERS)};
        const typeHasLink = (name) => typeLinkMarkers.some((marker) => name.toLowerCase().includes(marker));
        const showTypeError = (message) => {{ typeError.textContent = message; typeError.hidden = !message; }};
        const refuseTypeLink = () => {{
          typeInput.focus(); typeInput.select();
          typeFiltering = false; // So the arrow keys open the whole list again.
          closeTypeList(); // The list opens on focus and would cover the message.
          // An earlier "saved" would contradict the message. Other texts, such as a running lookup's, stay.
          if (saveStatus.textContent === {t.js('saved')}) saveStatus.textContent = "";
          showTypeError({t.js('type_link_refused')});
        }};
        const typeCanBeCreated = () => {{
          const value = typeInput.value.trim();
          return !!value && !typeHasLink(value) && !knownTypes("").some((type) => type.toLowerCase() === value.toLowerCase());
        }};
        const closeTypeList = () => {{ typeList.hidden = true; typeInput.setAttribute("aria-expanded", "false"); typeActive = -1; }};
        const renderTypeList = () => {{
          const query = typeFiltering ? typeInput.value.trim().toLowerCase() : "";
          typeItems = knownTypes("").filter((type) => !query || type.toLowerCase().includes(query)).map((name) => ({{ name, create: false }}));
          if (typeFiltering && typeCanBeCreated()) typeItems.push({{ name: typeInput.value.trim(), create: true }});
          typeActive = Math.min(typeActive, typeItems.length - 1);
          typeList.replaceChildren(...typeItems.map((item, index) => {{
            const option = document.createElement("li");
            option.role = "option"; option.dataset.index = index;
            option.textContent = item.create ? fmt({t.js('type_add')}, {{ name: item.name }}) : item.name;
            option.classList.toggle("new", item.create);
            option.setAttribute("aria-selected", String(index === typeActive));
            return option;
          }}));
          typeList.hidden = !typeItems.length;
          typeInput.setAttribute("aria-expanded", String(!typeList.hidden));
        }};
        const addTypeName = async (name) => {{
          if (name === unknownType || typeNames.includes(name)) return;
          typeNames.push(name);
          if (hosted) await fetch("/api/recipe-types", {{ method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify({{ name }}) }}).catch(() => {{}});
          if (typeof refreshTypeOptions === "function") refreshTypeOptions();
        }};
        const chooseType = async (name) => {{
          if (typeHasLink(name)) {{ refuseTypeLink(); return; }}
          showTypeError("");
          typeInput.value = name; typeFiltering = false; closeTypeList();
          await addTypeName(name);
          const id = idInput.value;
          const card = id && grid.querySelector(`[data-recipe-id="${{CSS.escape(id)}}"]`);
          if (!card) return;
          const recipe = {{ ...recipeFromCard(card), type: name }};
          state.overrides[recipe.id] = recipe;
          save(saveStatus); updateCard(card, recipe);
        }};
        const openTypeList = () => {{ typeActive = -1; renderTypeList(); }};
        // Typing or pasting replaces the current type. The mouse clears the selection made on focus, so the
        // first click selects again; a second click can still place the caret.
        let typeClickSelects = false;
        typeInput.addEventListener("focus", () => {{ typeFiltering = false; openTypeList(); typeInput.select(); }});
        typeInput.addEventListener("mousedown", () => {{ typeClickSelects = document.activeElement !== typeInput || typeList.hidden; }});
        typeInput.addEventListener("click", () => {{
          if (typeList.hidden) {{ typeFiltering = false; openTypeList(); }}
          if (typeClickSelects && typeInput.selectionStart === typeInput.selectionEnd) typeInput.select();
          typeClickSelects = false;
        }});
        typeInput.addEventListener("input", () => {{ showTypeError(""); typeFiltering = true; typeActive = -1; renderTypeList(); }});
        typeInput.addEventListener("blur", closeTypeList);
        // maxlength cuts long text before the link check sees it, so a paste or drop that would lose its link is refused whole.
        const refuseCutLink = (event, text, replaced) => {{
          const room = typeInput.maxLength - (typeInput.value.length - replaced);
          if (typeHasLink(text) && !typeHasLink(text.slice(0, room))) {{ event.preventDefault(); refuseTypeLink(); }}
        }};
        typeInput.addEventListener("paste", (event) => {{
          refuseCutLink(event, event.clipboardData.getData("text"), typeInput.selectionEnd - typeInput.selectionStart);
        }});
        // A drop may replace the type or be added to it, so count on the least room. A link is refused on Save in any case.
        typeInput.addEventListener("drop", (event) => refuseCutLink(event, event.dataTransfer.getData("text"), 0));
        typeInput.addEventListener("keydown", (event) => {{
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {{
            event.preventDefault();
            if (typeList.hidden) openTypeList();
            if (!typeItems.length) return;
            typeActive = (typeActive + (event.key === "ArrowDown" ? 1 : -1) + typeItems.length) % typeItems.length;
            renderTypeList();
            typeList.children[typeActive]?.scrollIntoView({{ block: "nearest" }});
          }} else if (event.key === "Enter") {{
            event.preventDefault();
            const name = typeActive >= 0 ? typeItems[typeActive].name : typeInput.value.trim();
            if (name) chooseType(name);
          }} else if (event.key === "Escape" && !typeList.hidden) {{
            event.stopPropagation(); closeTypeList();
          }}
        }});
        typeList.addEventListener("mousedown", (event) => {{
          event.preventDefault(); // Keep focus in the input so blur does not close the list first.
          const option = event.target.closest("li");
          if (option) chooseType(typeItems[Number(option.dataset.index)].name);
        }});
        const deleteButton = document.getElementById("delete-recipe");
        const notRecipeButton = document.getElementById("not-recipe");
        const reimportButton = document.getElementById("reimport-source");
        const saveStatus = document.getElementById("save-status");
        const fullSearchButton = document.getElementById("full-search");
        const offerFullSearch = (run) => {{ runFullSearch = run; fullSearchButton.hidden = !run; }};
        // A Refresh locks the editor that shows its recipe; Cancel stays usable. The popup's notes and prerequisite stay editable.
        const cancelButton = document.getElementById("cancel-recipe");
        const refreshing = new Map(); // recipe key -> whether that Refresh is a full search
        const replacedIds = new Set();
        const recipeKey = () => idInput.value || `new-${{editorSession}}`;
        const refreshText = (fullSearch) => fullSearch ? {t.js('reimport_source_full_loading')} : {t.js('reimport_source_loading')};
        let restoreEditor = () => {{}};
        const lockEditor = () => {{
          const controls = [...form.querySelectorAll("button, input, select, textarea")].filter((control) => control !== cancelButton);
          const earlier = controls.map((control) => control.disabled);
          controls.forEach((control) => {{ control.disabled = true; }});
          closeTypeList(); typeList.inert = true;
          restoreEditor = () => {{ controls.forEach((control, index) => {{ control.disabled = earlier[index]; }}); typeList.inert = false; }};
          editorLocked = true;
          cancelButton.focus();
        }};
        const unlockEditor = () => {{
          if (!editorLocked) return;
          editorLocked = false;
          restoreEditor();
        }};
        const selectedRecipeId = new URLSearchParams(window.location.search).get("recipe");
        const baseIds = new Set(baseRecipes.map((recipe) => recipe.id));
        let state;
        try {{ state = JSON.parse(localStorage.getItem(storageKey) || '{{"overrides":{{}},"custom":[]}}'); }}
        catch {{ state = {{ overrides: {{}}, custom: [] }}; }}
        if (!state || typeof state !== "object") state = {{ overrides: {{}}, custom: [] }};
        state.overrides ||= {{}};
        state.custom ||= [];
        {t.fill(_RECIPE_STATE_SCRIPT)}
        if (hosted) {{
          try {{
            const response = await fetch("/api/recipe-types", {{ cache: "no-store" }});
            if (response.ok) typeNames = (await response.json()).map((type) => type.name);
          }} catch {{}}
        }}
        const allRecipes = () => baseRecipes
          .map((recipe) => ({{ ...recipe, ...(state.overrides[recipe.id] || {{}}), recipeName: state.overrides[recipe.id]?.recipeName || recipe.recipeName, imageUrl: recipe.imageUrl.startsWith("recipes/photos/") ? recipe.imageUrl : (state.overrides[recipe.id]?.imageUrl || recipe.imageUrl) }}))
        const availableIds = new Set(allRecipes().map((recipe) => recipe.id));
        if (!Array.isArray(state.order)) {{
          const baseOrder = baseRecipes.map((recipe) => recipe.id);
          const newestBaseId = baseOrder.pop();
          state.order = [...baseOrder];
          if (newestBaseId) state.order.push(newestBaseId);
        }}
        state.order = state.order.filter((id) => availableIds.has(id));
        const orderedIds = new Set(state.order);
        allRecipes().forEach((recipe) => {{ if (!orderedIds.has(recipe.id)) {{ orderedIds.add(recipe.id); state.order.push(recipe.id); }} }});

        // Source data owns the order of imported recipes. Preserve browser-only
        // recipes in their existing slots when the source order changes.
        const sourceOrder = baseRecipes.filter((recipe) => recipe.added_via !== "manual").map((recipe) => recipe.id);
        let sourceIndex = 0;
        const baseById = new Map(baseRecipes.map((recipe) => [recipe.id, recipe]));
        const mapSourceOrder = (id) => {{ const r = baseById.get(id); return r && r.added_via !== "manual" ? sourceOrder[sourceIndex++] : id; }};
        state.order = state.order.map(mapSourceOrder);

        const safeLink = (value) => {{
          if (!value) return "";
          try {{
            const url = new URL(value, window.location.href);
            if (url.protocol === "file:" && window.location.protocol.startsWith("http")) {{
              const localAssetRoot = ["/lizapanelim_posts_assets/", "/recipes/"]
                .find((root) => url.pathname.includes(root));
              return localAssetRoot
                ? `${{window.location.origin}}${{url.pathname.slice(url.pathname.lastIndexOf(localAssetRoot))}}`
                : "";
            }}
            return ["http:", "https:", "file:"].includes(url.protocol) ? url.href : "";
          }}
          catch {{ return ""; }}
        }};
        const linkRow = (url, label, className = "", targetName = "_blank") => {{
          if (!url) return null;
          const row = document.createElement("p"); row.className = `link-row ${{className}}`;
          const link = document.createElement("a"); link.href = url; link.target = targetName; link.rel = "noreferrer"; link.dir = "auto"; link.textContent = label;
          row.append(link); return row;
        }};
        const recipeNameFromUrl = (url) => {{
          try {{
            const segment = new URL(url, window.location.href).pathname.split("/").filter(Boolean).pop();
            return segment ? decodeURIComponent(segment).replace(/[-_]+/g, " ").replace(/\\s+/g, " ").trim() : "Recipe";
          }} catch {{ return "Recipe"; }}
        }};
        const normalizeIngredients = (value) => {{
          if (Array.isArray(value)) return value.map((item) => ({{
            name: String(item?.name || "").trim(),
            varieties: String(item?.varieties || "").trim(),
            amount: String(item?.amount || "").trim(),
          }})).filter((item) => item.name || item.varieties || item.amount);
          return String(value || "").split(/\\r?\\n/).map((line) => {{
            const [name = "", varieties = "", ...amountParts] = line.split("|").map((part) => part.trim());
            return {{ name, varieties, amount: amountParts.join(" | ") }};
          }}).filter((item) => item.name || item.varieties || item.amount);
        }};
        const addIngredientRow = (ingredient = {{}}) => {{
          const row = document.createElement("tr");
          ["name", "varieties", "amount"].forEach((field) => {{
            const cell = document.createElement("td");
            const input = document.createElement("input"); input.type = "text"; input.dir = "auto"; input.maxLength = 120; input.dataset.field = field; input.value = ingredient[field] || "";
            cell.append(input); row.append(cell);
          }});
          const actionCell = document.createElement("td");
          const remove = document.createElement("button"); remove.type = "button"; remove.className = "remove-ingredient"; remove.textContent = "−"; remove.setAttribute("aria-label", {t.js('remove_ingredient')});
          remove.addEventListener("click", () => {{ row.remove(); if (!ingredientsEditorBody.rows.length) addIngredientRow(); }});
          actionCell.append(remove); row.append(actionCell); ingredientsEditorBody.append(row);
        }};
        const thumbIconSvg = {json.dumps(_THUMB_SVG)};
        const recipeRatings = new Map();
        const renderRating = (card, id) => {{
          const rating = recipeRatings.get(id) || "";
          const badge = card.querySelector(".rating-badge");
          badge.hidden = !rating;
          badge.classList.toggle("up", rating === "up");
          badge.classList.toggle("down", rating === "down");
          badge.innerHTML = rating ? thumbIconSvg : "";
          if (rating) badge.setAttribute("aria-label", rating === "up" ? {t.js('rated_up')} : {t.js('rated_down')});
          else badge.removeAttribute("aria-label");
          card.querySelector(".rate-up").setAttribute("aria-pressed", String(rating === "up"));
          card.querySelector(".rate-down").setAttribute("aria-pressed", String(rating === "down"));
        }};
        // Grid cards hide the prerequisite picker, so only the popup card lists every other recipe;
        // filling it on each grid card would build one option per pair of recipes.
        // A grid card is a photo tile: its title link covers it, so the photo needs no link or name of its own.
        const updateCard = (card, recipe, inPopup = card.parentElement !== grid) => {{
          card.querySelector(".recipe-detail-link").textContent = recipe.title || (inPopup ? "" : {t.js('untitled_recipe')});
          const detailUrl = `index.html?recipe=${{encodeURIComponent(recipe.id)}}`;
          card.querySelector(".recipe-detail-link").href = detailUrl;
          card.querySelector(".recipe-detail-link").dataset.openRecipe = recipe.id;
          const source = card.querySelector(".source-link");
          const newSource = linkRow(safeLink(recipe.sourceUrl), {t.js('instagram')}, "source-link") || document.createElement("p");
          newSource.className ||= "link-row source-link"; newSource.hidden = !recipe.sourceUrl;
          source.replaceWith(newSource);
          newSource.previousElementSibling.hidden = newSource.hidden;
          const links = card.querySelector(".recipe-links"); links.replaceChildren();
          const recipeUrls = [...new Set([recipe.recipeUrl, ...(recipe.recipeUrls || [])].map(safeLink).filter(Boolean))];
          links.previousElementSibling.hidden = !recipeUrls.length;
          recipeUrls.forEach((url, index) => {{
            const nameIndex = (recipe.recipeUrls || []).indexOf(url);
            const label = index === 0 && !baseIds.has(recipe.id)
              ? recipe.title
              : index === 0 && recipe.recipeName
                ? recipe.recipeName
                : (recipe.recipeNames || [])[nameIndex] || recipeNameFromUrl(url);
            const target = `cookbook-recipe-${{recipe.id}}${{index ? `-${{index}}` : ""}}`;
            const recipeLink = linkRow(url, label, "", target); if (recipeLink) links.append(recipeLink);
          }});
          card.querySelector(".card-meta").hidden = newSource.hidden && !recipeUrls.length;
          card.querySelector(".recipe-notes textarea").value = recipe.notes || "";
          const ingredientsBox = card.querySelector(".recipe-ingredients");
          const ingredients = normalizeIngredients(recipe.ingredients);
          ingredientsBox.hidden = false;
          const ingredientsBody = ingredientsBox.querySelector("tbody");
          const displayedIngredients = ingredients.length
            ? ingredients
            : [{{ name: "", varieties: "", amount: "" }}];
          ingredientsBody.replaceChildren(...displayedIngredients.map((ingredient) => {{
            const row = document.createElement("tr");
            [ingredient.name, ingredient.varieties, ingredient.amount].forEach((value) => {{
              const cell = document.createElement("td"); cell.dir = "auto"; cell.textContent = value; row.append(cell);
            }});
            return row;
          }}));
          const instructionsBox = card.querySelector(".recipe-instructions");
          const instructions = (recipe.instructions || "").trim();
          instructionsBox.hidden = !instructions;
          instructionsBox.querySelector("pre").textContent = instructions;
          const prerequisiteSelect = card.querySelector(".recipe-prerequisite select");
          prerequisiteSelect.replaceChildren(new Option({t.js('no_prerequisite')}, ""));
          if (inPopup) grid.querySelectorAll("[data-recipe-id]").forEach((candidateCard) => {{
            const candidate = recipeFromCard(candidateCard);
            if (candidate.id !== recipe.id) prerequisiteSelect.add(new Option(candidate.title, candidate.id));
          }});
          prerequisiteSelect.value = prerequisiteSelect.querySelector(`option[value="${{CSS.escape(recipe.prerequisiteId || "")}}"]`)
            ? recipe.prerequisiteId || ""
            : "";
          const prerequisiteLink = card.querySelector(".prerequisite-link");
          prerequisiteLink.hidden = !prerequisiteSelect.value;
          prerequisiteLink.href = prerequisiteSelect.value
            ? `index.html?recipe=${{encodeURIComponent(prerequisiteSelect.value)}}`
            : "#";
          prerequisiteLink.dataset.openRecipe = prerequisiteSelect.value;
          const imageBox = card.querySelector(".card-image"); imageBox.replaceChildren();
          const imageUrl = safeLink(recipe.imageUrl);
          card.classList.toggle("no-photo", !imageUrl);
          if (imageUrl) {{
            const image = document.createElement("img"); image.loading = "lazy"; image.alt = inPopup ? recipe.title : ""; image.src = imageUrl;
            if (inPopup) {{
              const imageLink = document.createElement("a"); imageLink.href = detailUrl; imageLink.dataset.openRecipe = recipe.id; imageLink.setAttribute("aria-label", fmt({t.js('recipe_details')}, {{ title: recipe.title }})); imageLink.append(image); imageBox.append(imageLink);
            }} else {{
              // A photo that cannot load leaves the same titled tile as a recipe without one.
              image.addEventListener("error", () => {{
                if (image.parentElement !== imageBox) return; // A later update already replaced it.
                image.remove(); card.classList.add("no-photo");
              }});
              imageBox.append(image);
            }}
          }}
          card.dataset.recipe = JSON.stringify(recipe);
          renderRating(card, recipe.id);
        }};
        const createCard = (recipe, inPopup = false) => {{
          const card = document.createElement("article"); card.className = "card"; card.dataset.recipeId = recipe.id; card.id = `recipe-${{encodeURIComponent(recipe.id)}}`;
          card.innerHTML = '{card_template}';
          updateCard(card, recipe, inPopup); return card;
        }};
        const recipeFromCard = (card) => JSON.parse(card.dataset.recipe);
        const gridCard = (id) => grid.querySelector(`[data-recipe-id="${{CSS.escape(id)}}"]`);
        const openDialog = () => recipePage.open ? recipePage : dialog;
        const openEditor = (recipe, wasAddedManually, inline = false) => {{
          editorSession += 1; unlockEditor(); clearTimeout(instagramResolutionTimer); resolvedInstagram = null; instagramResolution = null;
          form.reset(); idInput.value = recipe.id; titleInput.value = recipe.title || ""; typeInput.value = recipeType(recipe); closeTypeList(); showTypeError(""); recipeUrlInput.value = recipe.recipeUrl || "";
          sourceUrlInput.value = recipe.sourceUrl || ""; imageUrlInput.value = recipe.imageUrl || "";
          ingredientsEditorBody.replaceChildren();
          const ingredients = normalizeIngredients(recipe.ingredients);
          (ingredients.length ? ingredients : [{{}}]).forEach(addIngredientRow);
          instructionsInput.value = recipe.instructions || "";
          captionInput.value = recipe.caption || captions[recipe.id] || ""; loadedCaption = captionInput.value;
          captionInput.placeholder = captions[recipe.id] ? {t.js('caption_placeholder')} : "";
          formTitle.textContent = recipe.id ? {t.js('edit_recipe')} : {t.js('add_recipe_title')}; deleteButton.hidden = !wasAddedManually;
          notRecipeButton.hidden = wasAddedManually || !recipe.sourceUrl || !hosted; saveStatus.textContent = "";
          reimportButton.hidden = !/instagram\\.com\\/(p|reels?)\\//.test(recipe.sourceUrl || "");
          offerFullSearch(null); lookedUpUrl = "";
          deleteButton.disabled = false; notRecipeButton.disabled = false; reimportButton.disabled = false;
          if (refreshing.has(recipeKey())) {{ lockEditor(); saveStatus.textContent = refreshText(refreshing.get(recipeKey())); }}
          if (!inline) {{ dialog.showModal(); titleInput.focus(); }}
        }};
        const noFilterResults = document.getElementById("no-filter-results");
        const searchForm = document.getElementById("recipe-search");
        const searchType = document.getElementById("search-type");
        const searchSource = document.getElementById("search-source");
        const searchMade = document.getElementById("search-made");
        const madeRecipeIds = new Set();
        const refreshTypeOptions = () => {{
          const types = knownTypes("");
          const selected = searchType.value;
          searchType.replaceChildren(new Option({t.js('filter_all')}, ""), ...types.map((type) => new Option(type, type)));
          searchType.value = types.includes(selected) ? selected : "";
        }};
        const recipeEffectiveSource = (recipe) => {{
          const src = recipe.source || "unknown";
          if (src !== "unknown") return src;
          const igMatch = recipe.sourceUrl && /instagram\\.com\\/(?!p\\/|reel\\/)([A-Za-z0-9._]+)\\/(?:p|reel)\\//.exec(recipe.sourceUrl);
          return igMatch ? igMatch[1] : "unknown";
        }};
        const sourceLabel = (s) => s === "unknown" ? {t.js('source_unknown')} : s;
        const refreshSourceOptions = () => {{
          const sourceNames = new Map();
          for (const card of grid.querySelectorAll("[data-recipe-id]")) {{
            const recipe = recipeFromCard(card);
            const src = recipeEffectiveSource(recipe);
            if (!sourceNames.has(src)) sourceNames.set(src, recipe.sourceName || sourceLabel(src));
          }}
          const sources = [...sourceNames.keys()].sort((a, b) => a === "unknown" ? 1 : b === "unknown" ? -1 : a.localeCompare(b));
          const selected = searchSource.value;
          searchSource.replaceChildren(new Option({t.js('filter_all')}, ""), ...sources.map((s) => new Option(sourceNames.get(s), s)));
          searchSource.value = sources.includes(selected) ? selected : "";
        }};
        const applySourceFilter = () => {{
          refreshTypeOptions();
          refreshSourceOptions();
          const criteria = {{ type: searchType.value, source: searchSource.value }};
          let anyVisible = false;
          grid.querySelectorAll("[data-recipe-id]").forEach((card) => {{
            const recipe = recipeFromCard(card);
            const visible = (!criteria.type || recipeType(recipe) === criteria.type)
              && (!criteria.source || recipeEffectiveSource(recipe) === criteria.source)
              && (searchMade.value === "all"
                  || (searchMade.value === "made" && madeRecipeIds.has(recipe.id))
                  || (searchMade.value === "not_made" && !madeRecipeIds.has(recipe.id)));
            card.hidden = !visible;
            if (visible) anyVisible = true;
          }});
          noFilterResults.hidden = anyVisible || !grid.children.length;
        }};
        searchForm.addEventListener("change", applySourceFilter);
        const recipesById = new Map(allRecipes().map((recipe) => [recipe.id, recipe]));
        state.order.forEach((id) => {{ const recipe = recipesById.get(id); if (recipe) grid.append(createCard(recipe)); }});
        grid.querySelectorAll("[data-recipe-id]").forEach((card) => updateCard(card, recipeFromCard(card)));
        applySourceFilter();
        if (hosted) {{
          document.getElementById("search-made-control").hidden = false;
          fetch("/api/made-recipes", {{ cache: "no-store" }})
            .then((resp) => {{
              if (!resp.ok) throw new Error();
              return resp.json();
            }})
            .then((data) => {{
              data.recipe_ids?.forEach((id) => madeRecipeIds.add(id));
              searchMade.disabled = false;
              applySourceFilter();
            }})
            .catch(() => {{}});
          fetch("/api/recipe-ratings", {{ cache: "no-store" }})
            .then((resp) => {{
              if (!resp.ok) throw new Error();
              return resp.json();
            }})
            .then((data) => {{
              Object.entries(data.ratings).forEach(([id, rating]) => recipeRatings.set(id, rating));
              grid.querySelectorAll("[data-recipe-id]").forEach((card) => renderRating(card, card.dataset.recipeId));
            }})
            .catch(() => {{}});
        }}
        // Recipes open in a popup over the home page; the grid card stays the source of truth.
        const localToday = () => {{
          const d = new Date();
          return `${{d.getFullYear()}}-${{String(d.getMonth() + 1).padStart(2, "0")}}-${{String(d.getDate()).padStart(2, "0")}}`;
        }};
        const formatMadeDate = (isoDate) => {{
          const date = new Date(isoDate + "T00:00:00");
          const formatter = new Intl.DateTimeFormat({t.lang_js}, {{ dateStyle: "long" }});
          return formatter.format(date);
        }};
        const renderMadeDates = async (card, recipeId) => {{
          const section = card.querySelector(".recipe-made-dates");
          const list = section.querySelector(".made-dates-list");
          const count = section.querySelector(".made-dates-count");
          const status = section.querySelector(".made-dates-status");
          list.replaceChildren();
          count.textContent = "";
          status.textContent = "";
          try {{
            const resp = await fetch(`/api/recipes/${{encodeURIComponent(recipeId)}}/made-dates`);
            if (!resp.ok) throw new Error();
            const data = await resp.json();
            count.textContent = data.dates.length ? `(${{data.dates.length}})` : "";
            if (data.dates.length) madeRecipeIds.add(recipeId);
            else madeRecipeIds.delete(recipeId);
            applySourceFilter();
            if (!data.dates.length) {{
              const item = document.createElement("li");
              item.textContent = {t.js('made_never')};
              list.append(item);
              return;
            }}
            data.dates.forEach((date) => {{
              const item = document.createElement("li");
              const timeEl = document.createElement("time");
              timeEl.dateTime = date;
              timeEl.textContent = formatMadeDate(date);
              const removeBtn = document.createElement("button");
              removeBtn.type = "button";
              removeBtn.className = "remove-made-date";
              removeBtn.textContent = "−";
              removeBtn.setAttribute("aria-label", fmt({t.js('remove_made_date')}, {{ date: formatMadeDate(date) }}));
              removeBtn.addEventListener("click", () => {{
                const confirmBtn = document.createElement("button");
                confirmBtn.type = "button";
                confirmBtn.className = "confirm-remove-made-date";
                confirmBtn.textContent = {t.js('remove')};
                confirmBtn.setAttribute("aria-label", fmt({t.js('confirm_remove_made_date')}, {{ date: formatMadeDate(date) }}));
                const cancelBtn = document.createElement("button");
                cancelBtn.type = "button";
                cancelBtn.className = "cancel-remove-made-date";
                cancelBtn.textContent = {t.js('cancel')};
                const confirmSpan = document.createElement("span");
                confirmSpan.className = "made-date-confirm";
                confirmSpan.append(confirmBtn, cancelBtn);
                cancelBtn.addEventListener("click", () => {{
                  confirmSpan.replaceWith(removeBtn);
                  removeBtn.focus();
                }});
                confirmBtn.addEventListener("click", async () => {{
                  confirmBtn.disabled = true;
                  cancelBtn.disabled = true;
                  try {{
                    const delResp = await fetch(`/api/recipes/${{encodeURIComponent(recipeId)}}/made-dates/${{date}}`, {{ method: "DELETE" }});
                    if (!delResp.ok) throw new Error();
                    await renderMadeDates(card, recipeId);
                  }} catch {{
                    status.textContent = {t.js('made_dates_save_failed')};
                    confirmSpan.replaceWith(removeBtn);
                  }}
                }});
                removeBtn.replaceWith(confirmSpan);
                confirmBtn.focus();
              }});
              item.append(timeEl, removeBtn);
              list.append(item);
            }});
          }} catch {{
            status.textContent = {t.js('made_dates_load_failed')};
          }}
        }};
        // Recipes open in a popup over the home page; the grid card stays the source of truth.
        let pushedRecipeUrl = false;
        let backPending = false; // a history.back() that closes a popup has not reached popstate yet
        let openAfterBack = null; // a grid click on another popup, made while that back is pending
        const showRecipe = (id, updateUrl = true) => {{
          const selectedCard = gridCard(id); if (!selectedCard) return;
          const recipe = recipeFromCard(selectedCard);
          const card = createCard(recipe, true); card.removeAttribute("id");
          card.append(form);
          recipePageCard.replaceChildren(card);
          openEditor(recipe, recipe.added_via === "manual", true);
          card.querySelector(".recipe-quick-actions").hidden = !hosted;
          card.querySelector(".recipe-notes").open = !!(recipe.notes || "").trim();
          card.querySelector(".recipe-prerequisite-panel").open = !!card.querySelector(".recipe-prerequisite select").value;
          const madeSection = card.querySelector(".recipe-made-dates");
          if (hosted) {{
            renderMadeDates(card, id);
            const markBtn = madeSection.querySelector(".mark-made");
            const addBtn = madeSection.querySelector(".add-made-date");
            const dateInput = madeSection.querySelector(".made-date-input");
            const status = madeSection.querySelector(".made-dates-status");
            const saveMadeDate = async (date) => {{
              markBtn.disabled = true;
              addBtn.disabled = true;
              try {{
                const resp = await fetch(`/api/recipes/${{encodeURIComponent(id)}}/made-dates`, {{
                  method: "POST",
                  headers: {{ "Content-Type": "application/json" }},
                  body: JSON.stringify({{ date }})
                }});
                if (!resp.ok) throw new Error();
                await renderMadeDates(card, id);
                return true;
              }} catch {{
                status.textContent = {t.js('made_dates_save_failed')};
                return false;
              }} finally {{
                markBtn.disabled = false;
                addBtn.disabled = false;
              }}
            }};
            markBtn.addEventListener("click", () => saveMadeDate(localToday()));
            addBtn.addEventListener("click", async () => {{
              if (!dateInput.value || !dateInput.checkValidity()) {{
                status.textContent = {t.js('made_date_invalid')};
                dateInput.focus();
                return;
              }}
              if (await saveMadeDate(dateInput.value)) dateInput.value = "";
            }});
          }}
          const ratingSection = card.querySelector(".recipe-rating");
          const ratingStatus = ratingSection.querySelector(".rating-status");
          if (hosted) {{
            [".rate-up", ".rate-down"].forEach((sel) => {{
              const value = sel === ".rate-up" ? "up" : "down";
              card.querySelector(sel).onclick = async () => {{
                const next = recipeRatings.get(id) === value ? null : value;
                ratingSection.querySelectorAll("button").forEach((btn) => btn.disabled = true);
                try {{
                  const resp = await fetch(`/api/recipes/${{encodeURIComponent(id)}}/rating`, {{
                    method: "PUT",
                    headers: {{ "Content-Type": "application/json" }},
                    body: JSON.stringify({{ rating: next }})
                  }});
                  if (!resp.ok) throw new Error();
                  const data = await resp.json();
                  if (data.rating) recipeRatings.set(id, data.rating);
                  else recipeRatings.delete(id);
                  renderRating(card, id);
                  const gridRecipeCard = gridCard(id);
                  if (gridRecipeCard) renderRating(gridRecipeCard, id);
                  ratingStatus.textContent = "";
                }} catch {{
                  ratingStatus.textContent = {t.js('rating_save_failed')};
                }} finally {{
                  ratingSection.querySelectorAll("button").forEach((btn) => btn.disabled = false);
                }}
              }};
            }});
          }}
          if (updateUrl) {{
            const url = `index.html?recipe=${{encodeURIComponent(id)}}`;
            if (recipePage.open) history.replaceState({{ recipe: id }}, "", url);
            else {{ history.pushState({{ recipe: id }}, "", url); pushedRecipeUrl = true; }}
          }}
          if (!recipePage.open) recipePage.showModal();
          recipePage.scrollTop = 0;
        }};
        recipePage.addEventListener("close", () => {{
          dialog.append(form); recipePageCard.replaceChildren(); closeTypeList();
          if (!new URLSearchParams(window.location.search).has("recipe")) return;
          if (pushedRecipeUrl) {{ backPending = true; history.back(); }} else history.replaceState(null, "", "index.html");
          pushedRecipeUrl = false;
        }});
        window.addEventListener("popstate", () => {{
          backPending = false;
          const next = openAfterBack; openAfterBack = null;
          const id = new URLSearchParams(window.location.search).get("recipe");
          if (id) showRecipe(id, false);
          else {{
            pushedRecipeUrl = false;
            if (recipePage.open) recipePage.close();
            if (next) showRecipe(next);
          }}
          // Another recipe on screen: the reload waits for it to close. The Refresh's own editor reloads at once.
          if (reloadWanted && openDialog().open && recipeKey() !== reloadWanted) {{ reloadAfterEditor = reloadWanted; reloadWanted = false; }}
          reloadWhenBackDone();
        }});
        document.addEventListener("click", (event) => {{
          const link = event.target.closest("a[data-open-recipe]");
          if (!link || !link.dataset.openRecipe || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          // The popup that the Back is closing must finish closing first, so this one opens when that Back arrives.
          if (backPending) openAfterBack = link.dataset.openRecipe; else showRecipe(link.dataset.openRecipe);
        }});
        document.getElementById("close-recipe-page").addEventListener("click", () => recipePage.close());
        let importedRecipeId = null;
        try {{
          importedRecipeId = sessionStorage.getItem("cookbook-imported-recipe");
          sessionStorage.removeItem("cookbook-imported-recipe");
        }} catch {{ importedRecipeId = null; }}
        if (importedRecipeId && gridCard(importedRecipeId)) {{
          history.replaceState(null, "", "index.html");
          showRecipe(importedRecipeId);
        }} else if (selectedRecipeId) showRecipe(selectedRecipeId, false);
        if (!grid.children.length) grid.innerHTML = "<p>{t.html('no_recipes')}</p>";
        const savedScrollPosition = sessionStorage.getItem(scrollStorageKey);
        if (savedScrollPosition !== null) {{
          sessionStorage.removeItem(scrollStorageKey);
          const restoreScroll = () => window.scrollTo(0, Number(savedScrollPosition) || 0);
          requestAnimationFrame(restoreScroll);
          window.addEventListener("load", restoreScroll, {{ once: true }});
        }}
        document.getElementById("add-recipe").addEventListener("click", () => {{
          if (!hosted) return;
          openEditor({{ id: "", title: "", recipeUrl: "", sourceUrl: "", imageUrl: "", ingredients: [], instructions: "", type: "", prerequisiteId: "", notes: "", source: "unknown", added_via: "manual" }}, true);
        }});
        document.getElementById("add-ingredient").addEventListener("click", () => addIngredientRow());
        document.getElementById("cancel-recipe").addEventListener("click", () => openDialog().close());
        const importFailureText = async (resp) => {{
          const body = await resp.json().catch(() => ({{}}));
          const notFound = resp.status === 404;
          const stoppedEarly = notFound && body.code === "search_stopped_early";
          const text = stoppedEarly ? {t.js('reimport_source_not_recent')}
            : resp.status === 503 && body.code === "rate_limited" ? {t.js('reimport_source_rate_limited')}
            : {t.js('reimport_source_failed')};
          return {{ text, notFound, stoppedEarly }};
        }};
        const resolveInstagramSource = async (fullSearch = false) => {{
          const url = safeLink(sourceUrlInput.value.trim());
          if (!/instagram\\.com\\/(p|reels?)\\//.test(url)) {{ resolvedInstagram = null; return null; }}
          if (resolvedInstagram?.url === url) return resolvedInstagram.data;
          const requestedUrl = url;
          const session = editorSession;
          lookedUpUrl = url;
          offerFullSearch(null);
          let failure = {{ text: {t.js('reimport_source_failed')}, notFound: false, stoppedEarly: false }};
          saveStatus.textContent = fullSearch ? {t.js('reimport_source_full_loading')} : {t.js('reimport_source_loading')};
          try {{
            const resp = await fetch("/api/import-instagram-url", {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify(fullSearch ? {{ url, fullSearch: true }} : {{ url }}),
            }});
            if (!resp.ok) {{ failure = await importFailureText(resp); throw new Error(); }}
            const data = await resp.json();
            adoptCaption(data);
            if (session !== editorSession || editorLocked || safeLink(sourceUrlInput.value.trim()) !== requestedUrl) {{
              // Another recipe or link is open now, or a Refresh locked this one: keep the server's import in step, leave the editor alone.
              return null;
            }}
            if (data.title && !titleInput.value.trim() && !gridCard(data.id)) titleInput.value = data.title;
            // The caption is not copied into the field: an empty field already means "use the original".
            if (!idInput.value && data.caption) captionInput.placeholder = {t.js('caption_placeholder')};
            resolvedInstagram = {{ url: requestedUrl, data }};
            if (data.imageUrl) imageUrlInput.value = data.imageUrl;
            saveStatus.textContent = "";
            return data;
          }} catch {{
            if (session === editorSession && !editorLocked && safeLink(sourceUrlInput.value.trim()) === requestedUrl) {{
              resolvedInstagram = null;
              // A not-found link stays marked as looked up, so blur does not walk the profile again.
              if (!failure.notFound) lookedUpUrl = "";
              saveStatus.textContent = failure.text;
              if (failure.stoppedEarly) offerFullSearch(() => {{ instagramResolution = resolveInstagramSource(true); }});
            }}
            return null;
          }}
        }};
        sourceUrlInput.addEventListener("input", () => {{
          // A status about the previous link must not outlive this edit.
          if (lookedUpUrl) saveStatus.textContent = "";
          resolvedInstagram = null;
          lookedUpUrl = "";
          offerFullSearch(null);
          clearTimeout(instagramResolutionTimer);
          if (!/instagram\\.com\\/(p|reels?)\\//.test(sourceUrlInput.value)) return;
          instagramResolutionTimer = setTimeout(() => {{ instagramResolution = resolveInstagramSource(); }}, 400);
        }});
        sourceUrlInput.addEventListener("change", () => {{
          clearTimeout(instagramResolutionTimer);
          // Clicking the full-search button blurs this field first; the lookup must not restart and hide it.
          const url = safeLink(sourceUrlInput.value.trim());
          if (url && url === lookedUpUrl) return;
          instagramResolution = resolveInstagramSource();
        }});
        fullSearchButton.addEventListener("click", () => {{
          const run = runFullSearch;
          offerFullSearch(null);
          if (run) run();
        }});
        recipePageCard.addEventListener("input", (event) => {{
          const notes = event.target.closest(".recipe-notes textarea"); if (!notes) return;
          const card = notes.closest("[data-recipe-id]");
          if (replacedIds.has(card.dataset.recipeId)) return;
          const recipe = {{ ...recipeFromCard(gridCard(card.dataset.recipeId)), notes: notes.value }};
          card.dataset.recipe = gridCard(recipe.id).dataset.recipe = JSON.stringify(recipe);
          state.overrides[recipe.id] = recipe;
          save(card.querySelector(".recipe-notes-status"));
        }});
        recipePageCard.addEventListener("change", (event) => {{
          const select = event.target.closest(".recipe-prerequisite select"); if (!select) return;
          const card = select.closest("[data-recipe-id]");
          if (replacedIds.has(card.dataset.recipeId)) return;
          const recipe = {{ ...recipeFromCard(gridCard(card.dataset.recipeId)), prerequisiteId: select.value }};
          state.overrides[recipe.id] = recipe;
          save(card.querySelector(".prerequisite-status")); updateCard(gridCard(recipe.id), recipe); updateCard(card, recipe);
        }});
        grid.addEventListener("click", (event) => {{
          const button = event.target.closest(".edit-recipe"); if (!button) return;
          const card = button.closest("[data-recipe-id]");
          const recipe = recipeFromCard(card);
          openEditor(recipe, recipe.added_via === "manual");
        }});
        form.addEventListener("submit", async (event) => {{
          event.preventDefault();
          if (editorLocked) return;
          const existingId = idInput.value;
          const existingCard = existingId ? grid.querySelector(`[data-recipe-id="${{CSS.escape(existingId)}}"]`) : null;
          const previous = existingCard ? recipeFromCard(existingCard) : {{}};
          const typedCaption = captionInput.value;
          const captionChanged = typedCaption !== loadedCaption;
          if (captionChanged && typedCaption.length > captionLimit) {{
            showSaveStatus(saveStatus, {t.js('caption_too_long')}.replace("{{limit}}", captionLimit));
            captionInput.focus();
            return;
          }}
          let type = typeInput.value.trim() || unknownType;
          if (typeHasLink(type)) {{ refuseTypeLink(); return; }}
          const title = titleInput.value.trim();
          const recipeUrl = safeLink(recipeUrlInput.value.trim());
          const extraRecipeLinks = (previous.recipeUrls || [])
            .map((url, index) => ({{ url, name: (previous.recipeNames || [])[index] || recipeNameFromUrl(url) }}))
            .filter((link) => link.url !== previous.recipeUrl && link.url !== recipeUrl);
          const isEditingManual = existingId && previous.added_via === "manual";
          const recipeName = !existingId || isEditingManual
            ? title
            : recipeUrl === previous.recipeUrl ? previous.recipeName || "" : recipeNameFromUrl(recipeUrl);

          if (instagramResolution) await instagramResolution;
          // The type may have changed during the lookup, so it is read and checked again.
          type = typeInput.value.trim() || unknownType;
          if (typeHasLink(type)) {{ refuseTypeLink(); return; }}
          showTypeError(""); // A refused paste leaves a valid type, and this Save goes ahead.
          const sourceUrl = safeLink(sourceUrlInput.value.trim());
          const resolvedData = resolvedInstagram?.url === sourceUrl ? resolvedInstagram.data : null;
          let recipeId = existingId || resolvedData?.id || "";
          if (!existingId && hosted) {{
            if (recipeId) {{
              // The source-field lookup already imported this Instagram post.
            }} else {{
              try {{
                const createResp = await fetch("/api/recipes", {{
                  method: "POST",
                  headers: {{ "Content-Type": "application/json" }},
                  body: JSON.stringify({{ title }})
                }});
                if (!createResp.ok) {{
                  saveStatus.textContent = {t.js('recipes_save_failed')};
                  return;
                }}
                const createData = await createResp.json();
                recipeId = createData.id;
              }} catch {{
                saveStatus.textContent = {t.js('recipes_save_failed')};
                return;
              }}
            }}
          }}

          const recipe = {{
            ...previous,
            id: recipeId || `custom-${{Date.now()}}-${{Math.random().toString(16).slice(2)}}`,
            title,
            recipeUrl,
            recipeName,
            recipeUrls: [recipeUrl, ...extraRecipeLinks.map((link) => link.url)].filter(Boolean),
            recipeNames: [recipeName, ...extraRecipeLinks.map((link) => link.name)].filter(Boolean),
            sourceUrl,
            imageUrl: safeLink(imageUrlInput.value.trim()),
            ingredients: [...ingredientsEditorBody.rows].map((row) => Object.fromEntries(
              [...row.querySelectorAll("input[data-field]")].map((input) => [input.dataset.field, input.value.trim()])
            )).filter((item) => item.name || item.varieties || item.amount),
            instructions: instructionsInput.value.trim(),
            type,
            prerequisiteId: previous.prerequisiteId || "",
            notes: previous.notes || "",
            source: resolvedData?.source || previous.source || "unknown",
            sourceName: resolvedData?.sourceName || previous.sourceName || "",
            added_via: !existingId && resolvedData ? "instagram" : previous.added_via || "manual",
          }};
          setCaption(recipe, existingId ? "" : state.overrides[recipe.id]?.caption, captionChanged ? typedCaption : previous.caption);
          if (!existingId && (recipe.caption || "").length > captionLimit) {{
            showSaveStatus(saveStatus, joinedCaptionText);
            return;
          }}
          if (!recipe.title) return;
          await addTypeName(recipe.type);
          const isInstagramImportable = isEditingManual && /instagram\\.com\\/(p|reels?)\\//.test(recipe.sourceUrl || "");
          if (isInstagramImportable) {{
            if (joinedCaptionTooLong(recipe, postShortcode(recipe.sourceUrl), existingId)) {{
              showSaveStatus(saveStatus, joinedCaptionText);
              return;
            }}
            const key = recipeKey();
            if (refreshing.has(key)) return;
            refreshing.set(key, false);
            lockEditor();
            saveStatus.textContent = refreshText(false);
            const importData = await fetch("/api/import-instagram-url", {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify({{ url: recipe.sourceUrl }}),
            }}).then((resp) => resp.ok ? resp.json() : null).catch(() => null);
            if (importData) {{
              // Notes and the prerequisite are saved outside this form, also while the import runs.
              const {{ notes = "", prerequisiteId = "" }} = recipeFromCard(gridCard(existingId));
              await storeImported(key, existingId, importData, {{ ...recipe, notes, prerequisiteId }});
            }}
            refreshing.delete(key);
            if (importData) return;
            if (recipeKey() === key) unlockEditor();
          }}
          state.overrides[recipe.id] = recipe;
          if (!state.order.includes(recipe.id)) state.order.push(recipe.id);
          const saved = save(saveStatus); const card = grid.querySelector(`[data-recipe-id="${{CSS.escape(recipe.id)}}"]`); if (card) updateCard(card, recipe); else grid.append(createCard(recipe));
          grid.querySelectorAll("[data-recipe-id]").forEach((recipeCard) => updateCard(recipeCard, recipeFromCard(recipeCard)));
          applySourceFilter();
          const container = openDialog();
          if (!await saved) return;
          setTimeout(() => container.close(), 350);
        }});
        deleteButton.addEventListener("click", async () => {{
          const id = idInput.value; if (!id) return;
          const card = grid.querySelector(`[data-recipe-id="${{CSS.escape(id)}}"]`);
          const recipe = card ? recipeFromCard(card) : {{}};
          if (recipe.added_via !== "manual") return;
          deleteButton.disabled = true;
          if (hosted) {{
            try {{
              const resp = await fetch(`/api/recipes/${{encodeURIComponent(id)}}`, {{ method: "DELETE" }});
              if (!resp.ok) throw new Error();
            }} catch {{
              saveStatus.textContent = {t.js('recipes_save_failed')};
              deleteButton.disabled = false;
              return;
            }}
          }}
          delete state.overrides[id];
          state.order = state.order.filter((recipeId) => recipeId !== id);
          save(saveStatus);
          grid.querySelector(`[data-recipe-id="${{CSS.escape(id)}}"]`)?.remove();
          grid.querySelectorAll("[data-recipe-id]").forEach((c) => updateCard(c, recipeFromCard(c)));
          applySourceFilter();
          openDialog().close();
        }});
        notRecipeButton.addEventListener("click", async () => {{
          const id = idInput.value; if (!id || !baseIds.has(id)) return;
          notRecipeButton.disabled = true;
          saveStatus.textContent = {t.js('marking_not_recipe')};
          try {{
            const response = await fetch(`/api/recipes/${{encodeURIComponent(id)}}/not-recipe`, {{ method: "POST" }});
            if (!response.ok) throw new Error();
          }} catch {{
            saveStatus.textContent = {t.js('mark_failed')};
            notRecipeButton.disabled = false;
            return;
          }}
          state.order = state.order.filter((recipeId) => recipeId !== id);
          grid.querySelector(`[data-recipe-id="${{CSS.escape(id)}}"]`)?.remove();
          applySourceFilter();
          openDialog().close();
        }});
        // A reload that overtakes a popup back would reopen the popup that back closes, so it waits for the back.
        // Both hold the key of the Refresh that asks for the reload.
        let reloadWanted = false;
        const reloadWhenBackDone = () => {{
          if (!reloadWanted || backPending) return;
          reloadWanted = false;
          pendingSave.then(() => location.reload());
        }};
        const reloadWhenEditorCloses = () => {{
          if (!reloadAfterEditor || openDialog().open) return;
          reloadWanted = reloadAfterEditor;
          reloadAfterEditor = false;
          reloadWhenBackDone();
        }};
        dialog.addEventListener("close", reloadWhenEditorCloses);
        recipePage.addEventListener("close", reloadWhenEditorCloses);
        // A replacing import takes the old recipe's place, and any prerequisite that named the old id. No recipe can name itself as its prerequisite.
        const moveRecipe = (oldId, newId) => {{
          if (oldId === newId) return;
          delete state.overrides[oldId];
          state.order = state.order.filter((recipeId) => recipeId !== newId);
          const at = state.order.indexOf(oldId);
          if (at !== -1) state.order[at] = newId;
          for (const recipe of Object.values(state.overrides)) {{
            if (recipe.prerequisiteId === oldId) recipe.prerequisiteId = newId;
          }}
          if (state.overrides[newId]?.prerequisiteId === newId) state.overrides[newId].prerequisiteId = "";
          grid.querySelectorAll("[data-recipe-id]").forEach((card) => {{
            const recipe = recipeFromCard(card);
            if (recipe.prerequisiteId === oldId) card.dataset.recipe = JSON.stringify({{ ...recipe, prerequisiteId: newId }});
          }});
          if (!state.order.includes(newId)) state.order.push(newId);
        }};
        const joinedCaptionText = {t.js('caption_joined_too_long')}.replace("{{limit}}", captionLimit);
        const postShortcode = (url) => (/instagram\\.com\\/(?:p|reels?)\\/([^/?#]+)/.exec(url || "") || [])[1] || "";
        // Checked before any request, so a joined caption that is too long sends nothing. The imported id is the post's shortcode.
        const joinedCaptionTooLong = (recipe, shortcode, replacesId) => {{
          if (!shortcode) return false;
          const preview = {{ ...recipe, id: shortcode }};
          setCaption(preview, state.overrides[shortcode]?.caption, recipe.caption || captions[replacesId]);
          return (preview.caption || "").length > captionLimit;
        }};
        // Saves the edits of an import. With ``replacesId``, the same request makes the server move that manual recipe's
        // dates and rating and delete it, so a failed save leaves it as it was. Its card stays until the save worked.
        const storeImported = async (key, replacesId, data, recipe) => {{
          adoptCaption(data);
          const replaced = !!replacesId && replacesId !== data.id;
          const updated = {{ ...recipe, id: data.id, source: data.source || recipe.source || "unknown", sourceName: data.sourceName || "" }};
          const onScreen = () => openDialog().open && recipeKey() === key;
          const fail = (text) => {{
            if (onScreen()) {{ unlockEditor(); showSaveStatus(saveStatus, text); return; }}
            persistenceStatus.hidden = false;
            persistenceStatus.textContent = text;
          }};
          if (replaced) setCaption(updated, state.overrides[data.id]?.caption, recipe.caption || captions[replacesId]);
          if ((updated.caption || "").length > captionLimit) {{ fail(joinedCaptionText); return; }}
          state.overrides[data.id] = updated;
          if (replaced) {{
            // No page control may write the old id again while the replacement is being saved.
            replacedIds.add(replacesId);
            moveRecipe(replacesId, data.id);
            if (new URLSearchParams(location.search).get("recipe") === replacesId) {{ history.replaceState(null, "", "index.html"); pushedRecipeUrl = false; }}
          }}
          if (!state.order.includes(data.id)) state.order.push(data.id);
          const status = onScreen() ? saveStatus : persistenceStatus;
          if (status === persistenceStatus) persistenceStatus.hidden = false;
          if (!await save(status, replaced ? {{ id: replacesId, by: data.id }} : undefined)) {{
            replacedIds.delete(replacesId);
            const text = status.textContent;
            if (status === saveStatus) saveStatus.textContent = "";
            fail(text);
            return;
          }}
          persistenceStatus.hidden = true;
          if (replaced) gridCard(replacesId)?.remove();
          // Another recipe is open: wait until it closes. Otherwise reload now.
          if (openDialog().open && recipeKey() !== key) {{ reloadAfterEditor = key; reloadWhenEditorCloses(); }} else {{ reloadWanted = key; reloadWhenBackDone(); }}
        }};
        const reimportSource = async (fullSearch = false) => {{
          const url = sourceUrlInput.value.trim();
          if (!url) return;
          const id = idInput.value;
          const key = recipeKey();
          if (refreshing.has(key)) return;
          const body = {{ url }};
          let replacesId = "";
          const card = id ? grid.querySelector(`[data-recipe-id="${{CSS.escape(id)}}"]`) : null;
          if (card && recipeFromCard(card).added_via === "manual") {{
            replacesId = id;
          }}
          if (replacesId && joinedCaptionTooLong(recipeFromCard(card), postShortcode(url), replacesId)) {{
            saveStatus.textContent = joinedCaptionText;
            return;
          }}
          if (fullSearch) body.fullSearch = true;
          refreshing.set(key, fullSearch);
          lockEditor();
          offerFullSearch(null);
          let failure = {{ text: {t.js('reimport_source_failed')}, notFound: false, stoppedEarly: false }};
          saveStatus.textContent = refreshText(fullSearch);
          try {{
            const resp = await fetch("/api/import-instagram-url", {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify(body),
            }});
            if (!resp.ok) {{ failure = await importFailureText(resp); throw new Error(); }}
            const data = await resp.json();
            // Merge into the recipe as it is saved now, so notes or a prerequisite changed meanwhile are kept.
            await storeImported(key, replacesId, data, id ? recipeFromCard(gridCard(id)) : {{}});
            refreshing.delete(key);
          }} catch {{
            refreshing.delete(key);
            if (recipeKey() === key) {{
              unlockEditor();
              saveStatus.textContent = failure.text;
              if (failure.stoppedEarly) offerFullSearch(() => reimportSource(true));
            }}
          }}
        }};
        reimportButton.addEventListener("click", () => reimportSource());
      }})();
    </script>
    <script>{t.fill(_IMPORT_POST_SCRIPT.replace('@@import_reasons@@', _import_reasons_js(t)))}</script>
  </body>
</html>
"""


def render_notes_html(recipes: list[Recipe], favicon_href: str, locale: str = DEFAULT_LOCALE) -> str:
    """Render recipe notes on their own page, sharing cookbook database state."""

    t = Translator(locale)
    base_recipes = [
        {
            "id": recipe.id,
            "title": _title_for_recipe(recipe, {}),
            "sourceUrl": recipe.post.url if recipe.post else "",
            "recipeUrl": recipe.recipe_url,
            "imageUrl": recipe.image_url,
            "notes": "",
        }
        for recipe in recipes
    ]
    recipes_json = json.dumps(base_recipes, ensure_ascii=False).replace("</", "<\\/")
    safe_favicon_href = html.escape(favicon_href, quote=True)
    return f"""<!doctype html>
<html lang="{t.lang}" dir="{t.direction}">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{t.html('recipe_notes')}</title>
    <link rel="icon" type="image/svg+xml" href="{safe_favicon_href}" />
    <style>
      body {{ margin: 0; background: #0f1115; color: #eceef3; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
      main {{ max-width: 760px; margin: 0 auto; padding: 32px 16px 48px; }}
      a {{ color: #8db7ff; }}
      h1 {{ margin-bottom: 8px; }}
      .intro {{ color: #b5bcc9; margin-bottom: 24px; }}
      .notes-grid {{ display: grid; gap: 16px; }}
      .note-card {{ background: #171a21; border: 1px solid #2a2f3a; border-radius: 12px; padding: 16px; }}
      .note-card h2 {{ margin: 0 0 10px; font-size: 1.1rem; }}
      textarea {{ box-sizing: border-box; width: 100%; min-height: 120px; resize: vertical; border: 1px solid #3a414f; border-radius: 7px; padding: 10px 12px; background: #101218; color: #eceef3; font: inherit; }}
      .status {{ min-height: 1.25em; margin: 7px 0 0; color: #92d3a2; font-size: .9rem; }}
    </style>
  </head>
  <body>
    <main>
      <a href="index.html">{t.html('back_to_cookbook')}</a>
      <h1 id="page-title">{t.html('recipe_notes')}</h1>
      <p class="intro" id="intro">{t.html('notes_intro')}</p>
      <section class="notes-grid" id="notes-grid"></section>
    </main>
    <script>
      (async () => {{
        const storageKey = "cookbook-recipe-changes-v1";
        {_FORMAT_SCRIPT}
        const baseRecipes = {recipes_json};
        let state;
        try {{ state = JSON.parse(localStorage.getItem(storageKey) || '{{"overrides":{{}},"custom":[]}}'); }}
        catch {{ state = {{ overrides: {{}}, custom: [] }}; }}
        if (!state || typeof state !== "object") state = {{ overrides: {{}}, custom: [] }};
        state.overrides ||= {{}};
        state.custom ||= [];
        {t.fill(_RECIPE_STATE_SCRIPT)}
        const recipes = baseRecipes.map((recipe) => ({{ ...recipe, ...(state.overrides[recipe.id] || {{}}) }}));
        const grid = document.getElementById("notes-grid");
        const recipeId = new URLSearchParams(window.location.search).get("id");
        const recipe = recipes.find((candidate) => candidate.id === recipeId);
        if (!recipe) {{
          document.getElementById("page-title").textContent = {t.js('recipe_not_found')};
          document.getElementById("intro").textContent = {t.js('open_notes_hint')};
          return;
        }}
        document.title = fmt({t.js('notes_document_title')}, {{ title: recipe.title || {t.js('recipe_fallback')} }});
        document.getElementById("page-title").textContent = recipe.title || {t.js('untitled_recipe')};
        {{
          const card = document.createElement("article"); card.className = "note-card";
          const title = document.createElement("h2"); title.textContent = {t.js('notes')};
          const input = document.createElement("textarea"); input.dir = "auto"; input.maxLength = 2000;
          input.placeholder = {t.js('notes_placeholder')}; input.value = recipe.notes || "";
          const status = document.createElement("p"); status.className = "status"; status.setAttribute("aria-live", "polite");
          input.addEventListener("input", () => {{
            recipe.notes = input.value;
            state.overrides[recipe.id] = {{ ...recipe }};
            save(status);
          }});
          card.append(title, input, status); grid.append(card);
        }}
      }})();
    </script>
  </body>
</html>
"""


def render_shopping_list_html(favicon_href: str, locale: str = DEFAULT_LOCALE) -> str:
    """Render the standalone shopping-list page using the report's shared storage."""

    t = Translator(locale)
    safe_favicon_href = html.escape(favicon_href, quote=True)
    empty_count = html.escape(t.text("items_count_other").replace("{count}", "0"))
    return f"""<!doctype html>
<html lang="{t.lang}" dir="{t.direction}">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{t.html('shopping_list')}</title>
    <link rel="icon" type="image/svg+xml" href="{safe_favicon_href}" />
    <style>
      body {{ margin: 0; background: #0f1115; color: #eceef3; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
      main {{ max-width: 680px; margin: 0 auto; padding: 32px 16px 48px; }}
      .back-link {{ color: #8db7ff; }}
      .shopping-list {{ background: #f4efe6; color: #24211d; border: 1px solid #d8cbb8; border-radius: 12px; padding: 20px; margin-top: 24px; }}
      h1 {{ margin: 0; }}
      h2 {{ margin: 0 0 14px; }}
      .shopping-form {{ display: flex; gap: 8px; margin-bottom: 14px; }}
      input[type="text"] {{ min-width: 0; flex: 1; border: 1px solid #b9aa96; border-radius: 6px; padding: 10px 12px; font: inherit; }}
      .shopping-form button, .clear-purchased, .export-button {{ border: 0; border-radius: 6px; padding: 10px 14px; background: #24211d; color: #fffaf2; font: inherit; cursor: pointer; }}
      .shopping-items {{ display: grid; gap: 6px; margin-bottom: 14px; }}
      .shopping-item {{ display: flex; align-items: center; gap: 8px; padding: 8px 0; border-bottom: 1px solid #dfd4c5; }}
      .shopping-item label {{ flex: 1; overflow-wrap: anywhere; }}
      .shopping-item.done label {{ color: #83796d; text-decoration: line-through; }}
      .remove-item {{ border: 0; background: transparent; color: #9a3d35; cursor: pointer; }}
      .empty-shopping-list {{ color: #756b60; }}
      .list-footer {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; }}
      .export-actions {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 18px; }}
      .export-button:disabled {{ cursor: not-allowed; opacity: 0.5; }}
      .export-status {{ min-height: 1.4em; margin: 8px 0 0; color: #5f564c; }}
      @media (max-width: 480px) {{ .shopping-form {{ flex-wrap: wrap; }} .shopping-form button {{ flex: 1; }} }}
    </style>
  </head>
  <body>
    <main>
      <a class="back-link" href="index.html">{t.html('back_to_cookbook')}</a>
      <section class="shopping-list" aria-labelledby="shopping-list-title">
        <h1 id="shopping-list-title">{t.html('shopping_list')}</h1>
        <p>{t.html('shopping_intro')}</p>
        <form class="shopping-form" id="shopping-form">
          <input id="shopping-item-input" type="text" maxlength="120" placeholder="{t.html('shopping_placeholder')}" aria-label="{t.html('shopping_item')}" required />
          <button type="submit">{t.html('add_item')}</button>
        </form>
        <div class="shopping-items" id="shopping-items"></div>
        <p class="empty-shopping-list" id="empty-shopping-list">{t.html('list_empty')}</p>
        <div class="list-footer">
          <span id="shopping-count">{empty_count}</span>
          <button class="clear-purchased" id="clear-purchased" type="button">{t.html('clear_purchased')}</button>
        </div>
        <div class="export-actions" aria-label="{t.html('export_shopping_list')}">
          <button class="export-button" id="send-to-trello" type="button"><span>{t.html('export_to')}</span><bdi>Trello</bdi></button>
        </div>
        <p class="export-status" id="export-status" role="status" aria-live="polite"></p>
      </section>
    </main>
    <script>
      (async () => {{
        const storageKey = "cookbook-shopping-list";
        {_FORMAT_SCRIPT}
        const form = document.getElementById("shopping-form");
        const input = document.getElementById("shopping-item-input");
        const itemsElement = document.getElementById("shopping-items");
        const emptyElement = document.getElementById("empty-shopping-list");
        const countElement = document.getElementById("shopping-count");
        const clearButton = document.getElementById("clear-purchased");
        const trelloButton = document.getElementById("send-to-trello");
        const exportStatus = document.getElementById("export-status");
        const setBidiStatus = (prefix, englishText = "", suffix = "") => {{
          exportStatus.replaceChildren(prefix);
          if (englishText) {{
            const isolatedText = document.createElement("bdi");
            isolatedText.textContent = englishText;
            exportStatus.append(isolatedText);
          }}
          if (suffix) exportStatus.append(suffix);
        }};
        const hosted = location.protocol.startsWith("http");
        const backupKey = `${{storageKey}}-backup-${{Date.now()}}`;
        let items = [];
        try {{ items = JSON.parse(localStorage.getItem(storageKey) || "[]"); }} catch {{}}
        if (!Array.isArray(items)) items = [];
        let revision = 0;
        let blocked = false;
        let pendingSave = Promise.resolve();
        const save = () => {{
          const snapshot = JSON.parse(JSON.stringify(items));
          let backupSaved = true;
          try {{ localStorage.setItem(hosted ? backupKey : storageKey, JSON.stringify(snapshot)); }}
          catch {{ backupSaved = false; }}
          if (!hosted) {{
            exportStatus.textContent = backupSaved ? {t.js('saved')} : {t.js('shopping_browser_save_failed')};
            return;
          }}
          exportStatus.textContent = {t.js('saving')};
          pendingSave = pendingSave.then(async () => {{
            try {{
              if (blocked) throw new Error({t.js('shopping_reload_blocked')});
              const response = await fetch("/api/shopping-list", {{
                method: "PUT", headers: {{ "Content-Type": "application/json" }},
                body: JSON.stringify({{ items: snapshot, revision }}),
              }});
              if (!response.ok) throw new Error(response.status === 409
                ? {t.js('shopping_conflict')}
                : {t.js('shopping_save_failed')});
              revision = (await response.json()).revision;
              exportStatus.textContent = {t.js('saved')};
            }} catch (error) {{
              blocked = true;
              exportStatus.textContent = backupSaved ? error.message
                : {t.js('shopping_save_unrecoverable')};
            }}
          }});
        }};
        if (hosted) {{
          document.querySelectorAll("button, input").forEach((control) => control.disabled = true);
          try {{
            const response = await fetch("/api/shopping-list", {{ cache: "no-store" }});
            if (!response.ok) throw new Error();
            const persisted = await response.json();
            if (!Array.isArray(persisted.items) || !Number.isInteger(persisted.revision)) throw new Error();
            items = persisted.items;
            revision = persisted.revision;
            document.querySelectorAll("button, input").forEach((control) => control.disabled = false);
          }} catch {{
            exportStatus.textContent = {t.js('shopping_load_failed')};
            document.querySelectorAll("button, input").forEach((control) => control.disabled = true);
            return;
          }}
        }}
        const render = () => {{
          itemsElement.replaceChildren();
          [...items].sort((a, b) => a.name.localeCompare(b.name, {t.lang_js})).forEach((item) => {{
            const row = document.createElement("div");
            row.className = `shopping-item${{item.done ? " done" : ""}}`;
            const checkbox = document.createElement("input");
            checkbox.type = "checkbox";
            checkbox.checked = item.done;
            checkbox.setAttribute("aria-label", fmt({t.js('mark_purchased')}, {{ name: item.name }}));
            checkbox.addEventListener("change", () => {{ item.done = checkbox.checked; save(); render(); }});
            const label = document.createElement("label");
            const name = document.createElement("bdi");
            name.textContent = item.name;
            label.append(name);
            const removeButton = document.createElement("button");
            removeButton.className = "remove-item";
            removeButton.type = "button";
            removeButton.textContent = {t.js('remove')};
            removeButton.addEventListener("click", () => {{ items = items.filter((candidate) => candidate.id !== item.id); save(); render(); }});
            row.append(checkbox, label, removeButton);
            itemsElement.append(row);
          }});
          emptyElement.hidden = items.length > 0;
          countElement.textContent = items.length === 1 ? {t.js('items_count_one')} : fmt({t.js('items_count_other')}, {{ count: items.length }});
          trelloButton.disabled = items.length === 0;
        }};
        form.addEventListener("submit", async (event) => {{
          event.preventDefault();
          const name = input.value.trim();
          if (!name) return;
          items.push({{ id: `${{Date.now()}}-${{Math.random()}}`, name, done: false }});
          save();
          input.value = "";
          render();
          input.focus();
        }});
        clearButton.addEventListener("click", () => {{ items = items.filter((item) => !item.done); save(); render(); }});
        trelloButton.addEventListener("click", async () => {{
          trelloButton.disabled = true;
          setBidiStatus({t.js('exporting_to')}, "Trello", "…");
          try {{
            const response = await fetch("/api/trello/cards", {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify(items),
            }});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || {t.js('export_failed')});
            const statusText = result.action === "updated"
              ? {t.js('export_updated')}
              : {t.js('export_created')};
            setBidiStatus(statusText, "My To Do List", ". ");
            const cardLink = document.createElement("a");
            cardLink.href = result.url;
            cardLink.target = "_blank";
            cardLink.rel = "noopener noreferrer";
            cardLink.textContent = {t.js('open_card')};
            exportStatus.append(cardLink);
          }} catch (error) {{
            setBidiStatus({t.js('export_failed_to')}, "Trello", ".");
          }} finally {{
            trelloButton.disabled = items.length === 0;
          }}
        }});
        render();
      }})();
    </script>
  </body>
</html>
"""


def write_favicon(output_path: Path) -> Path:
    """Write an SVG favicon next to the output files."""

    favicon_path = output_path.with_name("favicon.svg")
    favicon_svg = """<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 64 64\">
  <defs>
    <linearGradient id=\"ig\" x1=\"0%\" y1=\"100%\" x2=\"100%\" y2=\"0%\">
      <stop offset=\"0%\" stop-color=\"#f58529\"/>
      <stop offset=\"45%\" stop-color=\"#dd2a7b\"/>
      <stop offset=\"100%\" stop-color=\"#515bd4\"/>
    </linearGradient>
  </defs>
  <rect x=\"2\" y=\"2\" width=\"60\" height=\"60\" rx=\"16\" fill=\"url(#ig)\"/>
  <circle cx=\"32\" cy=\"32\" r=\"13\" fill=\"none\" stroke=\"white\" stroke-width=\"5\"/>
  <circle cx=\"46\" cy=\"18\" r=\"3.5\" fill=\"white\"/>
</svg>
"""
    favicon_path.write_text(favicon_svg, encoding="utf-8")
    return favicon_path
