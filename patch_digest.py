# -*- coding: utf-8 -*-
"""Краткий ИИ-разбор свежего геймплейного патча Dota 2.

Источник — официальный публичный API новостей Steam (без ключа).
Сводку делает Gemini через REST; ключ берётся из переменной окружения
GEMINI_API_KEY (GitHub Secret). Если ключа нет или API недоступен —
возвращается локальная сводка по тексту патчноута, чтобы кнопка работала.

Готовый разбор кэшируется в памяти по gid/версии патча: разные пользователи
не тратят лимиты ИИ повторно.
"""
import html
import os
import re
import time

from curl_cffi import requests as crequests

import patch

NEWS_URL = ("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
            "?appid=570&count=10&feeds=steam_community_announcements")
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "gemini-2.5-flash:generateContent")

SYSTEM_PROMPT = (
    "Сделай краткий, четкий разбор патча Dota 2 на русском языке для игроков. "
    "Разбей на 3 блока с эмодзи:\n"
    "1) 🌍 Главное в мете и экономике (3–4 пункта)\n"
    "2) ⬆️ Кого сильно апнули (топ-5–7 героев и почему)\n"
    "3) ⬇️ Кого понерфили (топ-5–7 героев и что ослабили)\n"
    "Пиши без воды, сохраняй английские имена героев, уложись в 2500 символов, "
    "чтобы влезло в одно сообщение Telegram"
)

_VERSION_RE = re.compile(r"(?<!\d)(7\.\d{1,2}[a-z]?)(?!\d)", re.I)
_BAD_TITLE = ("sound", "music", "cosmetic", "steam deck", "workshop",
              "compendium", "battle pass", "cinematic", "trading cards",
              "season pass", "hi-def", "hd ")
_GOOD_TITLE = ("patch", "gameplay", "balance", "balance update")

_cache: dict[str, dict] = {}
_cache_at: dict[str, float] = {}
_TTL = 6 * 3600

# Свои имена героев: не тянем hero_picker, чтобы разбор не зависел от сети.
_HERO_NAMES = {
    "Abaddon", "Alchemist", "Ancient Apparition", "Anti-Mage", "Arc Warden",
    "Axe", "Bane", "Batrider", "Beastmaster", "Bloodseeker", "Bounty Hunter",
    "Brewmaster", "Bristleback", "Broodmother", "Centaur Warrunner",
    "Chaos Knight", "Chen", "Clinkz", "Clockwerk", "Crystal Maiden",
    "Dark Seer", "Dark Willow", "Dawnbreaker", "Dazzle", "Death Prophet",
    "Disruptor", "Doom", "Dragon Knight", "Drow Ranger", "Earth Spirit",
    "Earthshaker", "Elder Titan", "Ember Spirit", "Enchantress", "Enigma",
    "Faceless Void", "Grimstroke", "Gyrocopter", "Hoodwink", "Huskar",
    "Invoker", "Io", "Jakiro", "Juggernaut", "Keeper of the Light", "Kez",
    "Kunkka", "Largo", "Legion Commander", "Leshrac", "Lich", "Lifestealer",
    "Lina", "Lion", "Lone Druid", "Luna", "Lycan", "Magnus", "Marci", "Mars",
    "Medusa", "Meepo", "Mirana", "Monkey King", "Morphling", "Muerta",
    "Naga Siren", "Nature's Prophet", "Necrophos", "Night Stalker",
    "Nyx Assassin", "Ogre Magi", "Omniknight", "Oracle", "Outworld Destroyer",
    "Pangolier", "Phantom Assassin", "Phantom Lancer", "Phoenix",
    "Primal Beast", "Puck", "Pudge", "Pugna", "Queen of Pain", "Razor",
    "Riki", "Ringmaster", "Rubick", "Sand King", "Shadow Demon",
    "Shadow Fiend", "Shadow Shaman", "Silencer", "Skywrath Mage", "Slardar",
    "Slark", "Snapfire", "Sniper", "Spectre", "Spirit Breaker", "Storm Spirit",
    "Sven", "Techies", "Templar Assassin", "Terrorblade", "Tidehunter",
    "Timbersaw", "Tinker", "Tiny", "Treant Protector", "Troll Warlord",
    "Tusk", "Underlord", "Undying", "Ursa", "Vengeful Spirit", "Venomancer",
    "Viper", "Visage", "Void Spirit", "Warlock", "Weaver", "Windranger",
    "Winter Wyvern", "Witch Doctor", "Wraith King", "Zeus",
}


def _fetch_news() -> list[dict]:
    r = crequests.get(NEWS_URL, impersonate="chrome", timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Steam news HTTP {r.status_code}")
    return (r.json().get("appnews") or {}).get("newsitems") or []


def _is_patch_item(item: dict) -> bool:
    title = (item.get("title") or "").strip()
    low = title.lower()
    if not any(word in low for word in _GOOD_TITLE):
        return False
    if any(word in low for word in _BAD_TITLE):
        return False
    # VERIFIED: заголовок патча содержит версию (7.42 / 7.42a / 7.42b)
    return bool(_VERSION_RE.search(title))


def _pick_patch(items: list[dict]) -> dict | None:
    good = [i for i in items if _is_patch_item(i)]
    if not good:
        return None
    return max(good, key=lambda i: int(i.get("date") or 0))


def _version(item: dict) -> str:
    title = item.get("title") or ""
    m = _VERSION_RE.search(title)
    if m:
        return m.group(1)
    m = _VERSION_RE.search(re.sub(r"<[^>]+>", " ", item.get("contents") or ""))
    return m.group(1) if m else (patch.current().get("number") or "—")


def _clean(text: str, limit: int = 20000) -> str:
    s = re.sub(r"<br\s*/?>|\[hr\]", "\n", text or "", flags=re.I)
    s = re.sub(r"\[/?[a-z][^\]]*\]", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()[:limit]


def _gemini(text: str, version: str) -> str | None:
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        return None
    model = os.environ.get("GEMINI_MODEL") or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": f"Патч {version}\n\n{text}"}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1800},
    }
    try:
        r = crequests.post(url, json=payload, timeout=120, headers={
            "x-goog-api-key": key,
            "Content-Type": "application/json",
        })
        if r.status_code != 200:
            return None
        data = r.json()
        parts = data["candidates"][0]["content"]["parts"]
        out = "".join(p.get("text", "") for p in parts).strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


_BUFF = ("increased", "improved", "buff", "reduced mana", "lower", "faster",
         "added", "reworked", "bonus", "stronger", "fewer")
_NERF = ("decreased", "reduced", "nerf", "slower", "longer", "removed",
         "weaker", "increased cooldown", "loss", "down")


def _fallback(text: str, version: str) -> str:
    """Локальная сводка без ИИ: по строкам патчноута, English имена героев."""
    lines = [re.sub(r"^\s*[-*•]\s*", "", ln).strip()
             for ln in text.splitlines()]
    lines = [ln for ln in lines if 8 < len(ln) < 260]
    up, down, meta = [], [], []
    low_all = text.lower()
    for word in ("gold", "economy", "experience", "neutral", "creep",
                 "tower", "rune", "ward", "income", "bounty"):
        if word in low_all:
            meta.append(word)
    for ln in lines:
        low = ln.lower()
        hero = next((h for h in _HERO_NAMES
                     if re.search(rf"\b{re.escape(h.lower())}\b", low)), None)
        if not hero:
            continue
        if any(w in low for w in _BUFF):
            if hero not in [x[0] for x in up] and len(up) < 7:
                up.append((hero, ln))
        elif any(w in low for w in _NERF):
            if hero not in [x[0] for x in down] and len(down) < 7:
                down.append((hero, ln))
    meta_lines = [f"• Изменения затронули: {', '.join(meta[:5])}"] if meta else \
                 [f"• Свежий баланс-патч {version}"]
    out = ["🌍 <b>Главное в мете и экономике</b>", *meta_lines,
           "", "⬆️ <b>Кого сильно апнули</b>"]
    out += [f"• {h} — {_clip(ln, 150)}" for h, ln in up] or \
           ["• В тексте патча явных усилений не найдено"]
    out += ["", "⬇️ <b>Кого понерфили</b>"]
    out += [f"• {h} — {_clip(ln, 150)}" for h, ln in down] or \
           ["• В тексте патча явных ослаблений не найдено"]
    out += ["", "<i>Автоматическая сводка по тексту патчноута "
           "(ключ LLM не задан) — проверь original notes.</i>"]
    return "\n".join(out)


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n].rstrip(" ,.;:") + "…"


def get_digest(force: bool = False) -> dict:
    """Свежий разбор патча. Кэш по gid/версии, не по пользователю."""
    try:
        items = _fetch_news()
    except Exception:  # noqa: BLE001
        items = []
    item = _pick_patch(items)
    version = _version(item) if item else (patch.current().get("number") or "—")
    # Ключ — версия патча ( gid может отсутствовать при офлайн-запуске ),
    # поэтому один и тот же патч не пересчитывается для разных пользователей.
    key = version
    if not force and key in _cache and time.time() - _cache_at[key] < _TTL:
        return _cache[key]

    raw = _clean(item.get("contents") or "") if item else ""
    summary = (_gemini(raw, version) if raw else None) or _fallback(raw, version)
    digest = {
        "key": key,
        "version": version,
        "title": (item or {}).get("title") or "Патчноут",
        "url": (item or {}).get("url") or "https://www.dota2.com/patches/",
        "date": int((item or {}).get("date") or 0),
        "text": summary[:2500],
        "source": "gemini" if os.environ.get("GEMINI_API_KEY") and raw else "local",
    }
    if not item and not raw:
        digest["text"] = (
            f"📰 <b>Патч {version}</b>\n\n"
            "Не удалось получить свежий патчноут из Steam News. "
            "Проверь соединение и попробуй позже.\n\n"
            "<i>Источник: dota2.com / Steam announcements</i>"
        )[:2500]
    _cache[key] = digest
    _cache_at[key] = time.time()
    return digest


def hero_lines(digest: dict, en: str) -> list[str]:
    """Строки разбора, где упоминается конкретный герой."""
    name = (en or "").lower()
    return [ln.strip() for ln in (digest.get("text") or "").splitlines()
            if name and name in ln.lower() and ln.strip().startswith("•")]
