"""Configuration for the Amazon Order Enrichment Pipeline."""

import json
import os
from pathlib import Path

# --- Paths ---
# All state lives under one base dir, STATE_DIR (default /state). Logs go to
# stdout only.
STATE_DIR = Path(os.getenv("STATE_DIR", "/state"))
DB_PATH = Path(os.getenv("AMAZON_DB_PATH", str(STATE_DIR / "amazon_orders.db")))
# amazon-orders library files: debug output dir, and its config.yml + cookie jar
# (kept so a logged-in session survives between runs).
OUTPUT_DIR = Path(os.getenv("AMAZON_OUTPUT_DIR", str(STATE_DIR / "amazon-output")))
AMAZONORDERS_CONFIG_DIR = Path(os.getenv("AMAZONORDERS_CONFIG_DIR", str(STATE_DIR / "amazonorders")))

# --- Firefly III API ---
# FIREFLY_URL, or the older name FIREFLY_API_URL.
FIREFLY_API_URL = (os.getenv("FIREFLY_URL") or os.getenv("FIREFLY_API_URL")
                   or "https://firefly.internal.tnwks.us")


def get_firefly_token() -> str:
    """Firefly III API token from FIREFLY_TOKEN, else from the file named by
    FIREFLY_TOKEN_FILE (or FIREFLY_TOKEN_PATH). The file is either the JSON
    {"token": "..."} written by the old host setup or the bare token."""
    token = os.getenv("FIREFLY_TOKEN", "").strip()
    if token:
        return token
    path = os.getenv("FIREFLY_TOKEN_FILE", "").strip() or os.getenv("FIREFLY_TOKEN_PATH", "").strip()
    if not path:
        raise RuntimeError("Set FIREFLY_TOKEN or FIREFLY_TOKEN_FILE")
    with open(path) as f:
        raw = f.read().strip()
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    return data["token"] if isinstance(data, dict) else raw


# --- Amazon Credentials (env vars only, never hardcoded) ---
AMAZON_USERNAME_VAR = "AMAZON_USERNAME"
AMAZON_PASSWORD_VAR = "AMAZON_PASSWORD"
AMAZON_OTP_SECRET_VAR = "AMAZON_OTP_SECRET_KEY"

# --- Transaction Matching ---
MATCH_DATE_WINDOW_DAYS = 3
MATCH_AMOUNT_TOLERANCE = 0.0  # exact match by default

# --- Category Keyword Mappings ---
# Ordered list of (pattern, category) tuples — checked top to bottom, first match wins.
# More specific patterns MUST come before generic ones.
CATEGORY_KEYWORDS = [
    # Pets (before generic "food", "collar", etc.)
    ("dog food", "Pet Food & Supplies"),
    ("cat food", "Pet Food & Supplies"),
    ("cat litter", "Pet Food & Supplies"),
    ("pet food", "Pet Food & Supplies"),
    ("dog treat", "Pet Food & Supplies"),
    ("dog bed", "Pet Food & Supplies"),
    ("dog toy", "Pet Food & Supplies"),
    ("pet", "Pet Food & Supplies"),
    ("leash", "Pet Food & Supplies"),
    ("aquarium", "Pet Food & Supplies"),
    ("fish tank", "Pet Food & Supplies"),
    # Baby (before generic terms)
    ("diaper", "Kids"),
    ("baby", "Kids"),
    ("infant", "Kids"),
    ("pacifier", "Kids"),
    ("stroller", "Kids"),
    ("nursery", "Kids"),
    # Auto (before generic "car", "filter")
    ("car seat", "Auto & Transport"),
    ("dash cam", "Auto & Transport"),
    ("floor mat", "Auto & Transport"),
    ("motor oil", "Auto & Transport"),
    ("automotive", "Auto & Transport"),
    ("wiper", "Auto & Transport"),
    ("tire", "Auto & Transport"),
    ("air filter", "Auto & Transport"),
    # Kitchen / Home (before generic "coffee", "water")
    ("coffee maker", "Home"),
    ("water filter", "Home"),
    ("knife set", "Home"),
    ("cutting board", "Home"),
    ("tupperware", "Home"),
    ("kitchen", "Home"),
    ("spatula", "Home"),
    ("blender", "Home"),
    # Electronics (specific combos before generic)
    ("echo dot", "Electronics"),
    ("fire tv", "Electronics"),
    ("ring doorbell", "Electronics"),
    ("smart plug", "Electronics"),
    ("surge protector", "Electronics"),
    ("power strip", "Electronics"),
    ("hard drive", "Electronics"),
    ("flash drive", "Electronics"),
    ("mouse pad", "Electronics"),
    ("cable", "Electronics"),
    ("charger", "Electronics"),
    ("adapter", "Electronics"),
    ("hdmi", "Electronics"),
    ("usb", "Electronics"),
    ("battery", "Electronics"),
    ("bluetooth", "Electronics"),
    ("headphone", "Electronics"),
    ("earbud", "Electronics"),
    ("speaker", "Electronics"),
    ("keyboard", "Electronics"),
    ("webcam", "Electronics"),
    ("monitor", "Electronics"),
    ("ssd", "Electronics"),
    ("kindle", "Electronics"),
    ("alexa", "Electronics"),
    # Groceries
    ("grocery", "Groceries"),
    ("snack", "Groceries"),
    ("cereal", "Groceries"),
    ("protein bar", "Groceries"),
    ("tea bag", "Groceries"),
    ("sparkling water", "Groceries"),
    ("vitamin water", "Groceries"),
    # Home Supplies
    ("laundry detergent", "Home"),
    ("paper towel", "Home"),
    ("toilet paper", "Home"),
    ("air freshener", "Home"),
    ("trash bag", "Home"),
    ("curtain", "Home"),
    ("pillow", "Home"),
    ("bedding", "Home"),
    ("sheet", "Home"),
    ("towel", "Home"),
    ("blanket", "Home"),
    ("mattress", "Home"),
    ("candle", "Home"),
    ("cleaning", "Home"),
    ("sponge", "Home"),
    ("container", "Home"),
    ("pan", "Home"),
    ("pot", "Home"),
    # Home Improvement
    ("light bulb", "Home Improvement"),
    ("shelf", "Home Improvement"),
    ("mount", "Home Improvement"),
    ("drill", "Home Improvement"),
    ("screw", "Home Improvement"),
    ("paint", "Home Improvement"),
    ("garden", "Home Improvement"),
    ("plant", "Home Improvement"),
    ("soil", "Home Improvement"),
    ("seed", "Home Improvement"),
    ("hose", "Home Improvement"),
    ("lawn", "Home Improvement"),
    ("fertilizer", "Home Improvement"),
    # Furnishings
    ("furniture", "Furnishings"),
    ("desk", "Furnishings"),
    ("chair", "Furnishings"),
    ("lamp", "Furnishings"),
    ("rug", "Furnishings"),
    ("bookcase", "Furnishings"),
    # Clothing
    ("shirt", "Clothing"),
    ("pants", "Clothing"),
    ("dress", "Clothing"),
    ("jacket", "Clothing"),
    ("coat", "Clothing"),
    ("sock", "Clothing"),
    ("underwear", "Clothing"),
    ("shoe", "Clothing"),
    ("boot", "Clothing"),
    ("sandal", "Clothing"),
    ("hat", "Clothing"),
    ("glove", "Clothing"),
    ("scarf", "Clothing"),
    ("belt", "Clothing"),
    # Health
    ("vitamin", "Health"),
    ("supplement", "Health"),
    ("medicine", "Health"),
    ("bandage", "Health"),
    ("first aid", "Health"),
    ("thermometer", "Health"),
    ("toothbrush", "Health"),
    ("toothpaste", "Health"),
    ("floss", "Health"),
    ("shampoo", "Health"),
    ("conditioner", "Health"),
    ("lotion", "Health"),
    ("sunscreen", "Health"),
    ("deodorant", "Health"),
    # Books
    ("textbook", "Books"),
    ("paperback", "Books"),
    ("hardcover", "Books"),
    ("novel", "Books"),
    ("book", "Books"),
    # Toys
    ("lego", "Kids"),
    ("puzzle", "Kids"),
    ("board game", "Kids"),
    ("action figure", "Kids"),
    ("nerf", "Kids"),
    ("playset", "Kids"),
    ("doll", "Kids"),
    ("toy", "Kids"),
    # Office
    ("ink cartridge", "Shopping"),
    ("sticky note", "Shopping"),
    ("label maker", "Shopping"),
    ("stapler", "Shopping"),
    ("binder", "Shopping"),
    ("printer", "Shopping"),
    ("envelope", "Shopping"),
    ("pencil", "Shopping"),
    ("notebook", "Shopping"),
    # Subscriptions
    ("subscribe & save", "Shopping"),
    ("subscription", "Shopping"),
    ("prime", "Shopping"),
    ("membership", "Shopping"),
    # Groceries — cooking ingredients & pantry
    ("flour", "Groceries"),
    ("salt", "Groceries"),
    ("sugar", "Groceries"),
    ("cocoa", "Groceries"),
    ("cacao", "Groceries"),
    ("spice", "Groceries"),
    ("seasoning", "Groceries"),
    ("olive oil", "Groceries"),
    ("vinegar", "Groceries"),
    ("charcoal", "Groceries"),
    ("sprinkles", "Groceries"),
    ("yogurt", "Groceries"),
    ("stroopwafel", "Groceries"),
    ("wafel", "Groceries"),
    ("protein powder", "Groceries"),
    ("protein blend", "Groceries"),
    ("baking cup", "Groceries"),
    ("stumptown", "Groceries"),
    ("tiesta tea", "Groceries"),
    ("tea", "Groceries"),
    ("lavender essential", "Health"),
    ("essential oil", "Health"),
    ("aromatherapy", "Health"),
    ("probiotic", "Health"),
    # Cleaning / home supplies
    ("dishwasher", "Home"),
    ("dish soap", "Home"),
    ("clorox", "Home"),
    ("disinfect", "Home"),
    ("toiletwan", "Home"),
    ("toilet", "Home"),
    ("grease cup", "Home"),
    ("drip pan", "Home"),
    ("griddle", "Home"),
    ("garbage disposal", "Home Improvement"),
    ("insink", "Home Improvement"),
    ("compostable bag", "Home"),
    ("sous vide", "Home"),
    ("mason jar", "Home"),
    ("restorer", "Home"),
    ("rejuvenate", "Home"),
    ("scrub sponge", "Home"),
    ("loofah", "Home"),
    ("cleancult", "Home"),
    ("molly's suds", "Home"),
    ("laundry", "Home"),
    ("detergent", "Home"),
    ("blueland", "Home"),
    ("colander", "Home"),
    ("decanter", "Home"),
    ("wine decant", "Home"),
    ("cork ball", "Home"),
    ("ice cream scoop", "Home"),
    ("nitrile glove", "Home"),
    ("disposable glove", "Home"),
    ("ninestars", "Home"),
    # Personal care / beauty
    ("facial", "Health"),
    ("cleanser", "Health"),
    ("micellar", "Health"),
    ("cerave", "Health"),
    ("feminine wash", "Health"),
    ("body wash", "Health"),
    ("body wipe", "Health"),
    ("shower wipe", "Health"),
    ("shower steamer", "Health"),
    ("magnesium", "Health"),
    ("magnesi-om", "Health"),
    ("moon juice", "Health"),
    ("mascara", "Health"),
    ("well people", "Health"),
    ("schmidt's", "Health"),
    ("sonicare", "Health"),
    ("nerve complex", "Health"),
    ("euromedica", "Health"),
    ("heated neck", "Health"),
    ("sharper image", "Health"),
    ("plant therapy", "Health"),
    ("babo botanical", "Health"),
    # Phone / tech accessories
    ("phone case", "Electronics"),
    ("screen protector", "Electronics"),
    ("spigen", "Electronics"),
    ("pixel", "Electronics"),
    ("camera lens protector", "Electronics"),
    ("sticker printer", "Electronics"),
    ("mini printer", "Electronics"),
    ("printpod", "Electronics"),
    ("monitor light", "Electronics"),
    ("displayport", "Electronics"),
    ("ethernet", "Electronics"),
    ("dell", "Electronics"),
    ("laptop charger", "Electronics"),
    ("techmatte", "Electronics"),
    ("lightning adapter", "Electronics"),
    ("shokz", "Electronics"),
    ("bone conduction", "Electronics"),
    ("headphone", "Electronics"),
    ("tpms", "Auto & Transport"),
    # Auto — Tesla/vehicle specific
    ("tesla", "Auto & Transport"),
    ("grille mesh", "Auto & Transport"),
    ("windshield repair", "Auto & Transport"),
    ("rain-x", "Auto & Transport"),
    ("diesel", "Auto & Transport"),
    ("noco", "Auto & Transport"),
    ("battery charger", "Auto & Transport"),
    ("lifting jack", "Auto & Transport"),
    ("chirano", "Auto & Transport"),
    # Kids party / decorations
    ("birthday decoration", "Kids"),
    ("birthday candle", "Kids"),
    ("party supplies", "Kids"),
    ("temporary tattoo", "Kids"),
    ("mermaid", "Kids"),
    ("spider themed", "Kids"),
    ("cake topper", "Kids"),
    ("bunco", "Kids"),
    ("board game", "Kids"),
    ("call to adventure", "Kids"),
    ("frisbee", "Kids"),
    ("flying disc", "Kids"),
    ("cosplay", "Clothing"),
    ("costume", "Clothing"),
    ("pajama", "Clothing"),
    ("onesie", "Clothing"),
    ("hoodie", "Clothing"),
    ("fleece", "Clothing"),
    ("jumpsuit", "Clothing"),
    ("sneaker", "Clothing"),
    ("reebok", "Clothing"),
    ("fashion tape", "Clothing"),
    ("clothing tape", "Clothing"),
    # Swim
    ("swim", "Clothing"),
    ("nose clip", "Clothing"),
    ("nose plug", "Clothing"),
    ("float jacket", "Clothing"),
    # Fitness
    ("dumbbell", "Health"),
    ("exercise band", "Health"),
    ("resistance band", "Health"),
    ("yoga ball", "Health"),
    ("exercise ball", "Health"),
    # Kids / learning
    ("leapfrog", "Kids"),
    ("imagine ink", "Kids"),
    ("sticker", "Kids"),
    ("marker", "Kids"),
    ("stencil", "Kids"),
    ("crochet", "Books"),
    ("amigurumi", "Books"),
    # Home décor / bedding
    ("quilt", "Home"),
    ("picture hanging", "Home Improvement"),
    ("magnet", "Home Improvement"),
    ("neodymium", "Home Improvement"),
    ("door draft", "Home Improvement"),
    ("door sweep", "Home Improvement"),
    ("door buddy", "Home Improvement"),
    ("door stopper", "Home Improvement"),
    ("door strap", "Home Improvement"),
    ("water filter", "Home Improvement"),
    ("frizzlife", "Home Improvement"),
    ("waterdrop", "Home Improvement"),
    ("filtrete", "Home Improvement"),
    ("furnace filter", "Home Improvement"),
    ("air filter", "Home Improvement"),
    # Outdoor / camping
    ("camping chair", "Shopping"),
    ("kelty", "Shopping"),
    # Pet supplies
    ("cat litter", "Pet Food & Supplies"),
    ("boxie", "Pet Food & Supplies"),
    ("nulo", "Pet Food & Supplies"),
    ("cat food", "Pet Food & Supplies"),
    ("door buddy", "Pet Food & Supplies"),
    # Books
    ("micro-frontend", "Books"),
    ("conversation deck", "Books"),
    ("fair play", "Books"),
    # Generic fallbacks (last)
    ("food", "Groceries"),
    ("coffee", "Groceries"),
    ("dog", "Pet Food & Supplies"),
    ("cat collar", "Pet Food & Supplies"),
    ("treats", "Pet Food & Supplies"),
    ("car", "Auto & Transport"),
    ("hook", "Home Improvement"),
    ("pen", "Shopping"),
]

# --- LLM Settings (for Tier 2 classification fallback) ---
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "anthropic")  # "anthropic" or "openai"
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
LLM_MAX_RETRIES = 2

# --- Logging ---
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
