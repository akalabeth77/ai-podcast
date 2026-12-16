#!/usr/bin/env python3
"""
Týždenný AI Podcast Generátor
-----------------------------
Každý pondelok:
1. Stiahne najnovšie AI novinky z RSS feedov
2. Vygeneruje podcast skript cez Gemini a nechá ho jazykovo skontrolovať (2. prechod)
3. Skonvertuje text na reč cez edge-tts (ZADARMO, mužský slovenský hlas)
4. Uloží MP3 a aktualizuje RSS feed pre Spotify

Prerekvizity:
    pip install feedparser openai edge-tts httpx python-dateutil
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import edge_tts
import feedparser
import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI


# ─────────────────────────────────────────────────────────────
#  KONFIGURÁCIA – uprav podľa seba
# ─────────────────────────────────────────────────────────────

PODCAST_TITLE = "Kolby AI Podcast"
PODCAST_DESCRIPTION = (
    "Kolby AI Podcast je týždenný slovenský podcast o umelej inteligencii. "
    "Každý pondelok ti v skratke poviem, čo sa nové dialo vo svete AI – nové modely, "
    "nástroje, výskum aj praktické tipy ako AI využiť v bežnom živote. "
    "Moderuje AI hlas, obsah generuje Gemini, správy čerpám z overených zdrojov. "
    "Ideálne na rannú kávu alebo cestou do práce."
)
PODCAST_LANGUAGE = "sk"
PODCAST_AUTHOR = "Andrej Kolbaský"
PODCAST_EMAIL = "andrej.kolbasky@gmail.com"
PODCAST_IMAGE_URL = "https://akalabeth77.github.io/ai-podcast/cover.png"

# Hlasy (edge-tts) v poradí skúšania – ak prvý zlyhá na celej epizóde, použije sa ďalší.
# Prepísať sa dá env premennou TTS_VOICES (čiarkou oddelený zoznam).
# Všetky dostupné hlasy: edge-tts --list-voices | grep -E "sk-SK|Multilingual"
TTS_VOICES = ["sk-SK-LukasNeural", "sk-SK-ViktoriaNeural"]

# Všetky dátumy (názov súboru, deň v skripte, ID epizódy) sa počítajú v tomto pásme –
# GitHub runner beží v UTC a cron často mešká až za polnoc.
LOCAL_TZ = ZoneInfo("Europe/Bratislava")

# Tempo reči: +0% = normálne, +10% = rýchlejšie, -10% = pomalšie
TTS_RATE = "+5%"

# Koľko článkov spracovať (viac = dlhší podcast)
MAX_ARTICLES = 8

# LLM poskytovatelia v poradí, v akom sa skúšajú. Keď jeden zlyhá (402 = minutý
# kredit/kvóta, 429 = rate limit, 5xx, prípadne príliš krátky skript), skúsi sa ďalší.
# Modely sa dajú prepísať env premennými GEMINI_MODELS / OPENROUTER_MODELS
# (čiarkou oddelený zoznam).
# Claude cez Claude Code CLI a predplatné Claude Pro (token z `claude setup-token`
# v env CLAUDE_CODE_OAUTH_TOKEN). Lokálne stačí byť prihlásený a nastaviť USE_CLAUDE_CODE=1.
CLAUDE_MODELS = ["sonnet"]
CLAUDE_TIMEOUT_S = 900
GEMINI_MODELS = ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"]
OPENROUTER_MODELS = [
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "openrouter/free",   # router – sám vyberie aktuálne dostupný bezplatný model
]
# Pri automatickom výbere ďalších bezplatných modelov: preferované a vylúčené
OPENROUTER_PREFERRED = ["gemma", "nemotron-3-ultra", "deepseek", "llama", "qwen", "mistral", "ernie"]
OPENROUTER_EXCLUDED = ["code", "nano", "mini", "1.7b", "omni", "-vl"]
LLM_MAX_TOKENS = 16000
MIN_SCRIPT_WORDS = 2000

# Výstupné súbory
OUTPUT_DIR = Path("./output")
RSS_FILE = Path("./docs/feed.xml")   # GitHub Pages slúži z ./docs
EPISODES_FILE = Path("./docs/episodes.json")
SCRIPTS_DIR = Path("./docs/scripts")   # archív skriptov na spätnú kontrolu
USED_ARTICLES_FILE = Path("./docs/used_articles.json")


# ─────────────────────────────────────────────────────────────
#  RSS FEEDY – zdroje AI noviniek
# ─────────────────────────────────────────────────────────────

AI_NEWS_FEEDS = [
    # Technologické médiá – svet
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://arstechnica.com/tag/ai/feed/",
    # Priamo od AI spoločností
    "https://openai.com/blog/rss.xml",
    "https://www.anthropic.com/rss.xml",
    "https://huggingface.co/blog/feed.xml",
    # Komunita
    "https://hnrss.org/newest?q=LLM+AI+GPT+Claude&points=100",
    # MIT Technology Review
    "https://www.technologyreview.com/feed/",
    # EU / európska perspektíva
    "https://www.euractiv.com/sections/digital/feed/",
    "https://sciencebusiness.net/feed",
]

# Feedy špeciálne pre EU/SK sekciu
EU_SK_FEEDS = [
    "https://www.euractiv.com/sections/digital/feed/",
    "https://sciencebusiness.net/feed",
    "https://www.euractiv.com/sections/data-protection/feed/",
]


# ─────────────────────────────────────────────────────────────
#  POMOCNÉ FUNKCIE
# ─────────────────────────────────────────────────────────────

DAYS_SK = ["pondelok", "utorok", "streda", "štvrtok", "piatok", "sobota", "nedeľa"]
MONTHS_SK_GEN = ["januára", "februára", "marca", "apríla", "mája", "júna", "júla",
                 "augusta", "septembra", "októbra", "novembra", "decembra"]


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ)


def get_today_sk(now: datetime | None = None) -> str:
    """Dnešný dátum po slovensky, napr. 'pondelok 15. decembra 2026'."""
    now = now or now_local()
    return f"{DAYS_SK[now.weekday()]} {now.day}. {MONTHS_SK_GEN[now.month - 1]} {now.year}"


def clean_markdown(text: str) -> str:
    """Odstráni markdown formátovanie, ktoré by TTS čítal ako slová (hviezdičky a pod.)."""
    # Tučné a kurzíva: **text** a *text*
    text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', text)
    # Nadpisy: # Nadpis
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)
    # Citácie: > text
    text = re.sub(r'^>\s*', '', text, flags=re.MULTILINE)
    # Markdown linky: [text](url)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    # Horizontálne čiary
    text = re.sub(r'^[-*_]{3,}\s*$', '', text, flags=re.MULTILINE)
    # Odsadzovanie zoznamov: "- " alebo "* " na začiatku riadku
    text = re.sub(r'^[\-\*•]\s+', '', text, flags=re.MULTILINE)
    # Číslované zoznamy: "1. " na začiatku riadku (len ak nasledujú ďalší text)
    text = re.sub(r'^\d+\.\s+', '', text, flags=re.MULTILINE)
    # Kód: `code`
    text = re.sub(r'`([^`]+)`', r'\1', text)
    # Viacnásobné prázdne riadky → jeden
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


# ─────────────────────────────────────────────────────────────
#  KROK 1: Stiahni novinky
# ─────────────────────────────────────────────────────────────

def _parse_feed_articles(feed_urls: list[str], max_per_feed: int = 5, max_age_days: int = 7) -> list[dict]:
    """Pomocná funkcia – stiahne a vyčistí články zo zoznamu feedov."""
    today = datetime.now(timezone.utc).date()
    articles = []
    for feed_url in feed_urls:
        try:
            feed = feedparser.parse(feed_url, agent="AI-Podcast-Bot/1.0")
            for entry in feed.entries[:max_per_feed]:
                pub = entry.get("published_parsed") or entry.get("updated_parsed")
                if pub:
                    pub_date = datetime(*pub[:6], tzinfo=timezone.utc).date()
                    if (today - pub_date).days > max_age_days:
                        continue
                title = entry.get("title", "").strip()
                summary = entry.get("summary", "") or entry.get("description", "")
                summary = re.sub(r"<[^>]+>", " ", summary).strip()
                summary = re.sub(r"\s+", " ", summary)[:800]
                if title and len(title) > 10:
                    articles.append({
                        "title": title,
                        "summary": summary,
                        "url": entry.get("link", ""),
                        "source": feed.feed.get("title", feed_url),
                    })
        except Exception as e:
            print(f"  ⚠️  Chyba pri {feed_url}: {e}")
    return articles


def _deduplicate(articles: list[dict]) -> list[dict]:
    seen = set()
    unique = []
    for a in articles:
        key = a["title"].lower()[:60]
        if key not in seen:
            seen.add(key)
            unique.append(a)
    return unique


def load_used_articles(days: int = 7) -> set[str]:
    """Načíta URL a titulky článkov použitých v posledných N dňoch."""
    if not USED_ARTICLES_FILE.exists():
        return set()
    cutoff = datetime.now(timezone.utc).date()
    from datetime import timedelta
    cutoff -= timedelta(days=days)
    with open(USED_ARTICLES_FILE, encoding="utf-8") as f:
        records = json.load(f)
    used = set()
    for r in records:
        try:
            rec_date = datetime.strptime(r["date"], "%Y-%m-%d").date()
        except (KeyError, ValueError):
            continue
        if rec_date >= cutoff:
            if r.get("url"):
                used.add(r["url"])
            if r.get("title"):
                used.add(r["title"].lower()[:60])
    return used


def save_used_articles(articles: list[dict], date_str: str) -> None:
    """Uloží použité články do súboru pre budúcu deduplikáciu."""
    USED_ARTICLES_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing = []
    if USED_ARTICLES_FILE.exists():
        with open(USED_ARTICLES_FILE, encoding="utf-8") as f:
            existing = json.load(f)
    new_records = [
        {"url": a.get("url", ""), "title": a.get("title", ""), "date": date_str}
        for a in articles
    ]
    # Zachovaj záznamy z posledných 14 dní
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=14)).isoformat()
    existing = [r for r in existing if r.get("date", "") >= cutoff]
    existing.extend(new_records)
    with open(USED_ARTICLES_FILE, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)
    print(f"  💾 Uložených {len(new_records)} článkov do histórie použitých")


def _filter_used(articles: list[dict], used: set[str]) -> list[dict]:
    """Vyfiltruje články, ktoré už boli použité v posledných epizódach."""
    fresh = []
    skipped = 0
    for a in articles:
        url_used = a.get("url", "") in used
        title_used = a.get("title", "").lower()[:60] in used
        if url_used or title_used:
            skipped += 1
        else:
            fresh.append(a)
    if skipped:
        print(f"  🔁 Preskočených {skipped} opakujúcich sa článkov")
    return fresh


def fetch_todays_ai_news(max_articles: int = MAX_ARTICLES, used: set[str] | None = None) -> list[dict]:
    """Stiahne AI novinky z uplynulého týždňa zo všetkých RSS feedov."""
    print("📰 Sťahujem AI novinky...")
    articles = _deduplicate(_parse_feed_articles(AI_NEWS_FEEDS))
    if used:
        articles = _filter_used(articles, used)
    print(f"  ✅ Nájdených {len(articles)} nových článkov, vyberám top {max_articles}")
    return articles[:max_articles]


def fetch_eu_sk_news(max_articles: int = 3, used: set[str] | None = None) -> list[dict]:
    """Stiahne novinky o AI zo zdrojov zameraných na EÚ/Slovensko."""
    print("🇪🇺 Sťahujem EÚ/SK AI novinky...")
    articles = _deduplicate(_parse_feed_articles(EU_SK_FEEDS, max_per_feed=5, max_age_days=7))
    if used:
        articles = _filter_used(articles, used)
    print(f"  ✅ Nájdených {len(articles)} nových EÚ/SK článkov, vyberám top {max_articles}")
    return articles[:max_articles]


def get_episode_number(episodes: list[dict], date_str: str) -> int:
    """
    Vráti číslo dnešnej epizódy. Nesmie sa odvodzovať z dĺžky zoznamu –
    ten je orezaný na posledných 60 epizód, takže číslo by sa zasekelo.
    """
    def number_of(ep: dict) -> int:
        if ep.get("number"):
            return int(ep["number"])
        m = re.match(r"Ep\.\s*(\d+)", ep.get("title", ""))
        return int(m.group(1)) if m else 0

    # Opakovaný beh v ten istý deň nahradí existujúcu epizódu → zachovaj jej číslo
    for ep in episodes:
        if ep.get("id") == date_str and number_of(ep):
            return number_of(ep)
    return max((number_of(ep) for ep in episodes), default=0) + 1


def load_recent_episode_context(n: int = 3) -> str:
    """Vráti zoznam tém z posledných N epizód pre kontext LLM."""
    if not EPISODES_FILE.exists():
        return ""
    with open(EPISODES_FILE, encoding="utf-8") as f:
        episodes = json.load(f)
    recent = episodes[:n]
    if not recent:
        return ""
    lines = [f"- {ep['title']}: {ep['description'][:200]}" for ep in recent]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────
#  KROK 2: Vygeneruj podcast skript
# ─────────────────────────────────────────────────────────────

class LLMError(RuntimeError):
    """Všetci LLM poskytovatelia zlyhali."""


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name, "").strip()
    return [m.strip() for m in raw.split(",") if m.strip()] if raw else list(default)


def discover_openrouter_free_models(limit: int = 4) -> list[str]:
    """Zistí aktuálne bezplatné OpenRouter modely (zoznam sa často mení)."""
    try:
        resp = httpx.get("https://openrouter.ai/api/v1/models", timeout=20)
        resp.raise_for_status()
        models = resp.json().get("data", [])
    except Exception as e:
        print(f"  ⚠️  Nepodarilo sa načítať zoznam OpenRouter modelov: {e}")
        return []

    free = [
        m["id"] for m in models
        if m.get("id", "").endswith(":free")
        and (m.get("context_length") or 0) >= 32000
        and ((m.get("top_provider") or {}).get("max_completion_tokens") or LLM_MAX_TOKENS) >= LLM_MAX_TOKENS
        and not any(x in m["id"] for x in OPENROUTER_EXCLUDED)
    ]

    def rank(model_id: str) -> int:
        for i, key in enumerate(OPENROUTER_PREFERRED):
            if key in model_id:
                return i
        return len(OPENROUTER_PREFERRED)

    return sorted(free, key=rank)[:limit]


def get_llm_providers() -> list[dict]:
    """Zoznam poskytovateľov v poradí skúšania – len tie s nastaveným kľúčom."""
    providers = []
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("USE_CLAUDE_CODE"):
        claude_bin = shutil.which("claude")
        if claude_bin:
            providers.append({
                "name": "Claude",
                "kind": "claude_code",
                "bin": claude_bin,
                "models": _env_list("CLAUDE_MODELS", CLAUDE_MODELS),
            })
        else:
            print("  ⚠️  Claude Code CLI (príkaz 'claude') nie je nainštalovaný – preskakujem Claude")
    if os.environ.get("GEMINI_API_KEY"):
        providers.append({
            "name": "Gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
            "api_key": os.environ["GEMINI_API_KEY"],
            "models": _env_list("GEMINI_MODELS", GEMINI_MODELS),
        })
    if os.environ.get("OPENROUTER_API_KEY"):
        models = _env_list("OPENROUTER_MODELS", OPENROUTER_MODELS)
        if not os.environ.get("OPENROUTER_MODELS"):
            models += [m for m in discover_openrouter_free_models() if m not in models]
        providers.append({
            "name": "OpenRouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": os.environ["OPENROUTER_API_KEY"],
            "models": models,
        })
    return providers


def _error_detail(e: Exception) -> str:
    if isinstance(e, APIStatusError):
        try:
            body = e.response.text[:300]
        except Exception:
            body = ""
        return f"HTTP {e.status_code} {body}".strip()
    return f"{type(e).__name__}: {e}"


class ClaudeCodeError(RuntimeError):
    """Claude Code CLI zlyhal (limit predplatného, sieť, zlý token...)."""


def claude_code_complete(claude_bin: str, model: str, prompt: str) -> str:
    """Jedno volanie Claude Code v neinteraktívnom režime, bez nástrojov.

    Beží v prázdnom dočasnom priečinku, aby nenačítal CLAUDE.md ani súbory repozitára.
    """
    cmd = [
        claude_bin, "-p",
        "--model", model,
        "--tools", "",
        "--output-format", "json",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--system-prompt", "Si autor a jazykový korektor slovenského podcastu. "
                           "Odpovedaj iba požadovaným textom, bez úvodu a komentárov.",
    ]
    with tempfile.TemporaryDirectory() as cwd:
        try:
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                                  encoding="utf-8", cwd=cwd, timeout=CLAUDE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise ClaudeCodeError(f"timeout po {CLAUDE_TIMEOUT_S} s")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise ClaudeCodeError(
            f"exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}")
    if data.get("is_error") or proc.returncode != 0:
        raise ClaudeCodeError(f"exit {proc.returncode}: {str(data.get('result'))[:300]}")
    return (data.get("result") or "").strip()


def call_llm(prompt: str, validate=None, providers: list[dict] | None = None,
             retry_delays: tuple[int, ...] = (15, 45)) -> tuple[str, str]:
    """
    Skúša poskytovateľov a modely postupne, kým jeden nevráti platný výstup.
    validate(text) môže vyhodiť ValueError → skúsi sa ďalší model.
    429 / 5xx / sieťové chyby sa pre ten istý model zopakujú (retry_delays).
    Vracia (text, "Poskytovateľ/model"), inak vyhodí LLMError so všetkými chybami.
    """
    if providers is None:
        providers = get_llm_providers()
    if not providers:
        raise EnvironmentError("Nie je nastavený GEMINI_API_KEY ani OPENROUTER_API_KEY!")

    errors = []
    for prov in providers:
        is_claude = prov.get("kind") == "claude_code"
        client = None if is_claude else OpenAI(
            api_key=prov["api_key"], base_url=prov["base_url"], timeout=600, max_retries=0)
        for model in prov["models"]:
            label = f"{prov['name']}/{model}"
            for attempt in range(len(retry_delays) + 1):
                print(f"🤖 Volám {label}"
                      + (f" (pokus {attempt + 1})" if attempt else "") + "...")
                try:
                    if is_claude:
                        text = claude_code_complete(prov["bin"], model, prompt)
                    else:
                        response = client.chat.completions.create(
                            model=model,
                            max_tokens=LLM_MAX_TOKENS,
                            messages=[{"role": "user", "content": prompt}],
                        )
                        text = (response.choices[0].message.content or "").strip()
                    if validate:
                        validate(text)
                    return text, label
                except ClaudeCodeError as e:
                    retryable = True
                    detail = str(e)
                except ValueError as e:
                    # zlý / krátky výstup → ďalší model
                    retryable = False
                    detail = str(e)
                except APIStatusError as e:
                    # 429 a 5xx sú dočasné; 401/402/403/404/400 → rovno ďalší model
                    retryable = e.status_code == 429 or e.status_code >= 500
                    detail = _error_detail(e)
                except (APIConnectionError, APITimeoutError) as e:
                    retryable = True
                    detail = _error_detail(e)

                errors.append(f"{label}: {detail}")
                print(f"  ⚠️  {label}: {detail}")
                if retryable and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                break

    raise LLMError("Všetci LLM poskytovatelia zlyhali:\n  - " + "\n  - ".join(errors))


def parse_script_output(full_output: str, episode_number: int) -> tuple[str, str]:
    """Z výstupu LLM vytiahne názov epizódy a vyčistený skript. ValueError ak je krátky."""
    lines = full_output.split("\n")
    episode_title = f"Ep. {episode_number}"
    script = full_output
    if lines[0].startswith("NAZOV:"):
        episode_title = lines[0].removeprefix("NAZOV:").strip().strip('"\'')
        script = "\n".join(lines[1:]).lstrip("\n").strip()
        # Číslo epizódy nech vždy určuje kód, nie LLM
        episode_title = re.sub(r"^Ep\.\s*\d+\s*:\s*", "", episode_title)
        episode_title = f"Ep. {episode_number}: {episode_title}"

    # Odstráň prípadné zvyšné markdown znaky
    script = clean_markdown(script)

    word_count = len(script.split())
    if word_count < MIN_SCRIPT_WORDS:
        raise ValueError(
            f"Skript je príliš krátky: {word_count} slov (minimum {MIN_SCRIPT_WORDS})."
        )
    english = find_english_sentences(script)
    if english:
        raise ValueError(f"Skript obsahuje anglické vety: {english[0][:120]!r}")
    return episode_title, script


# Anglické gramatické slová – v slovenskom texte sa nevyskytujú, ani keď
# obsahuje anglické termíny ("fine-tuning", "update"). Celá anglická veta ich má veľa.
_EN_FUNCTION_WORDS = {
    # pozor: nepridávať slová, ktoré existujú aj v slovenčine ("to", "my", "a")
    "the", "and", "you", "are", "is", "of", "with", "that", "this", "we",
    "our", "your", "for", "or", "it", "be", "have", "will", "just", "whether",
    "what", "which", "from", "they", "their", "was", "were", "not", "can",
}


def find_english_sentences(text: str, min_hits: int = 4) -> list[str]:
    """Vráti vety, ktoré vyzerajú ako celé anglické vety (nie len termíny)."""
    found = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        words = re.findall(r"[a-zA-Z']+", sentence.lower())
        if sum(w in _EN_FUNCTION_WORDS for w in words) >= min_hits:
            found.append(sentence.strip())
    return found


def build_proofread_prompt(script: str) -> str:
    return f"""Si skúsený slovenský jazykový korektor. Nižšie je skript podcastu, ktorý bude čítať syntéza reči.

Oprav v ňom:
- gramatiku: skloňovanie, rod, zhodu podmetu s prísudkom, správne tvary slovies a vidov,
- čechizmy a slová, ktoré v slovenčine neexistujú,
- diakritiku a preklepy,
- interpunkciu: doplň čiarky podľa slovenských pravidiel, rozdeľ príliš dlhé súvetia na kratšie vety,
- neprirodzené, doslovne preložené formulácie nahraď tým, ako by to povedal rodený Slovák.

Nemeň:
- obsah, fakty, poradie tém ani dĺžku – text neskracuj a nič nevynechávaj,
- anglické odborné termíny a názvy produktov a firiem (ChatGPT, OpenAI, fine-tuning, update...), nechaj ich v pôvodnom anglickom pravopise.

Celú anglickú vetu (nie termín) prelož do slovenčiny.
Nepoužívaj markdown, odrážky ani zátvorky.

Vráť IBA opravený text skriptu, bez úvodu, komentárov či vysvetliviek.

SKRIPT:
{script}"""


def proofread_script(script: str) -> str:
    """Druhý prechod cez LLM – jazyková korektúra. Pri zlyhaní vráti pôvodný skript."""
    min_words = int(len(script.split()) * 0.85)

    def validate(text: str) -> None:
        text = clean_markdown(text)
        if len(text.split()) < min_words:
            raise ValueError(f"Korektúra skrátila text ({len(text.split())} < {min_words} slov).")
        english = find_english_sentences(text)
        if english:
            raise ValueError(f"Korektúra obsahuje anglické vety: {english[0][:120]!r}")

    print("✍️  Jazyková korektúra skriptu...")
    try:
        text, used = call_llm(build_proofread_prompt(script), validate=validate)
    except LLMError as e:
        print(f"  ⚠️  Korektúra zlyhala, použijem pôvodný skript: {e}")
        return script
    print(f"  ✅ Korektúra hotová ({used})")
    return clean_markdown(text)


def build_prompt(
    articles: list[dict],
    episode_number: int,
    eu_articles: list[dict] | None = None,
    recent_context: str = "",
) -> str:
    articles_text = "\n\n".join([
        f"{i+1}. {a['title']}\n"
        f"Zdroj: {a['source']}\n"
        f"Obsah: {a['summary']}"
        for i, a in enumerate(articles)
    ])

    eu_section = ""
    if eu_articles:
        eu_text = "\n\n".join([
            f"{i+1}. {a['title']}\n"
            f"Zdroj: {a['source']}\n"
            f"Obsah: {a['summary']}"
            for i, a in enumerate(eu_articles)
        ])
        eu_section = f"""

EÚ / SLOVENSKO SPRÁVY (použi pre sekciu č. 3 nižšie):
{eu_text}"""

    today_sk = get_today_sk()

    recent_section = ""
    if recent_context:
        recent_section = f"""

NEDÁVNO PREBRANÉ TÉMY (posledné epizódy) – VYHNI SA ich opakovaniu:
{recent_context}
Ak sa niektorá dnešná správa týka rovnakej témy, preskoč ju, alebo spomeň len to, čo je nové oproti minulej epizóde."""

    prompt = f"""Si moderátor slovenského podcastu "Kolby AI Podcast". Hovoríš za seba, v mužskom rode, si Slovák a hovoríš prirodzenou spisovnou slovenčinou.
Napíš skript epizódy číslo {episode_number}. Dnes je {today_sk}. Podcast vychádza raz týždenne.

ŠTRUKTÚRA (v tomto poradí):
1. ÚVOD: Pozdrav, predstav Kolby AI Podcast a epizódu číslo {episode_number}, povedz dátum presne takto: "{today_sk}". Krátko vymenuj, o čom dnes bude reč.
2. SVETOVÉ AI SPRÁVY: Prejdi každú správu zo zoznamu "DNEŠNÉ SPRÁVY" zvlášť. Vysvetli, o čo ide, prečo je to dôležité pre bežného človeka, a pridaj vlastný názor.
3. EÚ A SLOVENSKO: Správy zo zoznamu "EÚ / SLOVENSKO SPRÁVY" – regulácia, financovanie, dopady na nás. Doplň kontext.
4. PRAKTICKÝ TIP: Jeden konkrétny tip, ako využiť AI v praxi, s jednoduchým postupom krok za krokom.
5. ZÁVER: Jedna veta ku každej téme, rozlúčka a pozvanie na budúci pondelok.

JAZYK – najdôležitejšie pravidlá:
- Píš správnou slovenčinou: dbaj na skloňovanie, rod a zhodu. Nepoužívaj češtinu ani čechizmy.
- Formuluj tak, ako by hovoril rodený Slovák, nie ako doslovný preklad z angličtiny.
- Celý text je po slovensky. Nikdy nepíš celé anglické vety.
- ANGLICKÉ TERMÍNY A NÁZVY nechaj v angličtine, v pôvodnom pravopise: ChatGPT, OpenAI, Anthropic, Claude, Gemini, GitHub, prompt, update, fine-tuning, benchmark, open source, startup, cloud, API, CEO a podobne. Nikdy ich foneticky neprepisuj (nie "čet dží pí tí", "apdejt", "klaud"). Pri skloňovaní použi slovenskú koncovku: "na GitHube", "v ChatGPT", "promptov".
- Bežné slová, ktoré majú prirodzený slovenský ekvivalent, píš po slovensky (aplikácia, aktualizácia, výskum).
- INTERPUNKCIA: Používaj čiarky podľa pravidiel slovenčiny a bodky. Píš kratšie vety, max. okolo 25 slov. Syntéza reči podľa interpunkcie robí pauzy a intonáciu.
- ČÍSLA píš číslicami (15 %, 2,5 miliardy, rok 2026), syntéza ich prečíta správne. Neprepisuj ich na slová.

ŠTÝL:
- Hovorovo, ako keď rozprávaš kamarátovi pri káve, ale bez vaty a opakovania toho istého.
- Technické pojmy vysvetľuj jednoducho, analógiu použi, len keď naozaj pomáha.
- Plynulé prechody medzi témami.
- Pokry každú tému, ktorú v úvode spomenieš. Záver píš až po všetkých témach.
- DĹŽKA: približne 2500 až 3200 slov.

FORMÁT:
- Iba čistý hovorený text. Žiadny markdown: žiadne hviezdičky, mriežky, odrážky, nadpisy ani citácie.
- Žiadne zátvorky, URL adresy ani poznámky pre réžiu.
- Názov show vždy presne "Kolby AI Podcast".

DNEŠNÉ SPRÁVY (pokryj VŠETKY v sekcii č. 2):
{articles_text}{eu_section}{recent_section}

FORMÁT VÝSTUPU – PRVÝ RIADOK MUSÍ BYŤ PRÁVE TOTO:
NAZOV: Ep. {episode_number}: [kreatívny slovenský názov vystihujúci hlavnú tému, max 65 znakov]
Príklady: "NAZOV: Ep. 10: Brusel reguluje, Silicon Valley ignoruje" alebo "NAZOV: Ep. 11: Keď AI vstupuje do volebnej kabínky"
Potom prázdny riadok a začína hovorený skript. Žiadne ďalšie metadáta."""

    return prompt


def generate_podcast_script(
    articles: list[dict],
    episode_number: int,
    eu_articles: list[dict] | None = None,
    recent_context: str = "",
) -> tuple[str, str, str]:
    """
    Cez LLM vygeneruje slovenský podcast skript a nechá ho jazykovo skontrolovať.
    Vracia (title, full_script, použitý model).
    """
    if not articles:
        raise ValueError("Žiadne články na spracovanie!")

    prompt = build_prompt(articles, episode_number, eu_articles, recent_context)
    full_output, used = call_llm(
        prompt, validate=lambda text: parse_script_output(text, episode_number)
    )
    episode_title, script = parse_script_output(full_output, episode_number)
    print(f"  ✅ Skript vygenerovaný ({used}): {len(script.split())} slov | Názov: {episode_title}")

    script = proofread_script(script)
    return episode_title, script, used


# ─────────────────────────────────────────────────────────────
#  KROK 3: Text → Reč (edge-tts, zadarmo)
# ─────────────────────────────────────────────────────────────

async def text_to_speech(script: str, output_path: Path) -> str:
    """Skonvertuje skript na MP3 cez prvý fungujúci hlas z TTS_VOICES. Vracia použitý hlas.

    Celá epizóda je vždy jedným hlasom – pri zlyhaní sa začína odznova ďalším.
    """
    voices = _env_list("TTS_VOICES", TTS_VOICES)
    for i, voice in enumerate(voices):
        try:
            await _synthesize(script, output_path, voice)
            return voice
        except Exception as e:
            if i == len(voices) - 1:
                raise
            print(f"  ⚠️  Hlas {voice} zlyhal ({e}), skúšam {voices[i + 1]}...")
    raise RuntimeError("Nie je nastavený žiadny TTS hlas")


async def _synthesize(script: str, output_path: Path, voice: str) -> None:
    """Skript sa posiela po častiach (odseky) a každá časť sa pri chybe
    (napr. NoAudioReceived) zopakuje, aby jeden výpadok nezhodil celý beh.
    """
    print(f"🔊 Konvertujem text na reč ({voice})...")

    chunks, current = [], ""
    for para in re.split(r"\n\s*\n", script):
        if current and len(current) + len(para) > 3000:
            chunks.append(current)
            current = ""
        current += para + "\n\n"
    if current.strip():
        chunks.append(current)

    audio = bytearray()
    for i, chunk in enumerate(chunks, 1):
        for attempt in range(1, 6):
            try:
                part = bytearray()
                communicate = edge_tts.Communicate(chunk, voice, rate=TTS_RATE)
                async for msg in communicate.stream():
                    if msg["type"] == "audio":
                        part += msg["data"]
                if not part:
                    raise edge_tts.exceptions.NoAudioReceived("prázdne audio")
                audio += part
                break
            except Exception as e:
                print(f"  ⚠️ Časť {i}/{len(chunks)}, pokus {attempt}/5: {e}")
                if attempt == 5:
                    raise
                await asyncio.sleep(5 * attempt)

    output_path.write_bytes(bytes(audio))
    size_mb = output_path.stat().st_size / 1024 / 1024
    print(f"  ✅ Audio uložené: {output_path} ({size_mb:.1f} MB)")


# ─────────────────────────────────────────────────────────────
#  KROK 4: Aktualizuj RSS feed
# ─────────────────────────────────────────────────────────────

def update_rss_feed(episode_title: str, episode_number: int, mp3_filename: str,
                    mp3_size: int, script: str, base_url: str,
                    episode_id: str, extra: dict | None = None) -> None:
    """
    Aktualizuje RSS XML súbor pre Spotify/podcast aplikácie.
    base_url: URL kde sú MP3 súbory hostované (napr. GitHub Releases URL)
    """
    RSS_FILE.parent.mkdir(parents=True, exist_ok=True)
    EPISODES_FILE.parent.mkdir(parents=True, exist_ok=True)

    # Načítaj existujúce epizódy
    episodes = []
    if EPISODES_FILE.exists():
        with open(EPISODES_FILE, encoding="utf-8") as f:
            episodes = json.load(f)

    now = datetime.now(timezone.utc)
    pub_date = now.strftime("%a, %d %b %Y %H:%M:%S +0000")
    mp3_url = f"{base_url.rstrip('/')}/{mp3_filename}"

    # Vypočítaj reálne trvanie z MP3
    duration_str = "00:20:00"
    mp3_path = OUTPUT_DIR / mp3_filename
    if mp3_path.exists():
        try:
            from mutagen.mp3 import MP3
            audio = MP3(str(mp3_path))
            total_sec = int(audio.info.length)
            duration_str = f"{total_sec // 3600:02d}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d}"
        except Exception:
            pass

    new_episode = {
        "id": episode_id,
        "number": episode_number,
        "title": episode_title,
        "description": script[:500] + "...",
        "pub_date": pub_date,
        "mp3_url": mp3_url,
        "mp3_size": mp3_size,
        "duration": duration_str,
        **(extra or {}),
    }

    # Nahraď existujúcu epizódu pre daný dátum, alebo pridaj novú
    episodes = [ep for ep in episodes if ep.get("id") != episode_id]
    episodes.insert(0, new_episode)
    episodes = episodes[:60]

    with open(EPISODES_FILE, "w", encoding="utf-8") as f:
        json.dump(episodes, f, ensure_ascii=False, indent=2)

    # Vygeneruj RSS XML
    rss_url = f"{base_url.rstrip('/')}/feed.xml"

    rss = ET.Element("rss", version="2.0", attrib={
        "xmlns:itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
        "xmlns:content": "http://purl.org/rss/1.0/modules/content/"
    })
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = PODCAST_TITLE
    ET.SubElement(channel, "description").text = PODCAST_DESCRIPTION
    ET.SubElement(channel, "language").text = PODCAST_LANGUAGE
    ET.SubElement(channel, "link").text = base_url

    itunes = "http://www.itunes.com/dtds/podcast-1.0.dtd"
    ET.SubElement(channel, f"{{{itunes}}}author").text = PODCAST_AUTHOR
    ET.SubElement(channel, f"{{{itunes}}}explicit").text = "false"
    ET.SubElement(channel, f"{{{itunes}}}category", attrib={"text": "Technology"})
    ET.SubElement(channel, f"{{{itunes}}}image", attrib={"href": PODCAST_IMAGE_URL})
    owner = ET.SubElement(channel, f"{{{itunes}}}owner")
    ET.SubElement(owner, f"{{{itunes}}}name").text = PODCAST_AUTHOR
    ET.SubElement(owner, f"{{{itunes}}}email").text = PODCAST_EMAIL

    image = ET.SubElement(channel, "image")
    ET.SubElement(image, "url").text = PODCAST_IMAGE_URL
    ET.SubElement(image, "title").text = PODCAST_TITLE
    ET.SubElement(image, "link").text = base_url

    for ep in episodes:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = ep["title"]
        ET.SubElement(item, "description").text = ep["description"]
        ET.SubElement(item, "pubDate").text = ep["pub_date"]
        ET.SubElement(item, "guid").text = ep["mp3_url"]
        ET.SubElement(item, "enclosure", url=ep["mp3_url"],
                      length=str(ep["mp3_size"]), type="audio/mpeg")
        ET.SubElement(item, "{http://www.itunes.com/dtds/podcast-1.0.dtd}duration").text = ep["duration"]

    tree = ET.ElementTree(rss)
    ET.indent(tree, space="  ")
    with open(RSS_FILE, "wb") as f:
        f.write(b'<?xml version="1.0" encoding="UTF-8"?>\n')
        tree.write(f, encoding="utf-8", xml_declaration=False)

    print(f"  ✅ RSS feed aktualizovaný: {RSS_FILE}")


# ─────────────────────────────────────────────────────────────
#  HLAVNÁ FUNKCIA
# ─────────────────────────────────────────────────────────────

async def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    date_str = now_local().strftime("%Y-%m-%d")
    mp3_filename = f"kolby-ai-{date_str}.mp3"
    mp3_path = OUTPUT_DIR / mp3_filename

    # GitHub repo nastavenie (pre URL v RSS)
    github_user = os.environ.get("GITHUB_REPO_OWNER", "tvoje-meno")
    github_repo = os.environ.get("GITHUB_REPO_NAME", "ai-podcast")
    base_url = f"https://{github_user}.github.io/{github_repo}"
    # MP3 sú nahrané ako GitHub Release assets
    release_base = f"https://github.com/{github_user}/{github_repo}/releases/download/{date_str}"

    # Vypočítaj číslo epizódy
    existing = []
    if EPISODES_FILE.exists():
        with open(EPISODES_FILE, encoding="utf-8") as f:
            existing = json.load(f)
    episode_number = get_episode_number(existing, date_str)

    # 1. Novinky (s filtrom použitých článkov)
    used = load_used_articles(days=7)
    articles = fetch_todays_ai_news(used=used)
    if not articles:
        print("❌ Žiadne nové dnešné novinky. Skúsim bez filtra...")
        articles = fetch_todays_ai_news()

    eu_articles = fetch_eu_sk_news(used=used)

    # 2. Skript (s kontextom posledných epizód)
    recent_context = load_recent_episode_context(n=3)
    episode_title, script, model = generate_podcast_script(
        articles, episode_number, eu_articles, recent_context
    )

    # Ulož použité články do histórie
    save_used_articles(articles + (eu_articles or []), date_str)

    # Ulož skript – do output/ aj do archívu v docs/ (commituje sa, na spätnú kontrolu)
    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    for script_path in (OUTPUT_DIR / f"script-{date_str}.txt",
                        SCRIPTS_DIR / f"script-{date_str}.txt"):
        script_path.write_text(f"{episode_title}\n\n{script}", encoding="utf-8")
    print(f"  💾 Skript uložený: {script_path}")

    # 3. TTS → MP3
    voice = await text_to_speech(script, mp3_path)

    # 4. RSS
    mp3_size = mp3_path.stat().st_size
    update_rss_feed(episode_title, episode_number, mp3_filename, mp3_size, script,
                    release_base, episode_id=date_str,
                    extra={"model": model, "voice": voice})

    print(f"\n😙️  Hotovo! Epizóda: {episode_title}")
    print(f"   MP3: {mp3_path}")
    print(f"   RSS: {RSS_FILE}")
    print(f"\n   Pre Spotify: {base_url}/feed.xml")


if __name__ == "__main__":
    asyncio.run(main())
