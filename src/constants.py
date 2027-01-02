import math
import os

import pytz
from dotenv import load_dotenv

load_dotenv()

# config
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

def _parse_optional_int_env(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError:
        return None


# bot
BOT_KEY = os.getenv("BOT_KEY")
PAYMENT_CHANNEL_ID: int | None = _parse_optional_int_env("PAYMENT_CHANNEL_ID")
LOG_CHANNEL_ID: int | None = _parse_optional_int_env("LOG_CHANNEL_ID")
BOT_OWNER_ID: int | None = _parse_optional_int_env("BOT_OWNER_ID")
BOT_STATUS = "->> !info"
UNIFIED_CURRENCY = "HKD"
VALID_CHARS_SET = set("0123456789+-*/.(（）)")
IDENTIFIER_RE: str = r"^[a-z0-9_-]{1,32}$"
RESERVED_GROUP_NAMES: frozenset[str] = frozenset(
    {
        "server",
        "main",
        "all",
        "none",
        "list",
        "create",
        "edit",
        "info",
        "leave",
        "quit",
        "delete",
        "add",
        "remove",
        "rename",
        "currency",
        "channel",
        "help",
    }
)
SUPPORTED_CURRENCY = {
    "AED": "United Arab Emirates Dirham",
    "AFN": "Afghan Afghani",
    "ALL": "Albanian Lek",
    "AMD": "Armenian Dram",
    "ANG": "Netherlands Antillean Guilder",
    "AOA": "Angolan Kwanza",
    "ARS": "Argentine Peso",
    "AUD": "Australian Dollar",
    "AWG": "Aruban Florin",
    "AZN": "Azerbaijani Manat",
    "BAM": "Bosnia-Herzegovina Convertible Mark",
    "BBD": "Barbadian Dollar",
    "BDT": "Bangladeshi Taka",
    "BGN": "Bulgarian Lev",
    "BHD": "Bahraini Dinar",
    "BIF": "Burundian Franc",
    "BMD": "Bermudan Dollar",
    "BND": "Brunei Dollar",
    "BOB": "Bolivian Boliviano",
    "BRL": "Brazilian Real",
    "BSD": "Bahamian Dollar",
    "BTC": "Bitcoin",
    "BTN": "Bhutanese Ngultrum",
    "BWP": "Botswanan Pula",
    "BYN": "Belarusian Ruble",
    "BZD": "Belize Dollar",
    "CAD": "Canadian Dollar",
    "CDF": "Congolese Franc",
    "CHF": "Swiss Franc",
    "CLF": "Chilean Unit of Account (UF)",
    "CLP": "Chilean Peso",
    "CNH": "Chinese Yuan (Offshore)",
    "CNY": "Chinese Yuan",
    "COP": "Colombian Peso",
    "CRC": "Costa Rican Colón",
    "CUC": "Cuban Convertible Peso",
    "CUP": "Cuban Peso",
    "CVE": "Cape Verdean Escudo",
    "CZK": "Czech Republic Koruna",
    "DJF": "Djiboutian Franc",
    "DKK": "Danish Krone",
    "DOP": "Dominican Peso",
    "DZD": "Algerian Dinar",
    "EGP": "Egyptian Pound",
    "ERN": "Eritrean Nakfa",
    "ETB": "Ethiopian Birr",
    "EUR": "Euro",
    "FJD": "Fijian Dollar",
    "FKP": "Falkland Islands Pound",
    "GBP": "British Pound Sterling",
    "GEL": "Georgian Lari",
    "GGP": "Guernsey Pound",
    "GHS": "Ghanaian Cedi",
    "GIP": "Gibraltar Pound",
    "GMD": "Gambian Dalasi",
    "GNF": "Guinean Franc",
    "GTQ": "Guatemalan Quetzal",
    "GYD": "Guyanaese Dollar",
    "HKD": "Hong Kong Dollar",
    "HNL": "Honduran Lempira",
    "HRK": "Croatian Kuna",
    "HTG": "Haitian Gourde",
    "HUF": "Hungarian Forint",
    "IDR": "Indonesian Rupiah",
    "ILS": "Israeli New Sheqel",
    "IMP": "Manx pound",
    "INR": "Indian Rupee",
    "IQD": "Iraqi Dinar",
    "IRR": "Iranian Rial",
    "ISK": "Icelandic Króna",
    "JEP": "Jersey Pound",
    "JMD": "Jamaican Dollar",
    "JOD": "Jordanian Dinar",
    "JPY": "Japanese Yen",
    "KES": "Kenyan Shilling",
    "KGS": "Kyrgystani Som",
    "KHR": "Cambodian Riel",
    "KMF": "Comorian Franc",
    "KPW": "North Korean Won",
    "KRW": "South Korean Won",
    "KWD": "Kuwaiti Dinar",
    "KYD": "Cayman Islands Dollar",
    "KZT": "Kazakhstani Tenge",
    "LAK": "Laotian Kip",
    "LBP": "Lebanese Pound",
    "LKR": "Sri Lankan Rupee",
    "LRD": "Liberian Dollar",
    "LSL": "Lesotho Loti",
    "LYD": "Libyan Dinar",
    "MAD": "Moroccan Dirham",
    "MDL": "Moldovan Leu",
    "MGA": "Malagasy Ariary",
    "MKD": "Macedonian Denar",
    "MMK": "Myanma Kyat",
    "MNT": "Mongolian Tugrik",
    "MOP": "Macanese Pataca",
    "MRU": "Mauritanian Ouguiya",
    "MUR": "Mauritian Rupee",
    "MVR": "Maldivian Rufiyaa",
    "MWK": "Malawian Kwacha",
    "MXN": "Mexican Peso",
    "MYR": "Malaysian Ringgit",
    "MZN": "Mozambican Metical",
    "NAD": "Namibian Dollar",
    "NGN": "Nigerian Naira",
    "NIO": "Nicaraguan Córdoba",
    "NOK": "Norwegian Krone",
    "NPR": "Nepalese Rupee",
    "NZD": "New Zealand Dollar",
    "OMR": "Omani Rial",
    "PAB": "Panamanian Balboa",
    "PEN": "Peruvian Nuevo Sol",
    "PGK": "Papua New Guinean Kina",
    "PHP": "Philippine Peso",
    "PKR": "Pakistani Rupee",
    "PLN": "Polish Zloty",
    "PYG": "Paraguayan Guarani",
    "QAR": "Qatari Rial",
    "RON": "Romanian Leu",
    "RSD": "Serbian Dinar",
    "RUB": "Russian Ruble",
    "RWF": "Rwandan Franc",
    "SAR": "Saudi Riyal",
    "SBD": "Solomon Islands Dollar",
    "SCR": "Seychellois Rupee",
    "SDG": "Sudanese Pound",
    "SEK": "Swedish Krona",
    "SGD": "Singapore Dollar",
    "SHP": "Saint Helena Pound",
    "SLL": "Sierra Leonean Leone",
    "SOS": "Somali Shilling",
    "SRD": "Surinamese Dollar",
    "SSP": "South Sudanese Pound",
    "STD": "São Tomé and Príncipe Dobra (pre-2018)",
    "STN": "São Tomé and Príncipe Dobra",
    "SVC": "Salvadoran Colón",
    "SYP": "Syrian Pound",
    "SZL": "Swazi Lilangeni",
    "THB": "Thai Baht",
    "TJS": "Tajikistani Somoni",
    "TMT": "Turkmenistani Manat",
    "TND": "Tunisian Dinar",
    "TOP": "Tongan Pa'anga",
    "TRY": "Turkish Lira",
    "TTD": "Trinidad and Tobago Dollar",
    "TWD": "New Taiwan Dollar",
    "TZS": "Tanzanian Shilling",
    "UAH": "Ukrainian Hryvnia",
    "UGX": "Ugandan Shilling",
    "USD": "United States Dollar",
    "UYU": "Uruguayan Peso",
    "UZS": "Uzbekistan Som",
    "VEF": "Venezuelan Bolívar Fuerte (Old)",
    "VES": "Venezuelan Bolívar Soberano",
    "VND": "Vietnamese Dong",
    "VUV": "Vanuatu Vatu",
    "WST": "Samoan Tala",
    "XAF": "CFA Franc BEAC",
    "XAG": "Silver Ounce",
    "XAU": "Gold Ounce",
    "XCD": "East Caribbean Dollar",
    "XDR": "Special Drawing Rights",
    "XOF": "CFA Franc BCEAO",
    "XPD": "Palladium Ounce",
    "XPF": "CFP Franc",
    "XPT": "Platinum Ounce",
    "YER": "Yemeni Rial",
    "ZAR": "South African Rand",
    "ZMW": "Zambian Kwacha",
    "ZWL": "Zimbabwean Dollar",
}

# digits
ROUND_OFF_DP = 3
EXCHANGE_RATE_ROUND_OFF_DP = 6
LOG_SHOW_NUMBER = 10
MENU_TIMEOUT = 3600.0
UNDO_TIMEOUT = 3600.0
ENCRYPTED_DELETE_TIMEOUT = 15

# koyeb
KOYEB_PUBLIC_LINK = os.getenv("KOYEB_PUBLIC_LINK")
TIMEZONE = pytz.timezone(
    "Asia/Hong_Kong"
)  # ensure consistency between firestore and discord

# firebase
FIREBASE_KEY_PATH = "discord-payment-bot-firebase-adminsdk.json"
FIREBASE_KEY = {
    "type": "service_account",
    "project_id": os.getenv("PROJECT_ID"),
    "private_key_id": os.getenv("PRIVATE_KEY_ID"),
    "private_key": (os.getenv("PRIVATE_KEY") or "").replace("\\n", "\n"),
    "client_email": os.getenv("CLIENT_EMAIL"),
    "client_id": os.getenv("CLIENT_ID"),
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
    "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
    "client_x509_cert_url": os.getenv("CLIENT_X509_CERT_URL"),
    "universe_domain": "googleapis.com",
}

# open exchange rate (for exchange rates)
OPEN_EXCHANGE_RATE_API_KEY = os.getenv("OPEN_EXCHANGE_RATE_API_KEY")


def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


# llm / multimodal payment input / web sessions
APP_PUBLIC_URL: str = os.getenv("APP_PUBLIC_URL", "").strip().rstrip("/")
LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "gemini").strip().lower() or "gemini"
LLM_MODEL: str = os.getenv("LLM_MODEL", "").strip()
LLM_REASONING_EFFORT: str = os.getenv("LLM_REASONING_EFFORT", "").strip()
LLM_IMAGE_PROVIDER: str = os.getenv("LLM_IMAGE_PROVIDER", "").strip().lower()
LLM_IMAGE_MODEL: str = os.getenv("LLM_IMAGE_MODEL", "").strip()
LLM_IMAGE_REASONING_EFFORT: str = os.getenv("LLM_IMAGE_REASONING_EFFORT", "").strip()
LLM_AUDIO_PROVIDER: str = os.getenv("LLM_AUDIO_PROVIDER", "").strip().lower()
LLM_AUDIO_MODEL: str = os.getenv("LLM_AUDIO_MODEL", "").strip()
LLM_AUDIO_REASONING_EFFORT: str = os.getenv("LLM_AUDIO_REASONING_EFFORT", "").strip()
LLM_TEXT_PROVIDER: str = os.getenv("LLM_TEXT_PROVIDER", "").strip().lower()
LLM_TEXT_MODEL: str = os.getenv("LLM_TEXT_MODEL", "").strip()
LLM_TEXT_REASONING_EFFORT: str = os.getenv("LLM_TEXT_REASONING_EFFORT", "").strip()
OPENAI_TRANSCRIBE_MODEL: str = (
    os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-mini-transcribe").strip()
    or "gpt-4o-mini-transcribe"
)
LLM_TIMEOUT_SECONDS: float = _parse_positive_float_env("LLM_TIMEOUT_SECONDS", 45.0)
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "").strip()
DEEPSEEK_API_KEY: str = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL: str = (
    os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
    or "https://api.deepseek.com"
)
SESSION_TTL_SECONDS: int = 2 * 60 * 60

# emoji
EMOJI_MAPPING = {
    "A": "🇦",
    "B": "🇧",
    "C": "🇨",
    "D": "🇩",
    "E": "🇪",
    "F": "🇫",
    "G": "🇬",
    "H": "🇭",
    "I": "🇮",
    "J": "🇯",
    "K": "🇰",
    "L": "🇱",
    "M": "🇲",
    "N": "🇳",
    "O": "🇴",
    "P": "🇵",
    "Q": "🇶",
    "R": "🇷",
    "S": "🇸",
    "T": "🇹",
    "U": "🇺",
    "V": "🇻",
    "W": "🇼",
    "X": "🇽",
    "Y": "🇾",
    "Z": "🇿",
    "0": "0️⃣",
    "1": "1️⃣",
    "2": "2️⃣",
    "3": "3️⃣",
    "4": "4️⃣",
    "5": "5️⃣",
    "6": "6️⃣",
    "7": "7️⃣",
    "8": "8️⃣",
    "9": "9️⃣",
    "+": "➕",
    "-": "➖",
    "*": "✖️",
    "/": "➗",
    "?": "❓",
    "TICK": "✅",
    "CROSS": "❌",
}

BOT_INFO_SECTIONS: tuple[tuple[str, str], ...] = (
    (
        "General",
        "\n".join(
            [
                "- `!info`: Show this help guide.",
                "- `!status`: Check whether the bot is configured and active in this server.",
                "- `!switch`: Toggle the bot on or off for this server (admin).",
                "- `!list [group]`, `!l [group]`: Show balances (`-g <group>` or positional name).",
                "- `!history [-g group] [type] [n]`: Show recent logs (`payment`/`manage`/`read`/`others`/`all`, default 10).",
                "- `!currencies`: List all supported currency codes.",
            ]
        ),
    ),
    (
        "Setup & Users",
        "\n".join(
            [
                "- `!setup`, `!config`: Configure payment/log channels, base currency, and quick-add users (admin). Shorthand: `!setup <#pay> [#log] [-CUR]`.",
                "- `!users`: List registered bot users and linked Discord accounts.",
                "- `!create <name> [@user]`: Register a bot user (main payment channel).",
                "- `!link <name> @user` / `!unlink <name>`: Link or unlink a Discord account (main payment channel).",
                "- `!delete <name>`: Delete a user with `$0` balance across all ledgers (main payment channel).",
            ]
        ),
    ),
    (
        "Groups",
        "\n".join(
            [
                "- `!groups`, `!group list`: List custom groups you belong to.",
                "- `!group create [name] [u1,u2,...] [-CUR]`: Create a custom group via UI or text.",
                "- `!group info <name>`: Show group settings, members, and balances.",
                "- `!group edit <name>`: Open the interactive group editor.",
                "- `!group add|remove <name> <u1,u2,...>`: Add members or remove `$0` members.",
                "- `!group rename <old> <new>` / `!group currency <name> <CUR>` / `!group channel <name> <payment|log> <#ch|clear>`: Update group settings.",
                "- `!group leave <name>` / `!group delete <name>`: Leave (`$0` balance) or delete (all `$0`) a group.",
            ]
        ),
    ),
    (
        "Payment",
        "\n".join(
            [
                "- `@bot`: Open the instant web payment UI (multi-entry `Owe` / `Pay back` + optional receipt scan).",
                "- `@bot` + image: Parse a receipt with AI and open the web splitter.",
                "- `@bot <free text>` (or reply `@bot` to a text/voice message): Parse natural-language payments with AI and preview before confirming.",
                "- Voice Message (in a payment channel): Auto-parse spoken payments and preview before confirming.",
                "- `!pm [-g group]`: Open the interactive payment UI (with group switcher).",
                "- `!pm [-g group] [title]` + image: Parse a receipt with AI and open the web splitter.",
                "- `!pm [-g group] [note]` + audio: Parse an audio clip with AI and preview before confirming.",
                "- `!pm [-g group] <payers> <owe|payback|pay|paid> <payee> <amount> [-CUR] [sc] [reason]`: Record a payment directly.",
            ]
        ),
    ),
    (
        "Utilities",
        "\n".join(
            [
                "- `!encrypt` (`!enc`) / `!decrypt` (`!dec`): Encrypt or decrypt a message with a key.",
                "- `!log`: Personal bookkeeping log.",
                "- `!emoji <text>`: Convert text into regional-indicator emojis.",
            ]
        ),
    ),
)


def build_help_embed_text() -> str:
    """Build the Discord Embed description (< 4096 chars) for `!info`."""
    blocks = [f"### {heading}\n{body}" for heading, body in BOT_INFO_SECTIONS]
    return (
        "Manage and record payments across servers and custom groups.\n\n"
        + "\n\n".join(blocks)
        + "\n\nDeveloped by __Jaga Chau__ 25-12-2023"
    )


BOT_DESCRIPTION = build_help_embed_text()
