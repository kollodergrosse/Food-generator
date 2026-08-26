"""Storage module: persists the household (profiles) and plan history in the database."""
import uuid
from typing import List, Optional

from sqlalchemy import select

import db
import weather
from ai_client import AIClient
from models import NUTRITION_FIELDS, CustomRecipe, Household, Ingredient, MealPlan, Nutrition, Recipe, UserProfile, Visitor, _meals_by_day_from_raw

HOUSEHOLD_ID = 1  # there is currently exactly one household


def _nutrition_orm_kwargs(nutrition: Nutrition) -> dict:
    """Converts a Nutrition object into constructor/assignment kwargs for a RecipeORM or
    CustomRecipeORM row (both share the same set of nutrition columns, see db.NutritionColumnsMixin)."""
    return {attr: getattr(nutrition, attr) for attr, _ in NUTRITION_FIELDS}


def _nutrition_dict_from_row(row) -> dict:
    """Reads the nutrition columns off a RecipeORM/CustomRecipeORM row into the serialized dict
    shape expected by Nutrition.from_dict()."""
    return {json_key: getattr(row, attr) for attr, json_key in NUTRITION_FIELDS}


def load_household() -> Household:
    """Returns the household, creating and persisting a fresh default one on first run.

    A brand new install has no household row yet: instead of an empty household, it seeds one with
    an auto-detected location (see weather.detect_location()) and a single default profile, so the
    app is usable right away without a mandatory setup step.
    """
    with db.SessionLocal() as session:
        household_row = session.get(db.HouseholdORM, HOUSEHOLD_ID)
        if household_row is not None:
            return Household(
                location=household_row.location,
                profiles=[
                    UserProfile(
                        id=p.id,
                        name=p.name,
                        preferences=p.preferences or [],
                        dislikes=p.dislikes or [],
                        allergies=p.allergies or [],
                        diet_type=p.diet_type or "keine",
                        meals_by_day=_meals_by_day_from_raw(p.meals),
                    )
                    for p in household_row.profiles
                ],
                visitors=[
                    Visitor(
                        id=v.id,
                        name=v.name,
                        start_date=v.start_date,
                        end_date=v.end_date,
                        intolerances=v.intolerances or [],
                        diet_type=v.diet_type or "keine",
                        meals_by_day=_meals_by_day_from_raw(v.meals),
                    )
                    for v in household_row.visitors
                ],
            )

    # Brand new install with no existing data: detect the location automatically instead of manually.
    detected_location = weather.detect_location()
    new_household = Household(
        location=detected_location or "Berlin",
        profiles=[UserProfile(id=uuid.uuid4().hex[:8], name="Familie")],
    )
    save_household(new_household)
    return new_household


def save_household(household: Household) -> None:
    """Persists the household, replacing all its profiles and visitors with the given ones.

    Profiles/visitors without an id (newly added in the form) get one assigned here. Existing
    profile/visitor rows are dropped and reinserted rather than diffed/updated in place, since the
    household is always submitted and saved as a whole from a single form.
    """
    for profile in household.profiles:
        if not profile.id:
            profile.id = uuid.uuid4().hex[:8]
    for visitor in household.visitors:
        if not visitor.id:
            visitor.id = uuid.uuid4().hex[:8]

    with db.SessionLocal() as session:
        household_row = session.get(db.HouseholdORM, HOUSEHOLD_ID)
        if household_row is None:
            household_row = db.HouseholdORM(id=HOUSEHOLD_ID, location=household.location)
            session.add(household_row)
        else:
            household_row.location = household.location
            for old_profile_row in list(household_row.profiles):
                session.delete(old_profile_row)
            for old_visitor_row in list(household_row.visitors):
                session.delete(old_visitor_row)
        session.flush()

        for profile in household.profiles:
            session.add(db.ProfileORM(
                id=profile.id,
                household_id=HOUSEHOLD_ID,
                name=profile.name,
                preferences=profile.preferences,
                dislikes=profile.dislikes,
                allergies=profile.allergies,
                diet_type=profile.diet_type,
                meals=profile.meals_by_day,
            ))
        for visitor in household.visitors:
            session.add(db.VisitorORM(
                id=visitor.id,
                household_id=HOUSEHOLD_ID,
                name=visitor.name,
                start_date=visitor.start_date,
                end_date=visitor.end_date,
                intolerances=visitor.intolerances,
                diet_type=visitor.diet_type,
                meals=visitor.meals_by_day,
            ))
        session.commit()


def _custom_recipe_from_row(row) -> CustomRecipe:
    """Converts a CustomRecipeORM row into a CustomRecipe by routing it through the same
    from_dict() shape used for JSON, instead of duplicating its field mapping here."""
    return CustomRecipe.from_dict({
        "id": row.id,
        "name": row.name,
        "portionen": row.servings,
        "zutaten": row.ingredients or [],
        "zubereitung": row.instructions or [],
        "naehrwerte": _nutrition_dict_from_row(row),
        "mahlzeiten": row.meal_types or [],
        "youtube_link": row.youtube_link or "",
        "tags": row.tags or [],
        "favorit": bool(row.favorite),
    })


def load_custom_recipes() -> List[CustomRecipe]:
    """Returns every dish in the household's dish database, sorted alphabetically by name."""
    with db.SessionLocal() as session:
        rows = session.execute(select(db.CustomRecipeORM).order_by(db.CustomRecipeORM.name)).scalars().all()
        return [_custom_recipe_from_row(row) for row in rows]


def get_custom_recipe(recipe_id: str) -> Optional[CustomRecipe]:
    """Looks up a single dish by id without loading the entire dish database - e.g. used as a
    fallback to recover the previous nutrition estimate when a re-estimate fails during an edit."""
    with db.SessionLocal() as session:
        row = session.get(db.CustomRecipeORM, recipe_id)
        return _custom_recipe_from_row(row) if row is not None else None


def save_custom_recipe(recipe: CustomRecipe) -> CustomRecipe:
    """Inserts a new recipe, or overwrites the existing one if recipe.id already exists."""
    if not recipe.id:
        recipe.id = uuid.uuid4().hex[:8]

    with db.SessionLocal() as session:
        row = session.get(db.CustomRecipeORM, recipe.id)
        if row is None:
            row = db.CustomRecipeORM(id=recipe.id)
            session.add(row)
        row.name = recipe.name
        row.servings = recipe.servings
        row.ingredients = [i.to_dict() for i in recipe.ingredients]
        row.instructions = recipe.instructions
        row.meal_types = recipe.meal_types
        row.youtube_link = recipe.youtube_link
        row.tags = recipe.tags
        row.favorite = recipe.favorite
        for attr, value in _nutrition_orm_kwargs(recipe.nutrition).items():
            setattr(row, attr, value)
        session.commit()

    return recipe


def set_custom_recipe_favorite(recipe_id: str, favorite: bool) -> Optional[CustomRecipe]:
    """Toggles just the favorite flag of a dish, without touching anything else - kept separate
    from save_custom_recipe() so a quick star click doesn't trigger a nutrition re-estimate."""
    with db.SessionLocal() as session:
        row = session.get(db.CustomRecipeORM, recipe_id)
        if row is None:
            return None
        row.favorite = favorite
        session.commit()
        return _custom_recipe_from_row(row)


def delete_custom_recipe(recipe_id: str) -> bool:
    """Deletes a dish from the dish database by id. Returns False without error if no dish with
    that id exists, so the caller can turn that into a 404 instead of a crash."""
    with db.SessionLocal() as session:
        row = session.get(db.CustomRecipeORM, recipe_id)
        if row is None:
            return False
        session.delete(row)
        session.commit()
        return True


def save_plan(plan: MealPlan) -> None:
    """Adds a new row (plan history) instead of overwriting the previous plan."""
    with db.SessionLocal() as session:
        plan_row = db.MealPlanORM(
            weekly_plan=plan.weekly_plan,
            shopping_list=[i.to_dict() for i in plan.shopping_list],
            temperatures=plan.temperatures,
        )
        for name, recipe in plan.recipes.items():
            plan_row.recipes.append(db.RecipeORM(
                name=name,
                servings=recipe.servings,
                time_minutes=recipe.time_minutes,
                ingredients=[i.to_dict() for i in recipe.ingredients],
                instructions=recipe.instructions,
                youtube_link=recipe.youtube_link,
                **_nutrition_orm_kwargs(recipe.nutrition),
            ))
        for day, ingredients in plan.ingredients_by_day.items():
            for ingredient in ingredients:
                plan_row.daily_ingredients.append(db.DailyIngredientORM(
                    day=day, name=ingredient.name, amount=ingredient.amount, unit=ingredient.unit,
                ))
        session.add(plan_row)
        session.commit()


def _latest_plan_row(session):
    """Returns the MealPlanORM row of the most recently created plan, or None if there is none -
    the shared basis for "the current plan" used by load_plan() and all shopping-list operations."""
    return session.execute(
        select(db.MealPlanORM).order_by(db.MealPlanORM.created_at.desc(), db.MealPlanORM.id.desc())
    ).scalars().first()


def set_shopping_list_checked(index: int, checked: bool) -> Optional[List[Ingredient]]:
    """Checks/unchecks an item in the shopping list of the current (latest) plan, by delegating to
    the same name-keyed checked state the day filter's checkboxes use (see set_ingredient_checked) -
    so checking an item off here also shows it checked in any filtered view, and vice versa."""
    with db.SessionLocal() as session:
        plan_row = _latest_plan_row(session)
        if plan_row is None or not (0 <= index < len(plan_row.shopping_list)):
            return None
        name = plan_row.shopping_list[index].get("name", "")
        items = [Ingredient.from_dict(i) for i in plan_row.shopping_list]

    set_ingredient_checked(name, checked)

    with db.SessionLocal() as session:
        checked_names = _latest_plan_row(session).checked_ingredients
    return _apply_checked_state(items, checked_names)


def add_shopping_list_item(name: str, amount: str = "", unit: str = "") -> List[Ingredient]:
    """Adds a manually entered item to the current (latest) shopping list - unrelated to any
    recipe. Creates a fresh, otherwise-empty plan first if none exists yet, so the shopping list
    is usable even before the first AI-generated weekly plan."""
    with db.SessionLocal() as session:
        plan_row = _latest_plan_row(session)
        if plan_row is None:
            plan_row = db.MealPlanORM(weekly_plan={}, shopping_list=[], temperatures={})
            session.add(plan_row)
            session.flush()

        items = list(plan_row.shopping_list)
        items.append(Ingredient(name=name, amount=amount, unit=unit).to_dict())
        plan_row.shopping_list = items
        checked_names = plan_row.checked_ingredients
        session.commit()
        return _apply_checked_state([Ingredient.from_dict(i) for i in items], checked_names)


def update_shopping_list_item(index: int, name: str, amount: str, unit: str) -> Optional[List[Ingredient]]:
    """Overwrites name/amount/unit of an existing shopping-list item, keeping its checked state."""
    with db.SessionLocal() as session:
        plan_row = _latest_plan_row(session)
        if plan_row is None or not (0 <= index < len(plan_row.shopping_list)):
            return None

        items = list(plan_row.shopping_list)
        items[index] = {**items[index], "name": name, "menge": amount, "einheit": unit}
        plan_row.shopping_list = items
        checked_names = plan_row.checked_ingredients
        session.commit()
        return _apply_checked_state([Ingredient.from_dict(i) for i in items], checked_names)


def delete_shopping_list_item(index: int) -> Optional[List[Ingredient]]:
    """Removes a single item from the shopping list of the current (latest) plan by position."""
    with db.SessionLocal() as session:
        plan_row = _latest_plan_row(session)
        if plan_row is None or not (0 <= index < len(plan_row.shopping_list)):
            return None

        items = list(plan_row.shopping_list)
        items.pop(index)
        plan_row.shopping_list = items
        checked_names = plan_row.checked_ingredients
        session.commit()
        return _apply_checked_state([Ingredient.from_dict(i) for i in items], checked_names)


def _recipes_from_rows(rows) -> dict:
    """Converts a MealPlanORM's RecipeORM rows into the {name: Recipe} shape AIClient's per-day
    helpers expect, routing through Recipe.from_dict() instead of duplicating its field mapping."""
    return {
        r.name: Recipe.from_dict(r.name, {
            "portionen": r.servings,
            "zeit_minuten": r.time_minutes,
            "zutaten": r.ingredients,
            "zubereitung": r.instructions,
            "naehrwerte": _nutrition_dict_from_row(r),
            "youtube_link": r.youtube_link or "",
        })
        for r in rows
    }


def _ingredients_by_day_for_row(plan_row) -> dict:
    """Returns the {tag: [zutat, ...]} breakdown for a MealPlanORM row, in the shape
    MealPlan.from_dict() expects. Plans created before the day filter existed have no
    DailyIngredientORM rows yet - those are computed on the fly from the plan's weekly_plan +
    recipes instead (same deterministic, AI-free logic as at plan-creation time, see
    AIClient._ingredients_by_day), so the filter works immediately for already-existing plans too,
    not only ones created after this feature shipped."""
    if plan_row.daily_ingredients:
        by_day: dict = {}
        for row in plan_row.daily_ingredients:
            by_day.setdefault(row.day, []).append({"name": row.name, "menge": row.amount, "einheit": row.unit})
        return by_day
    if not plan_row.weekly_plan or not plan_row.recipes:
        return {}
    recipes = _recipes_from_rows(plan_row.recipes)
    return {
        tag: [i.to_dict() for i in items]
        for tag, items in AIClient._ingredients_by_day(plan_row.weekly_plan, recipes).items()
    }


def _apply_checked_state(items: List[Ingredient], checked_names) -> List[Ingredient]:
    """Sets each ingredient's checked flag from a shared set of checked-off (casefolded) names
    rather than a per-row stored flag - the identity a checked-off ingredient is tracked by, since
    the day-filtered view recomputes its own item list on the fly (see filtered_shopping_list) and
    has no stable row/index to store a flag on. Used for both the "Gesamt" list and every filtered
    view, so checking an ingredient off in one shows it checked in the other too."""
    checked_cf = {n.casefold() for n in (checked_names or [])}
    for item in items:
        item.checked = item.name.strip().casefold() in checked_cf
    return items


def load_plan() -> Optional[MealPlan]:
    """Returns the most recently created plan (latest row in history), or None if there is no plan yet."""
    with db.SessionLocal() as session:
        plan_row = _latest_plan_row(session)
        if plan_row is None:
            return None
        plan = MealPlan.from_dict({
            "wochenplan": plan_row.weekly_plan,
            "rezepte": {
                r.name: {
                    "portionen": r.servings,
                    "zeit_minuten": r.time_minutes,
                    "zutaten": r.ingredients,
                    "zubereitung": r.instructions,
                    "naehrwerte": _nutrition_dict_from_row(r),
                    "youtube_link": r.youtube_link or "",
                }
                for r in plan_row.recipes
            },
            "einkaufsliste": plan_row.shopping_list,
            "temperaturen": plan_row.temperatures,
            "zutaten_pro_tag": _ingredients_by_day_for_row(plan_row),
        })
        _apply_checked_state(plan.shopping_list, plan_row.checked_ingredients)
        return plan


def filtered_shopping_list(days: List[str]) -> List[Ingredient]:
    """Returns the clean, consolidated shopping list for just the given subset of days (see
    AIClient.filter_ingredients_by_days) - an instant, AI-free computation over the current plan's
    per-day breakdown. Checked-off state is applied from the same shared, name-keyed set as the
    "Gesamt" list (see _apply_checked_state), so it's consistent between filtered and unfiltered
    views instead of being lost while filtering."""
    with db.SessionLocal() as session:
        plan_row = _latest_plan_row(session)
        if plan_row is None:
            return []
        ingredients_by_day = {
            tag: [Ingredient.from_dict(i) for i in items]
            for tag, items in _ingredients_by_day_for_row(plan_row).items()
        }
        checked_names = plan_row.checked_ingredients
    items = AIClient.filter_ingredients_by_days(ingredients_by_day, days)
    return _apply_checked_state(items, checked_names)


def set_ingredient_checked(name: str, checked: bool) -> bool:
    """Checks/unchecks an ingredient by name in the current (latest) plan - the mechanism the day
    filter's checkboxes use, since a filtered view's items have no stable index into shopping_list
    (see _apply_checked_state). Also what set_shopping_list_checked (the index-based, "Gesamt"-list
    endpoint) delegates to under the hood, so both ultimately update the same shared state."""
    with db.SessionLocal() as session:
        plan_row = _latest_plan_row(session)
        if plan_row is None:
            return False
        name_cf = name.strip().casefold()
        names = {n.casefold() for n in (plan_row.checked_ingredients or [])}
        if checked:
            names.add(name_cf)
        else:
            names.discard(name_cf)
        plan_row.checked_ingredients = sorted(names)
        session.commit()
        return True
