"""User-interface strings for the generated pages, keyed by locale.

Only UI chrome lives here. Recipe titles, ingredients, notes and other user
data are stored and rendered in whatever language they were written in.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_LOCALE = "en"

_HEBREW: dict[str, str] = {
    "app_title": "ספר מתכונים",
    "saved": "נשמר.",
    "saving": "שומר…",
    # Cookbook page.
    "add_recipe": "הוסף מתכון",
    "add_recipe_title": "הוספת מתכון",
    "edit_recipe": "עריכת המתכון",
    "import_new_posts": "ייבוא פוסטים חדשים",
    "import_starting": "מתחיל ייבוא…",
    "import_running": "בודק את הפרופיל לפוסטים חדשים. ייבוא ראשון של פרופיל גדול יכול להימשך כשעתיים.",
    "import_reviewed": "פוסטים שנבדקו: {count}",
    "import_progress": "התקדמות הייבוא",
    "import_empty": "אין פוסטים חדשים לייבוא.",
    "import_incomplete": "הייבוא הופסק לפני שהסתיים. פוסטים שכבר יובאו נשמרים. נסו שוב מאוחר יותר.",
    "import_incomplete_reason": "הייבוא הופסק לפני שהסתיים. פוסטים שכבר יובאו נשמרים. סיבה: {reason} נסו שוב מאוחר יותר.",
    "import_failed": "הייבוא נכשל. בדקו את אסימון הגישה לאינסטגרם ונסו שוב.",
    "import_timeout": "הייבוא חרג ממגבלת הזמן. פוסטים שכבר יובאו נשמרים. נסו שוב מאוחר יותר.",
    "import_error": "לא ניתן היה לסיים את הייבוא. רעננו את ספר המתכונים לפני שתנסו שוב.",
    "import_status_unavailable": "לא ניתן לבדוק את מצב הייבוא. מתחבר מחדש…",
    "import_reviewed_of": "פוסטים שנבדקו: {count} מתוך {total}",
    "import_imported": "יובאו: {count}",
    "import_waiting": "אינסטגרם ביקשה להאט. הייבוא ימשיך אוטומטית בעוד כ-{minutes} דקות.",
    "import_reason_token_missing": "אסימון הגישה לאינסטגרם לא הוגדר. הוסיפו אותו לקובץ ההגדרות המקומי לפי מדריך ההגדרה.",
    "import_reason_token_invalid": "אסימון הגישה לאינסטגרם אינו תקין, או שפג תוקפו או בוטל. עיינו במדריך ההגדרה.",
    "import_reason_permission_missing": "לאסימון הגישה אין את ההרשאה הנדרשת לקריאת הפרופיל. עיינו במדריך ההגדרה.",
    "import_reason_no_account": "אסימון הגישה אינו מקושר לחשבון מקצועי באינסטגרם. עיינו במדריך ההגדרה.",
    "import_reason_profile_unavailable": "לא ניתן לקרוא את פרופיל האינסטגרם שהוגדר. הפרופיל חייב להיות ציבורי וחשבון מקצועי. עיינו במדריך ההגדרה.",
    "import_reason_rate_limited": "אינסטגרם עדיין מגבילה את מספר הבקשות. נסו שוב מאוחר יותר.",
    "import_reason_unavailable": "לא ניתן להגיע לאינסטגרם כרגע. נסו שוב מאוחר יותר.",
    "import_reason_paging_stalled": "אינסטגרם החזירה רצף עמודים לא צפוי. נסו שוב מאוחר יותר.",
    "import_reason_api_error": "אינסטגרם החזירה תגובה לא צפויה. עיינו במדריך ההגדרה ונסו שוב מאוחר יותר.",
    "import_refresh": "רענון ספר המתכונים",
    "back_to_all_recipes": "חזרה לכל המתכונים",
    "shopping_list": "רשימת הקניות",
    "shopping_list_open": "פתיחת רשימת הקניות",
    "search_recipes": "חיפוש מתכונים",
    "filter_type": "סוג",
    "filter_source": "מקור",
    "filter_all": "הכל",
    "filter_made_label": "הכנתי",
    "filter_made": "כן",
    "filter_not_made": "לא",
    "source_unknown": "לא ידוע",
    "no_filter_results": "אין מתכונים התואמים לסינון.",
    "no_recipes": "לא נמצאו מתכונים.",
    "recipe_name": "שם המתכון",
    "recipe_type": "סוג מתכון",
    "recipe_type_placeholder": "בחרו סוג או הקלידו סוג חדש ולחצו Enter",
    "recipe_types": "סוגי מתכונים",
    "type_add": 'הוספת "{name}"',
    "type_link_refused": "סוג מתכון לא יכול להכיל קישור. בחרו סוג קיים או הקלידו שם אחר. דבר לא נשמר.",
    "recipe_link": "קישור למתכון",
    "source_link": "קישור למקור",
    "image_link": "קישור לתמונה",
    "ingredients": "מצרכים",
    "ingredient_name": "שם",
    "ingredient_varieties": "זנים מועדפים",
    "ingredient_amount": "כמות",
    "ingredient_actions": "פעולות",
    "add_ingredient": "הוספת מצרך",
    "remove_ingredient": "מחיקת מצרך",
    "instructions": "הוראות הכנה",
    "instructions_placeholder": "הקלידו כאן את הוראות ההכנה...",
    "caption": "כיתוב",
    "caption_placeholder": "השאירו ריק כדי להשתמש בכיתוב המקורי מאינסטגרם.",
    "caption_too_long": "הכיתוב ארוך מדי. קצרו אותו ל־{limit} תווים לכל היותר. דבר לא נשמר.",
    "caption_joined_too_long": "למתכון המיובא כבר יש כיתוב ערוך, ויחד הכיתובים ארוכים מ־{limit} תווים. קצרו את הכיתוב ושמרו.",
    "not_recipe": "לא מתכון",
    "reimport_source": "עדכון מקור מאינסטגרם",
    "reimport_source_loading": "מעדכן…",
    "reimport_source_failed": "לא ניתן לייבא פוסט זה. ניתן לייבא רק פוסטים מהפרופיל של הספר. נסו שוב מאוחר יותר.",
    "reimport_source_rate_limited": "הגעתם למגבלת הבקשות השעתית של אינסטגרם. נסו שוב בעוד כשעה.",
    "reimport_source_not_recent": "הפוסט לא נמצא בין הפוסטים החדשים בפרופיל. אפשר לשמור את המתכון עם הקישור, או לחפש בכל הפרופיל. חיפוש מלא יכול להימשך כמה דקות ולנצל את מגבלת הבקשות השעתית של אינסטגרם.",
    "reimport_source_full_search": "חיפוש בכל הפרופיל",
    "reimport_source_full_loading": "מחפש בכל הפרופיל. החיפוש יכול להימשך כמה דקות…",
    "delete": "מחיקה",
    "cancel": "ביטול",
    "save": "שמירה",
    "recipe_links": "קישורים למתכון",
    "recipes": "מתכונים",
    "prerequisite": "דרוש הכנה של",
    "to_recipe": "למתכון",
    "no_prerequisite": "לא נדרש מתכון נוסף",
    "notes": "הערות",
    "recipe_notes": "הערות למתכון",
    "instagram": "אינסטגרם",
    "recipe_details": "פרטי המתכון: {title}",
    "marking_not_recipe": "מסמן כלא מתכון…",
    "mark_failed": "לא ניתן לסמן את הפוסט. נסו שוב.",
    "recipes_reload_blocked": "יש לרענן את הדף לפני שמירה נוספת. גיבוי הדפדפן נשמר.",
    "recipes_conflict": "המתכונים שונו בלשונית אחרת. יש לרענן את הדף לפני השמירה. גיבוי הדפדפן נשמר.",
    "recipes_save_failed": "השמירה במסד הנתונים נכשלה. גיבוי הדפדפן נשמר. יש לרענן את הדף ולנסות שוב.",
    "recipes_load_failed": "לא ניתן לטעון את המתכונים. יש לרענן את הדף ולנסות שוב; נתוני הדפדפן נשמרו.",
    "recipes_browser_save_failed": "לא ניתן לשמור בדפדפן זה.",
    "recipes_save_unrecoverable": "השמירה נכשלה וגיבוי הדפדפן אינו זמין. השאירו את הדף פתוח והעתיקו את השינויים.",
    # Made dates.
    "made_dates": "הכנתי בתאריכים",
    "mark_made": "הכנתי היום",
    "made_never": "עדיין לא הוכן.",
    "remove_made_date": "הסרת התאריך {date}",
    "made_other_date": "תאריך אחר",
    "made_date_input": "תאריך ההכנה",
    "add_made_date": "הוספת תאריך",
    "made_date_invalid": "בחרו תאריך תקין.",
    "confirm_remove_made_date": "אישור הסרת התאריך {date}",
    "made_dates_load_failed": "לא ניתן לטעון את תאריכי ההכנה.",
    "made_dates_save_failed": "לא ניתן לעדכן את תאריכי ההכנה. נסו שוב.",
    "rating": "דירוג",
    "rate_up": "אהבתי",
    "rate_down": "לא אהבתי",
    "rated_up": "דירוג: אהבתי",
    "rated_down": "דירוג: לא אהבתי",
    "rating_save_failed": "לא ניתן לשמור את הדירוג. נסו שוב.",
    # Notes page.
    "back_to_cookbook": "חזרה לספר המתכונים",
    "notes_intro": "ההערות נשמרות אוטומטית.",
    "recipe_not_found": "המתכון לא נמצא",
    "open_notes_hint": "יש לפתוח הערות מכרטיס מתכון בספר המתכונים.",
    "notes_document_title": "{title} – הערות",
    "recipe_fallback": "מתכון",
    "untitled_recipe": "מתכון ללא שם",
    "notes_placeholder": "הוסיפו טיפים להכנה, תחליפים או הערות נוספות...",
    # Shopping-list page.
    "shopping_intro": "הוסיפו פריטים, סמנו אותם כשנקנו, והרשימה תישמר בדפדפן זה.",
    "shopping_placeholder": "הוסיפו פריט...",
    "shopping_item": "פריט ברשימת הקניות",
    "add_item": "הוספת פריט",
    "list_empty": "הרשימה ריקה.",
    "items_count_one": "פריט אחד",
    "items_count_other": "{count} פריטים",
    "clear_purchased": "ניקוי פריטים שנקנו",
    "export_shopping_list": "ייצוא רשימת הקניות",
    "mark_purchased": "סימון {name} כנקנה",
    "remove": "הסרה",
    "export_to": "ייצוא ל־",
    "exporting_to": "מייצא את רשימת הקניות ל־",
    "export_updated": "הכרטיס הקיים עודכן בבורד ",
    "export_created": "כרטיס חדש נוצר בבורד ",
    "open_card": "פתיחת הכרטיס",
    "export_failed_to": "לא ניתן היה לייצא את הרשימה ל־",
    "export_failed": "הייצוא ל־Trello נכשל",
    "shopping_reload_blocked": "יש לרענן את הדף לפני שמירה נוספת; גיבוי הדפדפן נשמר.",
    "shopping_conflict": "רשימת הקניות שונתה בלשונית אחרת. יש לרענן את הדף לפני השמירה; גיבוי הדפדפן נשמר.",
    "shopping_save_failed": "השמירה במסד הנתונים נכשלה. יש לרענן את הדף ולנסות שוב; גיבוי הדפדפן נשמר.",
    "shopping_browser_save_failed": "השמירה בדפדפן נכשלה. השאירו את הדף פתוח והעתיקו את הרשימה.",
    "shopping_save_unrecoverable": "השמירה נכשלה וגיבוי הדפדפן אינו זמין. השאירו את הדף פתוח והעתיקו את הרשימה.",
    "shopping_load_failed": "לא ניתן לטעון את רשימת הקניות. יש לרענן את הדף ולנסות שוב; נתוני הדפדפן נשמרו.",
}

_ENGLISH: dict[str, str] = {
    "app_title": "Cookbook",
    "saved": "Saved.",
    "saving": "Saving…",
    # Cookbook page.
    "add_recipe": "Add recipe",
    "add_recipe_title": "Add recipe",
    "edit_recipe": "Edit recipe",
    "import_new_posts": "Import new posts",
    "import_starting": "Starting import…",
    "import_running": "Checking the configured profile for new posts. The first import of a large profile can take a couple of hours.",
    "import_reviewed": "Posts reviewed: {count}",
    "import_progress": "Import progress",
    "import_empty": "No new posts to import.",
    "import_incomplete": "The import stopped before it finished. Posts already imported are kept. Please try again later.",
    "import_incomplete_reason": "The import stopped before it finished. Posts already imported are kept. Reason: {reason} Please try again later.",
    "import_failed": "Import failed. Check the Instagram access token, then try again.",
    "import_timeout": "The import ran past its time limit. Posts already imported are kept. Please try again later.",
    "import_error": "Unable to finish the import. Refresh the cookbook before retrying.",
    "import_status_unavailable": "Unable to check import status. Reconnecting…",
    "import_reviewed_of": "Posts reviewed: {count} of {total}",
    "import_imported": "Imported: {count}",
    "import_waiting": "Instagram asked us to slow down. Continuing automatically in about {minutes} min.",
    "import_reason_token_missing": "INSTAGRAM_API_TOKEN is not set. Add it to .env as described in INSTAGRAM_API.md.",
    "import_reason_token_invalid": "INSTAGRAM_API_TOKEN is not a valid access token, or it has expired or been revoked. See INSTAGRAM_API.md.",
    "import_reason_permission_missing": "The access token does not have the permission needed to read the profile. See INSTAGRAM_API.md.",
    "import_reason_no_account": "The access token is not linked to an Instagram professional account. See INSTAGRAM_API.md.",
    "import_reason_profile_unavailable": "The configured Instagram profile could not be read. It must be a public professional account. See INSTAGRAM_API.md.",
    "import_reason_rate_limited": "Instagram's rate limit is still in effect. Try again later.",
    "import_reason_unavailable": "Instagram could not be reached. Try again later.",
    "import_reason_paging_stalled": "Instagram returned an unexpected page sequence. Try again later.",
    "import_reason_api_error": "Instagram returned an unexpected response. See INSTAGRAM_API.md, then try again later.",
    "import_refresh": "Refresh cookbook",
    "back_to_all_recipes": "Back to all recipes",
    "shopping_list": "Shopping list",
    "shopping_list_open": "Open the shopping list",
    "search_recipes": "Search recipes",
    "filter_type": "Type",
    "filter_source": "Source",
    "filter_all": "All",
    "filter_made_label": "Made",
    "filter_made": "Yes",
    "filter_not_made": "No",
    "source_unknown": "Unknown",
    "no_filter_results": "No recipes match the filter.",
    "no_recipes": "No recipes found.",
    "recipe_name": "Recipe name",
    "recipe_type": "Recipe type",
    "recipe_type_placeholder": "Choose a type, or type a new one and press Enter",
    "recipe_types": "Recipe types",
    "type_add": 'Add "{name}"',
    "type_link_refused": "A recipe type cannot contain a link. Choose a type or type another name. Nothing was saved.",
    "recipe_link": "Recipe link",
    "source_link": "Source link",
    "image_link": "Image link",
    "ingredients": "Ingredients",
    "ingredient_name": "Name",
    "ingredient_varieties": "Preferred varieties",
    "ingredient_amount": "Amount",
    "ingredient_actions": "Actions",
    "add_ingredient": "Add ingredient",
    "remove_ingredient": "Remove ingredient",
    "instructions": "Instructions",
    "instructions_placeholder": "Type the instructions here...",
    "caption": "Caption",
    "caption_placeholder": "Leave empty to use the original Instagram caption.",
    "caption_too_long": "The caption is too long. Shorten it to {limit} characters or fewer. Nothing was saved.",
    "caption_joined_too_long": "The imported recipe already has an edited caption, and together they are over {limit} characters. Shorten the caption and save.",
    "not_recipe": "Not a recipe",
    "reimport_source": "Refresh Instagram source",
    "reimport_source_loading": "Refreshing…",
    "reimport_source_failed": "Could not import this Instagram post. Only posts from the cookbook's profile can be imported; try again later.",
    "reimport_source_rate_limited": "Instagram's hourly request limit is reached. Try again in about an hour.",
    "reimport_source_not_recent": "This post is not among the profile's newest posts. You can save the recipe with its link, or search the whole profile. A full search can take a few minutes and use up Instagram's hourly request limit.",
    "reimport_source_full_search": "Search the whole profile",
    "reimport_source_full_loading": "Searching the whole profile. This can take a few minutes…",
    "delete": "Delete",
    "cancel": "Cancel",
    "save": "Save",
    "recipe_links": "Recipe links",
    "recipes": "Recipes",
    "prerequisite": "Requires preparing",
    "to_recipe": "Go to recipe",
    "no_prerequisite": "No other recipe required",
    "notes": "Notes",
    "recipe_notes": "Recipe notes",
    "instagram": "Instagram",
    "recipe_details": "Recipe details: {title}",
    "marking_not_recipe": "Marking as not a recipe…",
    "mark_failed": "Unable to mark the post. Try again.",
    "recipes_reload_blocked": "Reload before saving again. Your browser backup is retained.",
    "recipes_conflict": "Recipes changed in another tab. Reload before saving. Your browser backup is retained.",
    "recipes_save_failed": "Database save failed. Your browser backup is retained. Reload to retry.",
    "recipes_load_failed": "Unable to load recipes. Reload to retry; browser data is retained.",
    "recipes_browser_save_failed": "Unable to save in this browser.",
    "recipes_save_unrecoverable": "Save failed and browser backup is unavailable. Keep this page open and copy your edits.",
    # Made dates.
    "made_dates": "Made on",
    "mark_made": "Made today",
    "made_never": "Not made yet.",
    "remove_made_date": "Remove {date}",
    "made_other_date": "Other date",
    "made_date_input": "Date made",
    "add_made_date": "Add date",
    "made_date_invalid": "Choose a valid date.",
    "confirm_remove_made_date": "Confirm removing {date}",
    "made_dates_load_failed": "Unable to load the dates made.",
    "made_dates_save_failed": "Unable to update the dates made. Try again.",
    "rating": "Rating",
    "rate_up": "Thumbs up",
    "rate_down": "Thumbs down",
    "rated_up": "Rated thumbs up",
    "rated_down": "Rated thumbs down",
    "rating_save_failed": "Unable to save the rating. Try again.",
    # Notes page.
    "back_to_cookbook": "Back to cookbook",
    "notes_intro": "Notes are saved automatically.",
    "recipe_not_found": "Recipe not found",
    "open_notes_hint": "Open notes from a recipe card in the cookbook.",
    "notes_document_title": "{title} notes",
    "recipe_fallback": "Recipe",
    "untitled_recipe": "Untitled recipe",
    "notes_placeholder": "Add preparation tips, substitutions or other notes...",
    # Shopping-list page.
    "shopping_intro": "Add items, check them off, and keep the list in this browser.",
    "shopping_placeholder": "Add an item...",
    "shopping_item": "Shopping list item",
    "add_item": "Add item",
    "list_empty": "Your list is empty.",
    "items_count_one": "1 item",
    "items_count_other": "{count} items",
    "clear_purchased": "Clear purchased",
    "export_shopping_list": "Export shopping list",
    "mark_purchased": "Mark {name} as purchased",
    "remove": "Remove",
    "export_to": "Export to ",
    "exporting_to": "Exporting the shopping list to ",
    "export_updated": "The existing card was updated on the board ",
    "export_created": "A new card was created on the board ",
    "open_card": "Open the card",
    "export_failed_to": "Unable to export the list to ",
    "export_failed": "Trello export failed",
    "shopping_reload_blocked": "Reload before saving again; your browser backup is retained.",
    "shopping_conflict": "Shopping list changed in another tab. Reload before saving; your browser backup is retained.",
    "shopping_save_failed": "Database save failed. Reload to retry; your browser backup is retained.",
    "shopping_browser_save_failed": "Browser save failed. Keep this page open and copy your list.",
    "shopping_save_unrecoverable": "Save failed and browser backup is unavailable. Keep this page open and copy your list.",
    "shopping_load_failed": "Unable to load shopping list. Reload to retry; browser data is retained.",
}


@dataclass(frozen=True)
class _Locale:
    direction: str
    strings: Mapping[str, str]


LOCALES: dict[str, _Locale] = {
    "he": _Locale(direction="rtl", strings=_HEBREW),
    "en": _Locale(direction="ltr", strings=_ENGLISH),
}

# Marks a string in a static script: @@key@@ becomes a JavaScript string literal.
_SCRIPT_MARKER = re.compile(r"@@([a-z_]+)@@")


class Translator:
    """Look up UI strings for one locale, escaped for the context they land in."""

    def __init__(self, locale: str = DEFAULT_LOCALE) -> None:
        if locale not in LOCALES:
            raise ValueError(f"Unsupported locale {locale!r}; expected one of {sorted(LOCALES)}.")
        self.lang = locale
        self.direction = LOCALES[locale].direction
        self._strings = LOCALES[locale].strings

    def text(self, key: str) -> str:
        """Return the raw string; raises KeyError for an unknown key."""

        return self._strings[key]

    def html(self, key: str) -> str:
        """Return the string escaped for HTML text and attribute values."""

        return html.escape(self.text(key), quote=True)

    def js(self, key: str) -> str:
        """Return the string as a JavaScript string literal, safe inside <script>."""

        return json.dumps(self.text(key), ensure_ascii=False).replace("</", "<\\/")

    @property
    def lang_js(self) -> str:
        """The locale code as a JavaScript string literal, for locale-aware sorting."""

        return json.dumps(self.lang)

    def fill(self, script: str) -> str:
        """Replace every @@key@@ marker in a static script with its string literal."""

        return _SCRIPT_MARKER.sub(lambda match: self.js(match.group(1)), script)
