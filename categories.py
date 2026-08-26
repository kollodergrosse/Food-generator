"""Shopping-list categories: purely deterministic (no AI call) grouping of ingredients into the
kind of sections a supermarket shopping list is usually organized by, so the list is easier to work
through while actually shopping. Kept in its own module (rather than alongside the other
deterministic ingredient tables in ai_client.py) so models.py can call it from Ingredient.to_dict()
without an ai_client <-> models circular import."""
import re

# Checked in this order, so a keyword only needs to be listed under the FIRST category it should
# ever resolve to. Word-boundary matching means a compound German word (e.g. "Frühlingszwiebeln")
# only matches a keyword that's the WHOLE compound or one of its halves split by a non-letter
# character - "zwiebeln" alone would NOT match inside "frühlingszwiebeln" (no boundary before it),
# which is why compounds worth recognizing (frühlingszwiebel, kokosmilch, rotweinessig, ...) are
# listed as their own explicit keyword rather than assumed to follow from their parts.
_CATEGORY_KEYWORDS: dict[str, set[str]] = {
    "Obst & Gemüse": {
        "obst", "gemüse", "zwiebel", "zwiebeln", "knoblauch", "knoblauchzehe", "knoblauchzehen",
        "frühlingszwiebel", "frühlingszwiebeln", "paprika", "tomate", "tomaten", "kirschtomate",
        "kirschtomaten", "cherrytomate", "cherrytomaten", "cocktailtomate", "cocktailtomaten",
        "gurke", "gurken", "salatgurke", "gewürzgurken", "zucchini", "aubergine", "auberginen",
        "kartoffel", "kartoffeln", "karotte", "karotten", "möhre", "möhren", "rotkohl", "weißkohl",
        "kohl", "kohlblätter", "grünkohl", "sauerkraut", "brokkoli", "blumenkohl", "spinat",
        "salat", "feldsalat", "kopfsalat", "eisbergsalat", "römersalat", "romanasalat",
        "salatmix", "salatblätter", "blattsalat", "blattsalate", "rucola", "chicorée", "lauch",
        "porree", "sellerie", "selleriestange", "selleriestangen", "sellerieknolle", "fenchel",
        "bete", "radieschen", "kürbis", "kürbiskerne", "mais", "maiskolben", "pommes", "erbsen",
        "spargel", "champignon", "champignons", "pilz", "pilze", "steinpilze", "avocado",
        "avocados", "apfel", "äpfel", "apfelmus", "birne", "birnen", "banane", "bananen",
        "zitrone", "zitronen", "zitronenschale", "limette", "limetten", "orange", "orangen",
        "mandarine", "mandarinen", "grapefruit", "erdbeere", "erdbeeren", "himbeere", "himbeeren",
        "heidelbeere", "heidelbeeren", "blaubeere", "blaubeeren", "brombeere", "brombeeren",
        "beere", "beeren", "preiselbeeren", "kirsche", "kirschen", "traube", "trauben",
        "pfirsich", "pfirsiche", "aprikose", "aprikosen", "pflaume", "pflaumen", "kiwi", "kiwis",
        "mango", "mangos", "ananas", "melone", "melonen", "wassermelone", "honigmelone",
        "granatapfel", "feige", "feigen", "artischocke", "artischockenherzen", "chili",
        "chilis", "chilischote", "chilischoten", "ingwer", "petersilie", "basilikum",
        "basilikumblätter", "dill", "schnittlauch", "koriander", "minze", "rosmarin", "majoran",
        "kräuter",
    },
    "Milchprodukte & Eier": {
        "milch", "buttermilch", "kokosmilch", "sahne", "schlagsahne", "joghurt", "quark", "käse",
        "bergkäse", "raclettekäse", "feta", "mozzarella", "parmesan", "gouda", "emmentaler",
        "gruyère", "frischkäse", "ziegenkäse", "halloumi", "ei", "eier", "butter", "butterschmalz",
        "margarine", "schmand", "sauerrahm", "rahm", "kefir", "ricotta",
    },
    "Fleisch, Wurst & Fisch": {
        "rinderhack", "hackfleisch", "rindfleisch", "rinderbraten", "rinderrouladen", "boeuf",
        "hähnchen", "hähnchenbrust", "hähnchenbrustfilet", "hühnchen", "hühnerbrustfilet", "huhn",
        "pute", "schweinefleisch", "schweinemedaillon", "schweinebraten", "schweinefilet",
        "kasseler", "kalbshaxe", "lammfleisch", "wildfleisch", "wildschwein", "wildschweinfleisch",
        "speck", "schinken", "kochschinken", "prosciutto", "würstchen", "wurst", "würste",
        "bratwurst", "bratwürste", "pinkelwurst", "salami", "bacon", "fisch", "fischfilet",
        "fischfilets", "lachs", "räucherlachs", "thunfisch", "garnelen", "garnelenspieße",
        "meeresfrüchte", "rehrücken", "gans", "ente", "speckwürfel", "pfefferkörner",
    },
    "Brot & Backwaren": {
        "brot", "semmelbrot", "baguette", "baguettebrötchen", "ciabatta", "toastbrot",
        "vollkornbrot", "weißbrot", "röstbrot", "fladenbrot", "fladenbrote", "brötchen",
        "vollkornbrötchen", "bagel", "bagels", "tortilla", "tortillas", "knödel", "semmelknödel",
        "semmelbrösel", "kartoffelknödel", "pizza", "pizzateig", "frühlingsrollenteig",
        "croissant", "croissants", "croûtons", "croutons",
    },
    "Getreide, Reis & Hülsenfrüchte": {
        "reis", "reismehl", "reisnudeln", "reispapier", "nudeln", "pasta", "makkaroni",
        "spätzle", "spätzlemehl", "couscous", "bulgur", "quinoa", "haferflocken", "müsli",
        "granola", "mehl", "speisestärke", "kichererbsen", "linsen", "bohnen", "kidneybohnen",
        "edamame", "hummus", "maultaschen", "risotto", "polenta",
    },
    "Gewürze & Backzutaten": {
        "salz", "saltz", "salt", "pfeffer", "zimt", "zimtstange", "kreuzkümmel", "curry",
        "currypulver", "kurkuma", "muskatnuss", "backpulver", "natron", "zucker",
        "vanillezucker", "vanilleextrakt", "honig", "marmelade", "erdbeermarmelade",
        "himbeermarmelade", "ahornsirup", "kakao", "hefe", "chiliflocken", "pizzagewürz", "senf",
        "kümmel", "kapern", "wacholderbeeren", "chiasamen", "samen", "körner", "sesamkörner",
        "nuss", "nüsse", "walnuss", "walnüsse", "mandel",
        "mandeln", "haselnuss", "haselnüsse", "erdnuss", "erdnüsse", "erdnussbutter", "rosinen",
        "lorbeer", "lorbeerblatt", "lorbeerblätter", "paprikapulver", "knoblpulver",
        "knoblauchpulver", "oregano", "thymian",
    },
    "Öle, Essig & Saucen": {
        "olivenöl", "sonnenblumenöl", "pflanzenöl", "sesamöl", "kürbiskernöl", "öl", "essig",
        "balsamico", "rotweinessig", "weißweinessig", "apfelessig", "reisessig", "sojasauce",
        "sojasoße", "tomatenmark", "worcestersauce", "worcestershiresauce", "tzatziki", "pesto",
        "dressing", "ketchup", "mayonnaise", "brühe", "gemüsebrühe", "rinderbrühe", "hühnerbrühe",
        "fischbrühe", "wildfond", "olive", "oliven",
    },
    "Getränke": {
        "wasser", "kokoswasser", "saft", "zitronensaft", "limettensaft", "orangensaft", "wein",
        "rotwein", "weißwein", "sekt", "bier", "kirschwasser", "kaffee", "tee",
    },
}


def categorize_ingredient(name: str) -> str:
    """Assigns a shopping-list category to an ingredient by matching whole word(s) in its name
    against a fixed keyword table - purely deterministic, so every rendered list (the "Gesamt"
    view and every day filter, see storage.filtered_shopping_list) stays instant with no AI call.
    Deliberately not an exhaustive list (same philosophy as the piece-weight/spoon-weight tables in
    ai_client.py) - falls back to "Sonstiges" for anything unrecognized rather than guessing.

    Both the name and every keyword are casefolded (not just lowercased) before matching - str.
    casefold() maps "ß" to "ss" (full Unicode case folding, unlike .lower()), so a keyword written
    with "ß" (e.g. "weißwein") would otherwise never match a name that's since been casefolded to
    "weisswein". Casefolding the keyword too makes the comparison consistent regardless of which
    spelling ends up on either side."""
    normalized = name.strip().casefold()
    for category, keywords in _CATEGORY_KEYWORDS.items():
        if any(re.search(r"\b" + re.escape(keyword.casefold()) + r"\b", normalized) for keyword in keywords):
            return category
    return "Sonstiges"
