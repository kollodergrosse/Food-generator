"""AI API module: the AI picks, per day and meal, a fitting dish from the household's dish database
based on the weather forecast - it no longer invents recipes freely. Scaling ingredients to the
actual number of participants and aggregating the shopping list happens deterministically in
Python, since the dish data (unlike free-form AI output) is already trustworthy and structured -
except for deciding which differently-worded ingredient names describe the same food (e.g. "Tomaten"
vs. "reife Tomaten"), which is delegated to a small, grouping-only AI call once per plan creation
(see AIClient._canonicalize_ingredient_names)."""
import difflib
import json
import math
import os
import random
import re
import time
from datetime import date, timedelta

from openai import OpenAI, RateLimitError

from models import (
    DEFAULT_MEALS,
    WEEKDAYS,
    CustomRecipe,
    Household,
    Ingredient,
    MealPlan,
    Nutrition,
    Recipe,
    UserProfile,
    Visitor,
)

_AMOUNT_RE = re.compile(r"\d+[.,]?\d*")
_SYSTEM_PROMPT = "Du bist ein Ernährungsassistent und antwortest ausschließlich mit gültigem JSON."
# Trailing Zusätze, die nur beschreiben, WIE VIEL von einer Zutat verwendet wird (nicht WAS es ist) -
# "Pfeffer nach Geschmack" und "Pfeffer" sind für den Einkauf dieselbe Zutat, siehe
# AIClient._strip_descriptive_suffix. Matcht nur am Zeilenende, mit optionalem Komma/Bindestrich
# davor, damit z.B. "Ingwer-Sirup" (ein eigenständiger Zutatname) nicht angefasst wird.
_VAGUE_QUANTITY_SUFFIX_RE = re.compile(
    r"\s*[,-]?\s*(nach\s+(geschmack|wahl|belieben)|zum\s+abschmecken|optional|wenn\s+gew(?:ü|ue)nscht)\s*$",
    re.IGNORECASE,
)


class AIClient:
    """Wraps the OpenAI chat API for the AI-backed features of the app: picking a weekly meal plan
    from the dish database (create_meal_plan, which also triggers a second, internal AI call to
    group differently-worded but identical ingredient names for the shopping list - see
    _canonicalize_ingredient_names) and estimating a dish's nutrition from its ingredients
    (estimate_nutrition)."""

    def __init__(self, api_key: str | None = None, model: str = "gpt-4o-mini"):
        """Creates the OpenAI client used for all requests. Falls back to the OPENAI_API_KEY
        environment variable when no key is passed explicitly."""
        self.client = OpenAI(api_key=api_key or os.environ.get("OPENAI_API_KEY"))
        self.model = model

    def _ask_json(self, prompt: str) -> dict:
        """Sends a prompt with the shared system instructions and returns the parsed JSON response.

        A plan creation makes several of these calls back to back (dish selection, then shopping-
        list consolidation), which can trip the account's tokens-per-minute rate limit even though
        each call individually is small - retries with a short backoff before giving up, since the
        limit is per rolling minute and usually clears within a couple of seconds."""
        last_error = None
        for attempt in range(3):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                )
                return self._extract_json(response.choices[0].message.content)
            except RateLimitError as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        raise last_error

    def create_meal_plan(
        self, household: Household, temperatures: dict[str, float], dishes: list[CustomRecipe]
    ) -> MealPlan:
        """Builds the weekly meal plan: for each of the next 7 days and each active meal, narrows
        the dish database down to what's actually eligible (correct meal type, no allergens for
        that day's participants), asks the AI to pick one dish per slot from that narrowed list
        based on the weather forecast (favoring dishes marked as favorites, see _build_prompt), and
        assembles the result into a MealPlan with recipes scaled to the day's headcount and an
        aggregated shopping list. _enforce_favorite_limit() hard-caps every favorite to at most one
        appearance across the whole week regardless of what the AI actually returned.

        Raises ValueError with a user-facing German message when the dish database is empty, when
        nobody in the household participates in any meal, or when a day/meal has no eligible dish
        left after filtering out allergens.
        """
        if not dishes:
            raise ValueError(
                "Es sind noch keine Gerichte in der Gerichte-Datenbank hinterlegt. Bitte zuerst unter "
                "'Gerichte-Datenbank' einige Gerichte anlegen."
            )

        dates_by_weekday = self._upcoming_dates()
        participants_per_day = self._participants_per_day(household, dates_by_weekday)

        if not any(participants_per_day[day][meal] for day in dates_by_weekday for meal in DEFAULT_MEALS):
            raise ValueError(
                "Im Haushalt nimmt niemand an einer Mahlzeit teil. Bitte mindestens eine Person mit "
                "mindestens einer Mahlzeit im Haushalt hinterlegen."
            )

        eligible_per_day: dict[str, dict[str, list]] = {}
        for day in dates_by_weekday:
            eligible_per_day[day] = {}
            for meal in DEFAULT_MEALS:
                participants = participants_per_day[day][meal]
                if not participants:
                    continue
                allergies = {a for p in participants for a in self._participant_allergies(p)}
                eligible = [
                    dish for dish in dishes
                    if meal in dish.meal_types and not self._dish_contains_allergen(dish, allergies)
                ]
                if not eligible:
                    raise ValueError(
                        f"Keine passenden Gerichte für '{meal}' am {day} in der Gerichte-Datenbank (nach "
                        f"Ausschluss der Allergien/Unverträglichkeiten der Teilnehmer an diesem Tag). Bitte "
                        f"weitere Gerichte hinzufügen oder deren Mahlzeiten-Zuordnung prüfen."
                    )
                eligible_per_day[day][meal] = eligible

        prompt = self._build_prompt(temperatures, dates_by_weekday, participants_per_day, eligible_per_day)
        data = self._ask_json(prompt)

        dishes_by_name = {dish.name.strip().casefold(): dish for dish in dishes}
        weekly_choice = self._enforce_favorite_limit(
            data.get("wochenplan", {}), dates_by_weekday, eligible_per_day, dishes_by_name
        )
        return self._assemble_plan(weekly_choice, participants_per_day, dishes, temperatures)

    def estimate_nutrition(self, ingredients: list[Ingredient], servings: int) -> Nutrition:
        """Estimates approximate per-portion nutrition values from a list of ingredients with
        quantities - a rough reference value, not an exact calculation, so the user no longer has
        to look up and enter nutrition data by hand for every dish."""
        ingredient_lines = "\n".join(
            f"- {' '.join(part for part in (ingredient.amount, ingredient.unit, ingredient.name) if part)}"
            for ingredient in ingredients
            if ingredient.name
        )
        if not ingredient_lines:
            return Nutrition()

        prompt = f"""Schätze die ungefähren Nährwerte PRO PORTION für ein Gericht mit {max(servings, 1)}
Portion(en) insgesamt. Die folgenden Mengenangaben gelten für das GESAMTE Gericht (alle Portionen
zusammen), nicht pro Portion:

{ingredient_lines}

Das sind bewusst nur grobe Richtwerte, keine exakte Nährwertberechnung - schätze auf Basis
typischer Nährwerttabellen und runde großzügig.

Gib AUSSCHLIESSLICH gültiges JSON in genau diesem Format zurück, ohne weiteren Text (alle Werte pro
Portion, als Zahlen ohne Einheiten):
{{"kalorien": 0, "eiweiss": 0, "fett": 0, "gesaettigte_fettsaeuren": 0, "kohlenhydrate": 0, "zucker": 0, "salz": 0}}"""

        data = self._ask_json(prompt)
        return Nutrition.from_dict(data)

    @staticmethod
    def _upcoming_dates() -> dict[str, date]:
        """Maps each weekday name to its actual calendar date for the coming 7 days, e.g.
        {"Dienstag": date(2026, 7, 22), ...} - matches how weather.get_daily_temperatures() keys
        its result, so a visitor's date range can be checked against the day being planned."""
        today = date.today()
        return {WEEKDAYS[(today + timedelta(days=i)).weekday()]: today + timedelta(days=i) for i in range(7)}

    @staticmethod
    def _visitor_active_on(visitor: Visitor, day: date) -> bool:
        """Returns whether a visitor's date range covers the given calendar day. Treats an
        unparseable/empty date range as "not active" instead of raising, since it's user-entered
        text."""
        try:
            start = date.fromisoformat(visitor.start_date)
            end = date.fromisoformat(visitor.end_date)
        except ValueError:
            return False
        return start <= day <= end

    @classmethod
    def _participants_per_day(
        cls, household: Household, dates_by_weekday: dict[str, date]
    ) -> dict[str, dict[str, list]]:
        """Resolves, for every day and meal, exactly who is eating (permanent profiles plus any
        visitors whose date range covers that day) - the basis for headcounts, allergen filtering,
        and preference aggregation, since participation can differ from day to day."""
        result = {}
        for day, day_date in dates_by_weekday.items():
            active_visitors = [v for v in household.visitors if cls._visitor_active_on(v, day_date)]
            result[day] = {
                meal: [p for p in household.profiles if meal in p.meals_by_day.get(day, [])]
                + [v for v in active_visitors if meal in v.meals_by_day.get(day, [])]
                for meal in DEFAULT_MEALS
            }
        return result

    @staticmethod
    def _participant_allergies(participant) -> list[str]:
        """Returns the allergens to avoid for a participant, which may be a UserProfile
        (`allergies`) or a Visitor (`intolerances` - the equivalent field under a different name)."""
        return participant.allergies if isinstance(participant, UserProfile) else participant.intolerances

    @staticmethod
    def _participant_preferences(participant) -> list[str]:
        """Returns a participant's liked foods, or an empty list for a Visitor, which has no
        preferences field (only dietary intolerances are tracked for temporary guests)."""
        return participant.preferences if isinstance(participant, UserProfile) else []

    @staticmethod
    def _participant_dislikes(participant) -> list[str]:
        """Returns a participant's disliked foods, or an empty list for a Visitor, which has no
        dislikes field (only dietary intolerances are tracked for temporary guests)."""
        return participant.dislikes if isinstance(participant, UserProfile) else []

    @staticmethod
    def _dish_contains_allergen(dish: CustomRecipe, allergens: set[str]) -> bool:
        """Checks whether a dish's name or any of its ingredient names mentions one of the given
        allergens (case-insensitive substring match) - used to exclude dishes from the AI's choices
        rather than relying on the AI itself to respect allergies."""
        if not allergens:
            return False
        haystack = dish.name.casefold() + " " + " ".join(i.name.casefold() for i in dish.ingredients)
        return any(allergen.strip() and allergen.strip().casefold() in haystack for allergen in allergens)

    @classmethod
    def _build_prompt(
        cls,
        temperatures: dict[str, float],
        dates_by_weekday: dict[str, date],
        participants_per_day: dict[str, dict[str, list]],
        eligible_per_day: dict[str, dict[str, list]],
    ) -> str:
        """Builds the German prompt text: one block per day (or a "no meals" note when nobody
        participates that day) listing, per active meal, the participants, their combined dietary
        needs/preferences and the eligible dishes to choose from, plus a JSON skeleton the AI must
        fill in - so the AI only ever has to return dish names, never invent new dishes or scale
        quantities itself."""
        day_blocks = []
        skeleton_days = []
        for day, day_date in dates_by_weekday.items():
            active_meals_today = [m for m in DEFAULT_MEALS if participants_per_day[day][m]]
            temp = temperatures.get(day, "unbekannt")
            if not active_meals_today:
                day_blocks.append(
                    f"## {day} ({day_date.isoformat()}) - Höchsttemperatur ca. {temp} °C\n"
                    f"  Keine Mahlzeiten an diesem Tag - niemand nimmt teil, KEINEN Eintrag dafür anlegen."
                )
                continue
            meal_fields = ", ".join(f'"{m}": "..."' for m in active_meals_today)
            skeleton_days.append(f'"{day}": {{{meal_fields}}}')

            meal_blocks = []
            for meal in active_meals_today:
                participants = participants_per_day[day][meal]
                preferences = sorted({a for p in participants for a in cls._participant_preferences(p)})
                dislikes = sorted({a for p in participants for a in cls._participant_dislikes(p)})
                diet_types = sorted({p.diet_type for p in participants if p.diet_type and p.diet_type != "keine"})
                names = ", ".join(p.name for p in participants)
                dish_lines = "\n".join(
                    f'      - "{dish.name}"{" [FAVORIT]" if dish.favorite else ""} (Zutaten: '
                    f'{", ".join(i.name for i in dish.ingredients) or "keine Angabe"})'
                    for dish in eligible_per_day[day][meal]
                )
                meal_blocks.append(
                    f"  - {meal} ({len(participants)} Person(en): {names})\n"
                    f"    - Diätform-Schnittmenge (muss zu ALLEN hier genannten Diätformen gleichzeitig passen): "
                    f"{', '.join(diet_types) or 'keine besonderen'}\n"
                    f"    - Abneigungen WENN MÖGLICH meiden (weicher, Vereinigung aller Teilnehmer): "
                    f"{', '.join(dislikes) or 'keine'}\n"
                    f"    - Vorlieben WENN MÖGLICH berücksichtigen (Vereinigung aller Teilnehmer): "
                    f"{', '.join(preferences) or 'keine besonderen'}\n"
                    f"    - Zur Auswahl stehende Gerichte für diese Mahlzeit (Allergien/Unverträglichkeiten sind "
                    f"hier bereits herausgefiltert):\n{dish_lines}"
                )
            day_blocks.append(
                f"## {day} ({day_date.isoformat()}) - Höchsttemperatur ca. {temp} °C\n" + "\n".join(meal_blocks)
            )

        days_text = "\n\n".join(day_blocks)
        skeleton = "{\n  \"wochenplan\": {" + ", ".join(skeleton_days) + "}\n}"

        return f"""Wähle für einen Essensplan für die kommenden 7 Tage für jeden Tag und jede dort aktive
Mahlzeit GENAU EIN Gericht AUSSCHLIESSLICH aus der jeweils aufgelisteten Auswahl - erfinde keine neuen
Gerichte und übernimm den Namen exakt so, wie er dort steht.

Jeder Tag kann eine unterschiedliche Zusammensetzung an Teilnehmern haben (z.B. durch zeitlich
begrenzte Besucher, die nur an einem Teil der Woche dabei sind) und dadurch auch unterschiedliche
aktive Mahlzeiten, Einschränkungen und Gerichteauswahlen. Erstelle NUR für die pro Tag unten explizit
aufgeführten Mahlzeiten einen Eintrag - für Tage bzw. Mahlzeiten ohne Teilnehmer keinen Eintrag anlegen:

{days_text}

WICHTIG: Es gibt pro Mahlzeit nur EIN gemeinsames Gericht für alle Teilnehmer dieser Mahlzeit an diesem
Tag, keine Ersatzgerichte pro Person. Berücksichtige die Abneigungen aller Teilnehmer über die Woche
möglichst ausgeglichen (nicht nur die einer Person).

Wähle das Gericht für JEDEN Tag individuell passend zur Temperatur an GENAU DIESEM Tag aus der
jeweiligen Auswahl (z.B. an einem warmen Tag über 20 °C eher leichte/kalte Gerichte, an einem kalten
Tag unter 10 °C eher wärmende/deftige Gerichte, soweit die Auswahl das zulässt). Die Temperatur kann
von Tag zu Tag stark schwanken - berücksichtige jeden Tag einzeln und nicht den Wochendurchschnitt.

Sorge außerdem für Abwechslung über die Woche: verwende ein Gericht für dieselbe Mahlzeit nur mehrfach,
wenn die Auswahl nicht genügend unterschiedliche, passende Alternativen bietet.

Mit "[FAVORIT]" markierte Gerichte werden im Haushalt besonders gern gegessen - bevorzuge sie beim
Auswählen deutlich gegenüber nicht markierten Gerichten, sodass sie über die Woche spürbar häufiger
vorkommen als andere Gerichte. Trotzdem darf JEDES favorisierte Gericht in der gesamten Woche
höchstens EIN Mal vorkommen (über alle Tage und Mahlzeiten hinweg), nicht mehrfach.

Gib AUSSCHLIESSLICH gültiges JSON in genau diesem Format zurück, ohne weiteren Text:
{skeleton}"""

    @staticmethod
    def _extract_json(text: str) -> dict:
        """Parses the JSON object embedded in the AI's response text, tolerating any surrounding
        text (e.g. stray commentary) by slicing from the first '{' to the last '}'."""
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1:
            raise ValueError("Keine gültige JSON-Antwort von der KI erhalten.")
        return json.loads(text[start:end + 1])

    @staticmethod
    def _enforce_favorite_limit(
        weekly_choice: dict,
        dates_by_weekday: dict[str, date],
        eligible_per_day: dict[str, dict[str, list]],
        dishes_by_name: dict[str, CustomRecipe],
    ) -> dict:
        """Hard-enforces that a favorited dish appears at most once across the whole week - the
        prompt already asks the AI to prefer favorites, but a plan-wide "only once" count isn't
        something an LLM reliably tracks on its own, so it's re-checked deterministically here
        (same reasoning as the allergen filtering happening in Python rather than trusting the AI).

        Walks the days in chronological order (dates_by_weekday, not weekly_choice's own key order,
        which is whatever the AI returned); the first occurrence of a favorite each week is kept,
        any later one is swapped for a random eligible alternative for that exact slot (preferring
        one that isn't itself an already-used favorite). If a slot's eligible list offers no
        alternative at all (e.g. only that one dish fits the meal/day), the repeat is left in place
        rather than breaking the plan - the same "best effort when the dish database is too small"
        fallback the AI is asked to apply to variety in general.
        """
        used_favorite_names: set[str] = set()
        repaired: dict[str, dict[str, str]] = {}
        for day in dates_by_weekday:
            meals = weekly_choice.get(day)
            if not meals:
                continue
            repaired[day] = {}
            for meal, dish_name in meals.items():
                dish = AIClient._resolve_dish(dish_name, dishes_by_name)
                if dish is not None and dish.favorite and dish.name.casefold() in used_favorite_names:
                    alternatives = [
                        d for d in eligible_per_day.get(day, {}).get(meal, [])
                        if d.name.casefold() != dish.name.casefold()
                        and not (d.favorite and d.name.casefold() in used_favorite_names)
                    ]
                    if alternatives:
                        dish = random.choice(alternatives)
                        dish_name = dish.name
                if dish is not None and dish.favorite:
                    used_favorite_names.add(dish.name.casefold())
                repaired[day][meal] = dish_name
        return repaired

    def _assemble_plan(
        self,
        weekly_choice: dict,
        participants_per_day: dict[str, dict[str, list]],
        dishes: list[CustomRecipe],
        temperatures: dict[str, float],
    ) -> MealPlan:
        """Turns the AI's raw day/meal -> dish-name choices into a full MealPlan: resolves each
        name back to a dish, scales its recipe to that slot's headcount (reusing an already-scaled
        recipe when the same dish/headcount combination recurs), and aggregates the shopping list
        across every use."""
        dishes_by_name = {dish.name.strip().casefold(): dish for dish in dishes}
        weekly_plan: dict[str, dict[str, str]] = {}
        recipes: dict[str, Recipe] = {}
        recipe_keys_by_dish: dict[str, dict[int, str]] = {}

        for day, meals in weekly_choice.items():
            weekly_plan[day] = {}
            for meal, dish_name in meals.items():
                dish = self._resolve_dish(dish_name, dishes_by_name)
                if dish is None:
                    raise ValueError(
                        f"Die KI hat ein unbekanntes Gericht vorgeschlagen: '{dish_name}'. Bitte den "
                        f"Essensplan erneut erstellen."
                    )
                servings = max(len(participants_per_day.get(day, {}).get(meal, [])), 1)
                key = self._recipe_key_for(dish, servings, recipe_keys_by_dish)
                if key not in recipes:
                    recipes[key] = self._scale_recipe(dish, servings)
                weekly_plan[day][meal] = key

        # Verschiedene Rezepte benennen dasselbe Lebensmittel manchmal unterschiedlich (z.B. "Tomaten"
        # vs. "reife Tomaten", "Petersilie" vs. "frische Petersilie, gehackt") - eine reine
        # Exact-Name-Zusammenführung würde das als zwei Positionen auf der Einkaufsliste stehen
        # lassen. Ein einmaliger KI-Aufruf pro Planerstellung entscheidet NUR, welche Namen dasselbe
        # Lebensmittel meinen (siehe _canonicalize_ingredient_names) - Mengen/Einheiten bleiben
        # danach weiterhin rein deterministisch verrechnet (_merge_ingredient_group).
        all_names = [ingredient.name for recipe in recipes.values() for ingredient in recipe.ingredients]
        name_mapping = self._canonicalize_ingredient_names(all_names)

        # Pro Tag wird festgehalten, welche Zutaten (schon sauber zusammengefasst und einheitlich in
        # der Einheit) an diesem Tag gebraucht werden - die Grundlage für den Tage-Filter der
        # Einkaufsliste (siehe storage.filtered_shopping_list). Die "Gesamt"-Wochenliste ist einfach
        # derselbe Filter mit allen Tagen ausgewählt, statt einer eigenen, ai_client-internen
        # Aggregation - so gibt es nur einen Zusammenfassungsweg, kein separates "roh vs.
        # zusammengefasst" mehr, das erst per Knopfdruck bereinigt werden müsste.
        ingredients_by_day = self._ingredients_by_day(weekly_plan, recipes, name_mapping)
        shopping_list = self.filter_ingredients_by_days(ingredients_by_day, list(weekly_plan.keys()))
        return MealPlan(
            weekly_plan=weekly_plan, recipes=recipes, shopping_list=shopping_list,
            temperatures=temperatures, ingredients_by_day=ingredients_by_day,
        )

    def _canonicalize_ingredient_names(self, names: list[str]) -> dict[str, str]:
        """Third AI-backed feature: asks the AI once per plan creation which of the week's
        ingredient names actually describe the exact same food despite different wording (e.g.
        "Tomaten" and "reife Tomaten", singular/plural, "Petersilie" vs. "frische Petersilie,
        gehackt") - a judgment call that needs real-world food knowledge, unlike the exact-name
        matching the rest of the shopping-list pipeline relies on.

        Deliberately asks the AI ONLY to group names, never to touch amounts/units or do any
        arithmetic itself (unlike the AI-driven shopping-list merge this app used before, which let
        the AI both group AND sum amounts, and was replaced for being an extra on-demand step - see
        git history) - the actual summing/rounding stays entirely in the existing deterministic
        pipeline (_merge_ingredient_group/_round_for_shopping), which already does that reliably.
        Grouping-only also makes the JSON response small and simple regardless of how many
        ingredients the week has.

        Returns a mapping from each original name (casefolded) to its group's canonical display name
        (the shortest name in the group, same heuristic _merge_ingredient_group uses) - only for
        names the AI actually placed in a group of 2+; a name with no duplicate is simply absent.
        Returns an empty mapping (i.e. no renaming, degrading gracefully to the previous exact-name-
        only behavior) when there's nothing to group, or the AI call fails or returns something
        structurally unusable, so a bad/failed response never loses or corrupts a shopping-list
        entry - it just leaves a few names less tidily merged than intended."""
        unique_names = sorted({n.strip() for n in names if n.strip()}, key=str.casefold)
        if len(unique_names) < 2:
            return {}

        numbered = "\n".join(f"{idx}. {name}" for idx, name in enumerate(unique_names))
        prompt = f"""Das ist die Liste aller Zutatennamen, die diese Woche über alle Rezepte eines
Essensplans hinweg vorkommen. Manche Namen bezeichnen exakt dasselbe Lebensmittel, sind aber
unterschiedlich geschrieben oder mit einem zusätzlichen, rein beschreibenden Wort versehen (z.B.
"Tomaten" und "reife Tomaten", "Zwiebel" und "Zwiebeln", "Petersilie" und "frische Petersilie,
gehackt").

Fasse NUR Namen zusammen, die tatsächlich dasselbe Lebensmittel meinen. Behandle folgende Fälle als
GETRENNT (nicht zusammenfassen):
- Unterschiedliche Sorten/Varianten (z.B. "rote Paprika" und "grüne Paprika").
- Zusammengesetzte Wörter, die dadurch ein ANDERES Lebensmittel bezeichnen (z.B. "Honig" und
  "Honigmelone"; "Milch" und "Kokosmilch").
- Im Zweifel: lieber getrennt lassen als etwas fälschlich zusammenzufassen.

Nummerierte Liste (0-indiziert, {len(unique_names)} Einträge):
{numbered}

Gib AUSSCHLIESSLICH gültiges JSON zurück: eine Liste von Gruppen, aber NUR für Namen, die
tatsächlich zu einer Gruppe mit MINDESTENS 2 Einträgen gehören (Namen ohne Duplikat einfach
weglassen). Nenne KEINE Mengen oder Einheiten, nur die Indizes. Format:
{{"gruppen": [{{"indizes": [0, 3]}}, {{"indizes": [5, 7, 9]}}]}}"""

        try:
            data = self._ask_json(prompt)
        except Exception:
            return {}

        groups = data.get("gruppen")
        if not isinstance(groups, list):
            return {}

        mapping: dict[str, str] = {}
        for group in groups:
            if not isinstance(group, dict):
                continue
            indices = group.get("indizes")
            if not isinstance(indices, list):
                continue
            group_names = [
                unique_names[i] for i in indices if isinstance(i, int) and 0 <= i < len(unique_names)
            ]
            if len(group_names) < 2:
                continue
            canonical = min(group_names, key=len)
            for name in group_names:
                mapping[name.casefold()] = canonical
        return mapping

    @staticmethod
    def _ingredients_by_day(
        weekly_plan: dict[str, dict[str, str]],
        recipes: dict[str, Recipe],
        name_mapping: dict[str, str] | None = None,
    ) -> dict[str, list[Ingredient]]:
        """Groups every recipe's (already headcount-scaled) ingredients by the day they're cooked on
        and merges each day's ingredients down to one clean, unit-consistent entry per name, using
        the same deterministic pipeline as filter_ingredients_by_days (see
        _merge_exact_name_duplicates) - just scoped to a single day. This per-day breakdown is the
        single source the whole-week shopping list and the day filter are both built from, see
        _assemble_plan/filter_ingredients_by_days.

        name_mapping (casefolded original name -> canonical display name, see
        _canonicalize_ingredient_names) is applied to each ingredient first, so e.g. "Tomaten" and
        "reife Tomaten" already share one name by the time _merge_exact_name_duplicates groups them -
        it only ever groups by exact name match and has no notion of wording variants on its own.
        Optional and defaults to no renaming, since storage.py recomputes this for older, already-
        stored plans that predate the mapping (see storage._ingredients_by_day_for_row)."""
        mapping = name_mapping or {}

        def renamed(ingredient: Ingredient) -> Ingredient:
            canonical = mapping.get(ingredient.name.strip().casefold())
            if canonical is None:
                return ingredient
            return Ingredient(name=canonical, amount=ingredient.amount, unit=ingredient.unit)

        return {
            day: AIClient._merge_exact_name_duplicates(
                [renamed(ingredient) for key in meals.values() for ingredient in recipes[key].ingredients]
            )
            for day, meals in weekly_plan.items()
        }

    @staticmethod
    def filter_ingredients_by_days(ingredients_by_day: dict[str, list[Ingredient]], days: list[str]) -> list[Ingredient]:
        """Returns the clean, consolidated shopping list for just the given subset of days - the
        basis for the shopping list's day filter. Purely deterministic (no AI call, see
        _ingredients_by_day/_merge_exact_name_duplicates/_finalize_single_entry_per_name), so it can
        run instantly on every filter change."""
        items = [ingredient for day in days for ingredient in ingredients_by_day.get(day, [])]
        merged = AIClient._merge_exact_name_duplicates(items)
        return AIClient._finalize_single_entry_per_name(merged)

    @staticmethod
    def _finalize_single_entry_per_name(items: list[Ingredient]) -> list[Ingredient]:
        """Last-resort, purely deterministic safety net enforcing the shopping list's core rule -
        every ingredient name appears EXACTLY once - for whatever _merge_exact_name_duplicates could
        not already merge into one line on its own (i.e. a name whose remaining lines use units with
        no safe automatic conversion between them, e.g. a loose weight and a "Dose"/"Packung").

        A vague, unnumbered line (e.g. "nach Geschmack") is dropped whenever a numeric line for the
        same name exists - it is already covered by the measured amount - and only used on its own
        when nothing numeric is left. Among numeric lines, a package/piece unit (Dose, Glas, Bund,
        ...) is preferred over a loose weight/volume, since a whole package bought for one recipe
        realistically covers a smaller loose amount needed by another; within the same kind of unit,
        the larger amount wins as the more representative single line."""
        by_name: dict[str, list[Ingredient]] = {}
        order: list[str] = []
        for item in items:
            key = item.name.strip().casefold()
            if key not in by_name:
                order.append(key)
            by_name.setdefault(key, []).append(item)

        result: list[Ingredient] = []
        for key in order:
            group = by_name[key]
            if len(group) == 1:
                result.append(group[0])
                continue
            numeric = [i for i in group if AIClient._parse_amount(i.amount) is not None]
            if not numeric:
                result.append(group[0])
                continue

            def rank(item: Ingredient) -> tuple[int, float]:
                unit_cf = item.unit.strip().casefold()
                is_package = unit_cf in AIClient._DISCRETE_UNITS and unit_cf != ""
                return (1 if is_package else 0, AIClient._parse_amount(item.amount) or 0.0)

            result.append(max(numeric, key=rank))
        return result

    @staticmethod
    def _merge_exact_name_duplicates(items: list[Ingredient]) -> list[Ingredient]:
        """Merges entries whose name matches exactly (case-insensitively) into one - e.g. "Salz"
        with no unit and "Salz" in TL only, mentioned in different recipes, only end up in the same
        group here since they'd otherwise be two entries (one per distinct (name, unit) pair). Purely
        deterministic string equality plus the unit-conversion/rounding logic in
        _merge_ingredient_group/_normalize_single_entry - this is the core building block the whole
        shopping list (both the per-day breakdown and, via filter_ingredients_by_days, the "Gesamt"
        week view) is assembled from, see _ingredients_by_day.

        Every name is first run through _strip_descriptive_suffix, so e.g. "Pfeffer" and "Pfeffer
        nach Geschmack" are treated (and end up displayed) as the same ingredient here already."""
        by_name: dict[str, list[Ingredient]] = {}
        order: list[str] = []
        for item in items:
            name = AIClient._strip_descriptive_suffix(item.name)
            if name != item.name:
                item = Ingredient(name=name, amount=item.amount, unit=item.unit)
            key = name.strip().casefold()
            if key not in by_name:
                order.append(key)
            by_name.setdefault(key, []).append(item)
        result: list[Ingredient] = []
        for key in order:
            group = by_name[key]
            if len(group) == 1:
                # Auch eine Zutat ohne Duplikat durchläuft die sichere Einheiten-Normalisierung
                # (kg->g, l->ml, EL->TL, TL einer bekannten Flüssigkeit->ml) und die
                # Einkaufs-Rundung - sonst bliebe z.B. "63.5 TL Olivenöl" unangetastet stehen, nur
                # weil zufällig kein zweiter Olivenöl-Eintrag zum Zusammenführen da war.
                result.append(AIClient._normalize_single_entry(group[0]))
            else:
                result.extend(AIClient._merge_ingredient_group(group))
        return result

    @staticmethod
    def _merge_ingredient_group(group_items: list[Ingredient]) -> list[Ingredient]:
        """Deterministically merges a group of Ingredients that _merge_exact_name_duplicates already
        judged to be the same food (same name, modulo case/whitespace/a trailing "nach Geschmack"-
        style suffix). Every item is converted to grams and summed into one running total whenever
        that's safely possible - either because it's already a weight (g/kg), or because it's a
        piece/slice count of an ingredient with a known average weight (e.g. "1 Baguette" or "2
        Scheiben Baguette", see _PIECE_WEIGHTS_G/_SLICE_WEIGHTS_G) - looked up by EACH ITEM'S OWN
        name rather than the group's shared display name, purely so a future case-difference in the
        group (e.g. "baguette" vs "Baguette") can never look up the wrong table entry.

        What's left over (a unit this function doesn't know how to turn into grams for that specific
        ingredient, e.g. "1 Dose" or "1 Bund") is kept as its own separate, individually clean entry
        rather than unsafely summed into the weight total or joined into a "125 g + 1 Stück"-style
        formula string - so this function may still return a food on more than one line with
        different units when they're genuinely incompatible. _finalize_single_entry_per_name is the
        final guarantee that collapses those (rare) leftovers into exactly one line; this function
        only handles what it can merge safely on its own.

        A teaspoon/tablespoon (after el->TL normalization) is handled in two possible ways: for a
        known spoonable solid (butter, sugar, flour, ... see _SPOON_WEIGHTS_G_PER_TL) it converts to
        grams by that food's typical density; otherwise it's treated as a plain volume measure (1 TL
        = 5 ml is a fixed physical fact, not a food-specific guess) and folded into the running
        volume total instead - e.g. "9,4 EL Olivenöl" and "25 ml Olivenöl" both end up in ml.

        The shortest name in the group is used as the display name, as a simple heuristic for the
        least decorated spelling (e.g. picking among minor case/whitespace variants)."""
        name = min((item.name for item in group_items if item.name), key=len, default=group_items[0].name)

        total_g = 0.0
        total_ml = 0.0
        weight_used = False
        volume_used = False
        by_unit: dict[str, dict] = {}
        texts: list[str] = []

        for item in group_items:
            amount = AIClient._parse_amount(item.amount)
            if amount is None:
                text = " ".join(part for part in (item.amount, item.unit) if part)
                if text and text not in texts:
                    texts.append(text)
                continue

            amount, unit = AIClient._normalize_unit(amount, item.unit.strip())
            unit_cf = unit.casefold()

            if unit_cf == "g":
                total_g += amount
                weight_used = True
                continue
            if unit_cf == "ml":
                total_ml += amount
                volume_used = True
                continue

            piece_g = None
            if unit_cf in ("", "stück", "stk", "stueck"):
                piece_g = AIClient._piece_weight_for(item.name, AIClient._PIECE_WEIGHTS_G)
            elif unit_cf in ("scheibe", "scheiben"):
                piece_g = AIClient._piece_weight_for(item.name, AIClient._SLICE_WEIGHTS_G)
            elif unit_cf == "tl":
                piece_g = AIClient._piece_weight_for(item.name, AIClient._SPOON_WEIGHTS_G_PER_TL)
            if piece_g is not None:
                total_g += amount * piece_g
                weight_used = True
                continue

            if unit_cf == "tl":
                # Kein bekanntes Gewicht für diese Zutat pro TL (siehe _SPOON_WEIGHTS_G_PER_TL oben) -
                # ein Teelöffel ist aber per Definition ein Volumenmaß (1 TL = 5 ml), unabhängig davon,
                # was darin gemessen wird, also anders als eine Gewichtsumrechnung immer exakt und
                # sicher. Diese Umrechnung ist bewusst der Auffang für JEDEN verbleibenden TL-Eintrag
                # (nicht nur bekannte Flüssigkeiten) - die App soll grundsätzlich keine TL/EL-Einheit
                # mehr ausgeben, siehe auch _normalize_single_entry.
                total_ml += amount * 5
                volume_used = True
                continue

            sub = by_unit.setdefault(unit_cf, {"unit": unit, "total": 0.0})
            sub["total"] += amount

        # _round_for_shopping wandelt eine Spur-Menge, die sonst auf 0 gerundet würde, bereits selbst
        # in mg/"1 ml" um (siehe dort) - "0" kommt hier also nur noch vor, wenn total_g/total_ml
        # tatsächlich exakt 0 war (z.B. weil trotz weight_used/volume_used-Flag am Ende nichts übrig
        # blieb), und wird dann wie bisher ganz weggelassen statt eine leere Zeile zu erzeugen.
        candidates = []
        if weight_used:
            rounded = AIClient._round_for_shopping(total_g, "g")
            if rounded[0] != "0":
                candidates.append(rounded)
        if volume_used:
            rounded = AIClient._round_for_shopping(total_ml, "ml")
            if rounded[0] != "0":
                candidates.append(rounded)
        candidates += [AIClient._round_for_shopping(sub["total"], sub["unit"]) for sub in by_unit.values()]

        if len(candidates) == 1 and not texts:
            amount, unit = candidates[0]
            return [Ingredient(name=name, amount=amount, unit=unit)]

        entries = [Ingredient(name=name, amount=amount, unit=unit) for amount, unit in candidates]
        entries.extend(Ingredient(name=name, amount=text, unit="") for text in texts)
        return entries

    # Durchschnittsgewichte (Gramm) für "Stück"/keine Einheit gängiger Zutaten, damit z.B. "1
    # Zwiebel" und "125 g Zwiebeln" sicher zu EINER Gewichtsangabe zusammengeführt werden können,
    # statt als "1 + 125 g" aneinandergehängt zu werden. Zugeordnet per Wort-Token (siehe
    # _piece_weight_for), nicht per Teilstring-Suche - "Frühlingszwiebeln" ist dadurch ein eigenes
    # Token und trifft nicht versehentlich auf "zwiebeln". Bewusst keine erschöpfende Liste - eine
    # unbekannte Zutat bleibt unangetastet (siehe Fallback in _merge_ingredient_group) statt mit
    # einem erratenen Gewicht verrechnet zu werden.
    _PIECE_WEIGHTS_G = {
        "zwiebel": 125, "zwiebeln": 125, "karotte": 75, "karotten": 75, "kartoffel": 150,
        "kartoffeln": 150, "tomate": 120, "tomaten": 120, "kirschtomate": 18, "kirschtomaten": 18,
        "cherrytomate": 18, "cherrytomaten": 18, "paprika": 150, "gurke": 300, "gurken": 300,
        "zucchini": 200, "aubergine": 250, "auberginen": 250, "apfel": 150, "äpfel": 150,
        "birne": 150, "birnen": 150, "banane": 120, "bananen": 120, "zitrone": 100, "zitronen": 100,
        "limette": 70, "limetten": 70, "avocado": 200, "avocados": 200, "knoblauchzehe": 5,
        "knoblauchzehen": 5, "ei": 60, "eier": 60, "pfirsich": 150, "pfirsiche": 150, "kiwi": 80,
        "baguette": 250, "baguettes": 250, "baguettebrötchen": 80, "ciabatta": 300, "brot": 500,
        "toastbrot": 500, "vollkornbrot": 500, "röstbrot": 500, "weißbrot": 500, "brötchen": 60,
        "fladenbrot": 80, "fladenbrote": 80, "bagel": 90, "bagels": 90, "chili": 10, "chilischote": 10,
        "chilischoten": 10, "frühlingszwiebel": 15, "frühlingszwiebeln": 15, "würstchen": 60,
    }
    _SLICE_WEIGHTS_G = {
        "baguette": 50, "baguettes": 50, "ciabatta": 50, "brot": 30, "toastbrot": 25,
        "vollkornbrot": 30, "röstbrot": 30, "weißbrot": 25,
    }
    # Durchschnittsgewicht (Gramm) PRO TEELÖFFEL für Zutaten, die manchmal gewogen und manchmal
    # gelöffelt werden (z.B. "30 g Butter" in einem Gericht, "1 TL Butter" in einem anderen) - anders
    # als bei Flüssigkeiten (siehe TL->ml-Fallback in _merge_ingredient_group) braucht das hier eine
    # zutatenspezifische Dichte, ist also nur für die paar unten gelisteten Backzutaten hinterlegt.
    _SPOON_WEIGHTS_G_PER_TL = {
        "butter": 5, "zucker": 4, "honig": 7, "mehl": 3, "salz": 6, "pfeffer": 5, "zimt": 3,
        "kakao": 3, "paprikapulver": 3, "senf": 5, "backpulver": 4, "speisestärke": 3,
        "chili": 2, "chiliflocken": 2, "chilischoten": 2, "kreuzkümmel": 3, "currypulver": 3,
        "oregano": 2, "thymian": 2, "muskatnuss": 3, "ingwer": 3, "kurkuma": 3, "chiasamen": 4,
        "kapern": 4, "kümmel": 2, "natron": 4, "zitronenschale": 2, "knoblauchpulver": 3,
        "knoblpulver": 3, "pizzagewürz": 2, "majoran": 1, "rosmarin": 1,
    }
    # Zusammengesetzte Namen, die aus mehreren für sich genommen ebenfalls gültigen Token bestehen
    # (z.B. "Baguette oder Bauernbrot") - werden als GANZER Name nachgeschlagen, bevor überhaupt
    # tokenisiert wird, damit nicht zufällig nur eines der beiden Wörter zählt.
    _PIECE_WEIGHT_NAME_OVERRIDES_G = {
        "baguette oder bauernbrot": 400,
        "baguette-ciabatta": 275,
    }

    @staticmethod
    def _piece_weight_for(name: str, table: dict) -> float | None:
        """Looks up a per-piece/slice weight for an ingredient name: first as an exact known
        compound name, then by whole word-token (so "rote Zwiebel" matches via the "zwiebel" token,
        while "Frühlingszwiebeln" - one compound word, no separator - never accidentally matches the
        "zwiebeln" token, since it IS its own distinct token)."""
        normalized = name.strip().casefold()
        if normalized in AIClient._PIECE_WEIGHT_NAME_OVERRIDES_G:
            return AIClient._PIECE_WEIGHT_NAME_OVERRIDES_G[normalized]
        for token in re.split(r"[^a-zäöüß]+", normalized):
            if token in table:
                return table[token]
        return None


    # Einheiten, die nur ganzzahlig gekauft werden können (man kauft keine 0,7 Dosen oder 0,4
    # Zwiebeln) - eine leere Einheit ist hier absichtlich dabei, da eine Mengenangabe ganz ohne
    # Einheit in dieser App durchgängig eine Stückzahl bedeutet (z.B. "1 Ei", "2 Zwiebeln").
    _DISCRETE_UNITS = {
        "", "stück", "stk", "stueck", "dose", "dosen", "päckchen", "paeckchen", "packung",
        "packungen", "glas", "gläser", "glaeser", "bund", "bündel", "buendel", "würfel", "wuerfel",
        "zehe", "zehen", "blatt", "blätter", "blaetter", "scheibe", "scheiben", "kugel", "kugeln",
        "zweig", "zweige", "knolle", "knollen",
    }

    @staticmethod
    def _round_for_shopping(total: float, unit: str) -> tuple[str, str]:
        """Rounds an already correctly summed amount to a number that would realistically appear on
        a shopping list, without ever changing what unit/dimension it's measured in (no g<->ml-style
        guessing - that needs food-specific density knowledge this function deliberately doesn't
        have). Discrete/package units (or no unit at all, which in this app always means a piece
        count) round UP to the next whole number, since you can't buy 0,7 of a can or 0,4 of an
        onion. Continuous measures (g/ml, after kg->g/l->ml normalization) are rounded to a step size
        that grows with the amount (nobody writes "987,5 ml" on a shopping list, they'd write "1 l")
        and switch to the bigger display unit once that rounds up to 1000, for a natural read - same
        as a person rounding while writing their own shopping list by hand. A genuinely tiny weight
        (e.g. a trace of a spice across the whole week) that would otherwise round down to "0 g"
        switches to mg instead of disappearing - mg is one of the app's supported units precisely for
        this case. Volume has no smaller supported unit than ml, so it rounds up to "1 ml" instead."""
        unit_cf = unit.strip().casefold()
        if unit_cf in AIClient._DISCRETE_UNITS:
            return AIClient._format_amount(math.ceil(total - 1e-9)), unit
        if unit_cf in ("g", "ml"):
            rounded = AIClient._round_to_nice_step(total)
            if rounded == 0 and total > 0:
                if unit_cf == "g":
                    return AIClient._format_amount(max(round(total * 1000 / 50) * 50, 50)), "mg"
                return "1", "ml"
            if rounded >= 1000:
                return AIClient._format_amount(rounded / 1000), ("kg" if unit_cf == "g" else "l")
            return AIClient._format_amount(rounded), unit
        return AIClient._format_amount(total), unit

    @staticmethod
    def _round_to_nice_step(total: float) -> float:
        """Rounds a weight/volume amount to a step size that grows with its magnitude, so the result
        looks like something a person would actually write by hand (5 g steps for small amounts, 100
        g/ml steps once we're in the hundreds) instead of carrying over exact scaling artifacts like
        "987,5" from combining several recipes' worth of an ingredient."""
        step = 100 if total >= 1000 else 50 if total >= 200 else 5 if total >= 20 else 1
        return round(total / step) * step

    @staticmethod
    def _resolve_dish(dish_name: str, dishes_by_name: dict[str, CustomRecipe]) -> CustomRecipe | None:
        """Looks up a dish the AI returned by name. Falls back to a fuzzy match so a minor typo in
        the AI's response (e.g. a missing letter) doesn't fail the whole plan creation."""
        key = str(dish_name).strip().casefold()
        dish = dishes_by_name.get(key)
        if dish is not None:
            return dish
        close_matches = difflib.get_close_matches(key, dishes_by_name.keys(), n=1, cutoff=0.75)
        return dishes_by_name[close_matches[0]] if close_matches else None

    @staticmethod
    def _recipe_key_for(dish: CustomRecipe, servings: int, seen: dict[str, dict[int, str]]) -> str:
        """Same dish, same servings -> same recipe key. Same dish but a different headcount (used for
        two meals with a different number of participants) gets its own key so both scalings coexist."""
        entry = seen.setdefault(dish.name, {})
        if servings in entry:
            return entry[servings]
        key = dish.name if not entry else f"{dish.name} ({servings} Port.)"
        entry[servings] = key
        return key

    @staticmethod
    def _scale_recipe(dish: CustomRecipe, servings: int) -> Recipe:
        """Turns a dish-database entry into a Recipe scaled to the given number of servings, by
        scaling every ingredient amount by the same factor. Nutrition values are left untouched
        since they're already tracked per portion."""
        factor = servings / dish.servings if dish.servings else 1
        return Recipe(
            name=dish.name,
            servings=servings,
            ingredients=[AIClient._scale_ingredient(i, factor) for i in dish.ingredients],
            instructions=list(dish.instructions),
            nutrition=dish.nutrition,  # values are per portion, so they don't change when scaling servings
            youtube_link=dish.youtube_link,
        )

    @staticmethod
    def _scale_ingredient(ingredient: Ingredient, factor: float) -> Ingredient:
        """Scales a single ingredient's amount by `factor`, left unchanged when the amount has no
        parseable number (e.g. "nach Geschmack") or when scaling would be a no-op (factor 1).

        Discrete/package units (see _DISCRETE_UNITS - Dose, Stück, Bund, or no unit at all, which in
        this app always means a piece count) round UP to the next whole number instead of scaling
        linearly: a recipe needing "1 Dose Bohnen" for 4 servings still needs one whole can for 1
        serving, not "0,25 Dose" - a number that's neither buyable nor something a person would ever
        write on a shopping list. This is the actual source of the "0,2 Dosen"-style entries further
        down the pipeline (shopping-list aggregation/merging), not the dish database itself - the
        seeded recipes only ever store whole, realistic amounts like "1 Dose"."""
        amount = AIClient._parse_amount(ingredient.amount)
        if amount is None or factor == 1:
            return Ingredient(name=ingredient.name, amount=ingredient.amount, unit=ingredient.unit)
        scaled = amount * factor
        if ingredient.unit.strip().casefold() in AIClient._DISCRETE_UNITS:
            scaled = math.ceil(scaled - 1e-9)
        return Ingredient(name=ingredient.name, amount=AIClient._format_amount(scaled), unit=ingredient.unit)

    @staticmethod
    def _parse_amount(text: str) -> float | None:
        """Extracts the first number from a free-text amount (accepting both '.' and ',' as the
        decimal separator), or None when the text has no parseable number at all (e.g. "1 Prise",
        "nach Geschmack") - such texts can't be scaled or summed and are kept as-is."""
        match = _AMOUNT_RE.search(text or "")
        if not match:
            return None
        return float(match.group().replace(",", "."))

    @staticmethod
    def _format_amount(value: float) -> str:
        """Formats a scaled/summed amount back to text: rounded to one decimal, without a trailing
        ".0" when the result is a whole number."""
        rounded = round(value, 1)
        return str(int(rounded)) if rounded == int(rounded) else str(rounded)

    @staticmethod
    def _strip_descriptive_suffix(name: str) -> str:
        """Strips a trailing "nach Geschmack"/"nach Wahl"/"nach Belieben"/"zum Abschmecken"/"optional"
        phrase from an ingredient name for shopping-list purposes. Such a phrase describes HOW MUCH
        to use, not WHAT to buy, so leaving it in the name would make "Pfeffer nach Geschmack" and
        "Pfeffer" look like two different foods to every exact-name dedup in this module - they must
        become (and display as) the exact same ingredient, "Pfeffer"."""
        cleaned = _VAGUE_QUANTITY_SUFFIX_RE.sub("", name).strip()
        return cleaned or name

    # el->TL ist im Gegensatz zu kg/l->g/ml kein reiner Größenordnungswechsel, sondern eine feste
    # Küchen-Umrechnung (1 EL = 3 TL) - genauso sicher/exakt wie die anderen beiden, deshalb hier
    # mit aufgenommen statt nur für g/ml zu normalisieren.
    _UNIT_CONVERSIONS = {"kg": ("g", 1000), "l": ("ml", 1000), "el": ("TL", 3)}

    @staticmethod
    def _normalize_unit(amount: float, unit: str) -> tuple[float, str]:
        """Converts kg->g, l->ml and EL->TL so e.g. "0,2 l" and "200 ml" Brühe, or "1 EL" and "2 TL"
        Zucker, land in the same shopping-list group instead of being listed as two separate
        entries."""
        conversion = AIClient._UNIT_CONVERSIONS.get(unit.strip().casefold())
        if conversion is None:
            return amount, unit
        new_unit, factor = conversion
        return amount * factor, new_unit

    @staticmethod
    def _normalize_single_entry(item: Ingredient) -> Ingredient:
        """Applies the same always-safe unit normalization and shopping-rounding that
        _merge_ingredient_group applies when combining several entries, to a SINGLE entry that
        happens not to share its name with any other line. Without this, an ingredient that never
        collides with a duplicate would skip normalization entirely and could end up on the list in
        a technically-correct but unhelpful unit, e.g. "63.5 TL Olivenöl" instead of "300 ml
        Olivenöl" - not because merging duplicates missed it, but because there was only ever one
        line for it to begin with. Applies kg/l/EL scale normalization, then always eliminates a
        remaining TL - to a weight via the spoon-weight table for a known spoonable solid (e.g. "1 TL
        Zimt" -> "3 g Zimt"), otherwise to ml via the fixed 1 TL = 5 ml definition (this app shows no
        TL/EL unit at all). Deliberately does NOT apply the
        piece-weight table (Stück->g), since that exists only to reconcile two DIFFERENT units of the
        same food and would otherwise turn an already-natural single entry like "9 Stück Eier" into
        an unnatural "540 g Eier"."""
        amount = AIClient._parse_amount(item.amount)
        if amount is None:
            return item
        amount, unit = AIClient._normalize_unit(amount, item.unit.strip())
        if unit.casefold() == "tl":
            spoon_g = AIClient._piece_weight_for(item.name, AIClient._SPOON_WEIGHTS_G_PER_TL)
            amount, unit = (amount * spoon_g, "g") if spoon_g is not None else (amount * 5, "ml")
        amount_str, unit = AIClient._round_for_shopping(amount, unit)
        return Ingredient(name=item.name, amount=amount_str, unit=unit)

