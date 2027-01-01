"""Unit tests for cookbook HTML report rendering."""

from __future__ import annotations

import json
import re
import unittest

import pytest

from cookbook.i18n import Translator as get_translator
from cookbook.models import Post, Recipe
from cookbook.site_pages import (
    _recipe_name_from_url,
    _title_for_recipe,
    render_html,
    render_notes_html,
    render_shopping_list_html,
)


def make_recipe(**overrides: object) -> Recipe:
    """Build a representative recipe (with an attached post), allowing fields to be replaced."""

    values: dict[str, object] = {
        "id": "recipe-1",
        "url": "https://www.instagram.com/p/recipe-1/",
        "image_url": "https://images.example/recipe.jpg",
        "caption": "Caption title\nMore details",
        "timestamp_utc": "2026-08-24T12:00:00Z",
        "typename": "GraphImage",
        "is_video": False,
        "title": "Saved title",
        "recipe_url": "https://recipes.example/primary",
        "recipe_name": "",
        "source": "lizapanelim",
    }
    values.update(overrides)
    recipe_id = values.pop("id")
    url = values.pop("url")
    typename = values.pop("typename")
    is_video = values.pop("is_video")
    recipe = Recipe(id=recipe_id, **values)  # type: ignore[arg-type]
    if url:
        recipe.post = Post(shortcode=recipe_id, url=url, typename=typename, is_video=is_video)
    return recipe


class RecipeDataTests(unittest.TestCase):
    def test_recipe_name_is_derived_from_encoded_url_slug(self) -> None:
        self.assertEqual(
            _recipe_name_from_url(
                "https://example.com/%D7%A4%D7%90%D7%99-%D7%AA%D7%A4%D7%95%D7%97%D7%99%D7%9D/"
            ),
            "פאי תפוחים",
        )

    def test_title_precedence_is_item_sidecar_caption_then_empty(self) -> None:
        self.assertEqual(
            _title_for_recipe(make_recipe(title=" Item title "), {"recipe-1": "Sidecar"}),
            "Item title",
        )
        self.assertEqual(
            _title_for_recipe(make_recipe(title=""), {"recipe-1": " Sidecar title "}),
            "Sidecar title",
        )
        self.assertEqual(
            _title_for_recipe(make_recipe(title="", caption="\n Caption title \nBody"), {}),
            "Caption title",
        )
        self.assertEqual(_title_for_recipe(make_recipe(title="", caption=" \n "), {}), "")

    def test_caption_title_is_cut_to_the_title_limit(self) -> None:
        self.assertEqual(_title_for_recipe(make_recipe(title="", caption="א" * 200), {}), "א" * 160)


class RenderHtmlTests(unittest.TestCase):
    def test_renders_base_recipe_data_as_json(self) -> None:
        recipe = make_recipe(
            id='recipe"<&',
            title='Pasta "special" <hot>',
            image_url="https://images.example/item?a=1&b=2",
        )

        document = render_html([recipe], "favicon.svg")
        expected_data = json.dumps(
            {
                "id": recipe.id,
                "title": recipe.title,
                "sourceUrl": recipe.post.url,
                "source": recipe.source,
                "sourceName": recipe.source_name,
                "recipeUrl": recipe.recipe_url,
                "recipeName": "primary",
                "recipeUrls": [recipe.recipe_url],
                "recipeNames": ["primary"],
                "imageUrl": recipe.image_url,
                "ingredients": [],
                "instructions": "",
                "prerequisiteId": "",
                "notes": "",
                "added_via": "instagram",
            },
            ensure_ascii=False,
        )
        expected_script_data = expected_data.replace("<", "\\u003c")

        self.assertIn(f"const baseRecipes = [{expected_script_data}]", document)
        self.assertNotIn('<hot>', document)

    def test_captions_are_kept_out_of_base_recipes_and_escaped(self) -> None:
        recipe = make_recipe(caption="First\r\n<b>x</b> </script>")

        document = render_html([recipe], "favicon.svg")

        captions_line = re.search(r"const captions = Object.assign\(Object.create\(null\), (.*)\);\n", document).group(1)
        base_line = re.search(r"const baseRecipes = (.*);\n", document).group(1)
        self.assertEqual(json.loads(captions_line), {recipe.id: recipe.caption})
        self.assertNotIn("</script>", captions_line)
        self.assertNotIn("<b>", captions_line)
        self.assertNotIn("First", base_line)
        self.assertIn("const captionLimit = 10000;", document)

    def test_caption_field_has_no_maxlength(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        field = re.search(r'<textarea id="recipe-caption"[^>]*>', document).group(0)
        self.assertNotIn("maxlength", field)

    def test_notes_page_keeps_captions_out_of_base_recipes(self) -> None:
        document = render_notes_html([make_recipe(caption="Original caption")], "favicon.svg")

        self.assertNotIn("Original caption", document)

    def test_blank_recipe_url_yields_no_recipe_links(self) -> None:
        document = render_html([make_recipe(recipe_url="")], "favicon.svg")

        self.assertIn('"recipeUrl": "", "recipeName": "", "recipeUrls": [], "recipeNames": []', document)

    def test_renders_recipe_editor_controls_and_persistence_wiring(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        for fragment in (
            'id="add-recipe"',
            'id="recipe-dialog"',
            'id="recipe-form"',
            'id="recipe-title"',
            'id="recipe-url"',
            'id="source-url"',
            'id="image-url"',
            'id="ingredients-editor-body"',
            'id="add-ingredient"',
            'id="recipe-instructions"',
            'id="delete-recipe"',
            'class="edit-recipe"',
            'const storageKey = "cookbook-recipe-changes-v1"',
            "localStorage.setItem(hosted ? backupKey : storageKey, JSON.stringify(snapshot))",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, document)

        self.assertIn('ingredients: [...ingredientsEditorBody.rows].map', document)
        self.assertIn('instructions: instructionsInput.value.trim()', document)
        self.assertIn('<table class="ingredients-table"><thead><tr><th scope="col">Name</th><th scope="col">Preferred varieties</th><th scope="col">Amount</th>', document)
        self.assertIn('const normalizeIngredients = (value)', document)
        self.assertIn('const addIngredientRow = (ingredient = {})', document)
        self.assertIn('cell.textContent = value', document)
        self.assertIn('ingredientsBox.hidden = false', document)
        self.assertIn(': [{ name: "", varieties: "", amount: "" }]', document)
        self.assertIn(r'.split(/\r?\n/)', document)
        self.assertIn('<details class="recipe-disclosure recipe-notes"><summary>Notes</summary><textarea dir="auto" aria-label="Recipe notes"></textarea>', document)
        self.assertIn('.edit-recipe { display: block; margin: 0 0 10px; margin-inline-end: auto; padding: 0; background: transparent; color: #8db7ff;', document)
        self.assertIn('<h3>Instructions</h3><pre dir="auto"></pre>', document)
        self.assertIn('<details class="recipe-disclosure recipe-prerequisite-panel"><summary>Requires preparing</summary><div class="recipe-prerequisite"><select aria-label="Requires preparing">', document)
        self.assertIn('class="prerequisite-link">Go to recipe</a>', document)
        self.assertIn('`index.html?recipe=${encodeURIComponent(prerequisiteSelect.value)}`', document)
        self.assertIn('.recipe-prerequisite { display: flex; align-items: center;', document)
        self.assertIn('event.target.closest(".recipe-prerequisite select")', document)
        self.assertIn('prerequisiteId: select.value', document)

    def test_recipe_popup_tucks_secondary_sections_into_collapsed_disclosures(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn('<details class="recipe-disclosure recipe-notes">', document)
        self.assertIn('<details class="recipe-disclosure recipe-prerequisite-panel">', document)
        self.assertIn('<details class="recipe-disclosure made-dates-history">', document)
        self.assertIn('<div class="recipe-quick-actions" hidden>', document)
        self.assertIn(".grid .recipe-prerequisite-panel,", document)
        self.assertIn(".grid .recipe-quick-actions,", document)
        self.assertIn('<span class="made-dates-count"></span>', document)
        self.assertIn('card.querySelector(".recipe-notes").open', document)
        self.assertIn('card.querySelector(".recipe-quick-actions").hidden = !hosted', document)
        template_start = document.find("card.innerHTML = '")
        template_end = document.find('<div class="card-image"></div>', template_start)
        template = document[template_start:template_end]
        self.assertFalse(re.search(r"<details[^>]*\sopen", template))

    def test_recipe_link_shows_the_linked_recipe_name(self) -> None:
        document = render_html(
            [make_recipe(recipe_url="https://example.com/roasted-vegetables/")],
            "favicon.svg",
        )

        self.assertIn('"recipeName": "roasted vegetables"', document)
        self.assertIn(".recipe-links { display: grid; gap: 5px;", document)
        self.assertIn('class="card-meta" aria-label="Recipe links"', document)
        self.assertIn(".recipe-notes { margin: 14px 0;", document)

    def test_recipe_link_prefers_the_page_title_when_available(self) -> None:
        document = render_html(
            [
                make_recipe(
                    recipe_url="https://example.com/avocado-salad/",
                    recipe_name="סלט אבוקדו הכל וסלט סלק לזלול!",
                )
            ],
            "favicon.svg",
        )

        self.assertIn('"recipeName": "סלט אבוקדו הכל וסלט סלק לזלול!"', document)
        self.assertIn('const target = `cookbook-recipe-${recipe.id}', document)

    def test_each_recipe_links_to_its_own_notes_page(self) -> None:
        cookbook = render_html([make_recipe()], "favicon.svg")
        notes = render_notes_html([make_recipe()], "favicon.svg")

        self.assertIn('event.target.closest(".recipe-notes textarea")', cookbook)
        self.assertIn('notes: notes.value', cookbook)
        self.assertNotIn('id="recipe-notes"', cookbook)
        self.assertIn('const scrollStorageKey = "cookbook-main-scroll-position"', cookbook)
        self.assertIn("window.scrollTo(0, Number(savedScrollPosition) || 0)", cookbook)
        self.assertIn("<title>Recipe notes</title>", notes)
        self.assertIn('class="notes-grid"', notes)
        self.assertIn('new URLSearchParams(window.location.search).get("id")', notes)
        self.assertIn('candidate.id === recipeId', notes)
        self.assertIn('input.dir = "auto"', notes)
        self.assertIn('localStorage.setItem(hosted ? backupKey : storageKey, JSON.stringify(snapshot))', notes)

    def test_renders_empty_title_element_so_existing_card_can_be_edited(self) -> None:
        document = render_html([make_recipe(title="", caption="")], "favicon.svg")

        self.assertIn('<header class="card-header"><h2 class="card-title" dir="auto"><a class="recipe-detail-link"></a></h2>', document)
        self.assertIn('"id": "recipe-1", "title": ""', document)

    def test_main_cards_open_the_recipe_in_a_popup(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn('<dialog class="recipe-page" id="recipe-page">', document)
        self.assertIn('.grid .recipe-ingredients,', document)
        self.assertIn('.card-image { width: min(220px, 100%); aspect-ratio: 1 / 1; }', document)
        self.assertIn('.card-image a { display: block; width: 100%; height: 100%; }', document)
        self.assertIn(
            '.card-image img { width: 100%; height: 100%; max-height: none; margin: 0; object-fit: cover; }',
            document,
        )
        self.assertIn('.recipe-page .recipe-form { margin-top: 16px;', document)
        self.assertIn('const detailUrl = `index.html?recipe=${encodeURIComponent(recipe.id)}`', document)
        self.assertIn('if (selectedRecipeId) showRecipe(selectedRecipeId, false)', document)
        self.assertNotIn('class="back-to-cookbook"', document)

    def test_existing_and_custom_recipes_use_the_same_card_factory(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn("const recipesById = new Map(allRecipes()", document)
        self.assertIn("state.order.forEach((id) => { const recipe = recipesById.get(id); if (recipe) grid.append(createCard(recipe)); })", document)

    def test_new_recipes_are_appended_to_the_shared_collection_order(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn("if (!state.order.includes(recipe.id)) state.order.push(recipe.id)", document)
        self.assertIn("else grid.append(createCard(recipe))", document)

    def test_custom_recipe_link_uses_the_entered_title_not_the_url_filename(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn('const isEditingManual = existingId && previous.added_via === "manual"', document)
        self.assertIn("const recipeName = !existingId || isEditingManual", document)
        self.assertIn("? title", document)

    def test_empty_report_still_contains_add_recipe_interface(self) -> None:
        document = render_html([], "favicon.svg")

        self.assertIn("<p>No recipes found.</p>", document)
        self.assertIn('id="add-recipe"', document)
        self.assertIn('id="recipe-dialog"', document)

    def test_shopping_list_link_stays_available_while_scrolling(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn('class="shopping-list-link" href="shopping_list.html"', document)
        self.assertIn(".shopping-list-link {", document)
        self.assertIn("position: fixed;", document)

    def test_file_image_links_are_mapped_to_http_assets_after_migration(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn('url.protocol === "file:" && window.location.protocol.startsWith("http")', document)
        self.assertIn('["/lizapanelim_posts_assets/", "/recipes/"]', document)
        self.assertIn("`${window.location.origin}${url.pathname.slice", document)

    def test_search_uses_type_and_source_dropdowns_that_filter_immediately(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn('id="search-type"', document)
        self.assertIn('id="search-source"', document)
        self.assertNotIn('חיפוש</button>', document)
        self.assertIn('id="recipe-type"', document)
        self.assertNotIn('id="source-filter"', document)
        self.assertIn('searchForm.addEventListener("change", applySourceFilter)', document)
        self.assertIn('const unknownType = "לא ידוע"', document)
        self.assertIn("let type = typeInput.value.trim() || unknownType;", document)
        self.assertIn('role="combobox"', document)
        self.assertNotIn('<select id="recipe-type"', document)
        self.assertIn("typeNames.push(name)", document)
        self.assertIn('const types = knownTypes("");', document)
        self.assertIn('typeNames = (await response.json()).map((type) => type.name)', document)
        self.assertIn('event.key === "Enter"', document)

    def test_base_recipe_source_is_passed_through_from_the_recipe_unchanged(self) -> None:
        document = render_html(
            [make_recipe(id="other-site-recipe", source="unknown")],
            "favicon.svg",
        )

        self.assertIn('"id": "other-site-recipe", "title": "Saved title", "sourceUrl": "https://www.instagram.com/p/recipe-1/", "source": "unknown"', document)

    def test_custom_recipes_default_to_the_unknown_source_bucket(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn('openEditor({ id: "", title: "", recipeUrl: "", sourceUrl: "", imageUrl: "", ingredients: [], instructions: "", type: "", prerequisiteId: "", notes: "", source: "unknown", added_via: "manual" }, true)', document)
        self.assertIn('source: resolvedData?.source || previous.source || "unknown"', document)

    def test_unknown_type_sorts_last_in_type_filter_dropdown(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn(
            "a === unknownType ? 1 : b === unknownType ? -1 : a.localeCompare(b",
            document,
        )

    def test_unknown_source_sorts_last_in_source_filter_dropdown(self) -> None:
        document = render_html([make_recipe()], "favicon.svg")

        self.assertIn(
            'a === "unknown" ? 1 : b === "unknown" ? -1 : a.localeCompare(b)',
            document,
        )

    def test_shopping_list_displays_items_alphabetically(self) -> None:
        document = render_shopping_list_html("favicon.svg")
        self.assertIn('a.name.localeCompare(b.name, "en")', document)

    def test_shopping_list_can_be_sent_to_trello(self) -> None:
        document = render_shopping_list_html("favicon.svg")

        self.assertNotIn('id="share-list"', document)
        self.assertIn('id="send-to-trello"', document)
        self.assertIn('<span>Export to </span><bdi>Trello</bdi>', document)
        self.assertNotIn("navigator.share", document)
        self.assertIn('fetch("/api/trello/cards"', document)
        self.assertIn('setBidiStatus(statusText, "My To Do List", ". ")', document)
        self.assertIn('setBidiStatus("Exporting the shopping list to ", "Trello", "…")', document)
        self.assertNotIn("https://trello.com/add-card?", document)
        self.assertIn('fetch("/api/shopping-list"', document)
        self.assertIn('method: "PUT"', document)


if __name__ == "__main__":
    unittest.main()


def test_recipe_save_feedback_is_local_and_temporary() -> None:
    cookbook = render_html([make_recipe()], "favicon.svg")
    notes = render_notes_html([make_recipe()], "favicon.svg")
    for document in (cookbook, notes):
        assert f'report({get_translator().js("saved")}, true)' in document
        assert 'clearTimeout(target.saveTimer)' in document
        assert 'statusVersions.get(target) === version' in document
        assert 'persistenceStatus.hidden = true' in document
        assert 'Saved to database.' not in document
    assert 'save(card.querySelector(".recipe-notes-status"))' in cookbook
    assert 'save(card.querySelector(".prerequisite-status"))' in cookbook
    assert 'const saved = save(saveStatus)' in cookbook
    assert 'if (!await saved) return' in cookbook
    assert 'grid.append(createCard(recipesById.get(id))));\n        save();' not in cookbook
    assert 'save(status)' in notes


def test_local_photo_url_is_never_overridden_by_stale_cdn_url() -> None:
    # A locally-cached photo URL must win even when state.overrides stores an
    # expired Instagram CDN imageUrl for the same recipe.
    recipe = make_recipe(image_url="recipes/photos/r1")
    document = render_html([recipe], "favicon.svg")

    assert 'imageUrl: recipe.imageUrl.startsWith("recipes/photos/") ? recipe.imageUrl : (state.overrides[recipe.id]?.imageUrl || recipe.imageUrl)' in document


def test_made_filter_is_present_in_the_recipe_grid() -> None:
    """The made filter dropdown is rendered and has the necessary JavaScript."""
    document = render_html([make_recipe()], "favicon.svg")

    # Check that the made filter select and label are present
    assert 'id="search-made-control" hidden' in document
    assert 'id="search-made" disabled' in document
    assert 'value="all"' in document.split('id="search-made"')[1].split('</select>')[0]
    assert 'value="made"' in document.split('id="search-made"')[1].split('</select>')[0]
    assert 'value="not_made"' in document.split('id="search-made"')[1].split('</select>')[0]

    # Check for English labels
    assert "Yes" in document  # filter_made
    assert "No" in document  # filter_not_made

    # Check that the JavaScript sets up the made filter
    assert "const searchMade = document.getElementById(\"search-made\")" in document
    assert "const madeRecipeIds = new Set()" in document
    assert "madeRecipeIds.has(recipe.id)" in document
    assert 'fetch("/api/made-recipes"' in document
    assert "searchMade.disabled = false" in document


def test_rating_badge_is_rendered_and_visible_in_grid() -> None:
    """Cards get a rating badge, the popup gets the rating controls, and the grid hides only the controls."""
    document = render_html([make_recipe()], "favicon.svg")

    assert 'class="rating-badge"' in document
    assert 'class="recipe-rating"' in document
    assert 'fetch("/api/recipe-ratings"' in document
    assert "const recipeRatings = new Map();" in document

    # The grid hides the popup controls but keeps the badge visible.
    grid_rule = document.split(".grid .edit-recipe { display: none; }")[0]
    grid_selectors = grid_rule[grid_rule.rindex(".grid .card-meta,"):]
    assert ".grid .recipe-quick-actions," in grid_selectors
    assert "rating-badge" not in grid_selectors

    # Ratings are loaded separately, so recipe objects never carry one.
    base_recipes_line = next(line for line in document.splitlines() if "const baseRecipes =" in line)
    assert '"rating"' not in base_recipes_line


@pytest.mark.parametrize("locale", ["en", "he"])
def test_made_dates_section_offers_other_date_input_without_a_today_cap(locale: str) -> None:
    """Other date accepts any past or future date in every locale, so no today cap is rendered."""
    translator = get_translator(locale)
    document = render_html([make_recipe()], "favicon.svg", locale=locale)

    assert '<details class="recipe-disclosure made-date-other"' in document
    assert 'class="made-date-input" max="9999-12-31"' in document
    assert f'aria-label="{translator.html("made_date_input")}"' in document
    assert 'class="add-made-date"' in document
    script = next(part for part in document.split("<script>") if "renderMadeDates" in part)
    assert "confirm-remove-made-date" in script
    assert "max = localToday" not in document
