#!/usr/bin/env python3
"""Surveille la dispo / le prix de produits chez plusieurs revendeurs et notifie via ntfy.

Usage :
  python watcher.py              # run normal (notifie)
  python watcher.py --dry-run    # affiche ce qui est détecté, sans notifier ni écrire l'état
  python watcher.py --test-notif # envoie une notif de test
Tout se pilote depuis config.yaml.
"""
import argparse
import json
import os
import random
import re
import sys
import time
from pathlib import Path

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
CONFIG_PATH = Path(os.getenv("WATCH_CONFIG", ROOT / "config.yaml"))
STATE_PATH = ROOT / "state.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ---------- Récupération de la page ----------
_PW: dict = {}  # navigateur Playwright partagé : un seul lancement pour toutes les pages "render"


def _browser():
    if "browser" not in _PW:
        from playwright.sync_api import sync_playwright
        _PW["pw"] = sync_playwright().start()
        _PW["browser"] = _PW["pw"].chromium.launch()
    return _PW["browser"]


def close_browser():
    if "browser" in _PW:
        _PW["browser"].close()
        _PW["pw"].stop()
        _PW.clear()


def fetch(url: str, render: bool = False, timeout: int = 20) -> str:
    if render:  # pages rendues en JS -> Playwright (optionnel)
        from playwright.sync_api import TimeoutError as PWTimeout
        context = _browser().new_context(user_agent=UA, locale="fr-FR")
        try:
            page = context.new_page()
            # images / médias / polices inutiles pour lire le stock : on économise du temps de chargement
            page.route("**/*", lambda route: route.abort()
                       if route.request.resource_type in ("image", "media", "font") else route.continue_())
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            try:  # les traqueurs gardent souvent le réseau occupé : on n'attend pas indéfiniment
                page.wait_for_load_state("networkidle", timeout=6000)
            except PWTimeout:
                pass
            return page.content()
        finally:
            context.close()
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"},
                     timeout=timeout)
    r.raise_for_status()
    return r.text


# ---------- Détection des pages de blocage ----------
# Une page anti-bot / maintenance est courte et ne contient pas de produit : on la signale comme erreur
# (au lieu d'un faux "pas en stock") et l'état précédent du site est conservé.
BLOCK_PATTERNS = re.compile(
    r"Incapsula incident|Request unsuccessful|errors\.edgesuite\.net|Access Denied|Robot Check|"
    r"entrez les caractères que vous voyez|Pardon the interruption|Attention Required|Just a moment|"
    r"n'est actuellement pas disponible", re.I)


def check_not_blocked(html: str) -> None:
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    if not text:
        raise RuntimeError("page vide (probablement bloqué)")
    if len(text) < 1500 and BLOCK_PATTERNS.search(text):
        raise RuntimeError(f"page de blocage ou de maintenance : {text[:90]!r}")


# ---------- Extraction ----------
def parse_price(text: str | None) -> float | None:
    """'1 099,99 €' -> 1099.99 ; '499.00' -> 499.0"""
    if not text:
        return None
    m = re.search(r"\d[\d\s .,]*", text)
    if not m:
        return None
    s = m.group(0).strip().replace(" ", "").replace(" ", "")
    if "," in s and "." in s:  # 1.099,99 ou 1,099.99
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _iter_jsonld(soup: BeautifulSoup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))


def from_jsonld(soup: BeautifulSoup):
    """Lit schema.org Product/Offer : fonctionne sur beaucoup de sites sans config."""
    price, in_stock = None, None
    for node in _iter_jsonld(soup):
        if node.get("@type") in ("Offer", "AggregateOffer") or "availability" in node:
            if price is None:
                price = parse_price(str(node.get("price") or node.get("lowPrice") or ""))
            avail = str(node.get("availability", ""))
            if avail:
                in_stock = avail.endswith(("InStock", "LimitedAvailability", "PreOrder")) \
                    if in_stock is None else in_stock
    return price, in_stock


def analyse(html: str, site: dict) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    page_text = soup.get_text(" ", strip=True)
    price, in_stock = from_jsonld(soup)

    # Règles explicites du config.yaml : prioritaires sur le JSON-LD
    if sel := site.get("price_selector"):
        el = soup.select_one(sel)
        price = parse_price(el.get_text(" ", strip=True)) if el else price
    if sel := site.get("in_stock_selector"):
        in_stock = soup.select_one(sel) is not None
    if pat := site.get("in_stock_text"):
        if re.search(pat, page_text, re.I):
            in_stock = True
    # Les règles "négatives" passent en dernier : la rupture l'emporte toujours
    if pat := site.get("out_of_stock_text"):
        if re.search(pat, page_text, re.I):
            in_stock = False
    if pat := site.get("require_text"):  # ex. "vendu par Amazon" : sinon on ignore l'offre
        if not re.search(pat, page_text, re.I):
            in_stock = False
    return {"in_stock": in_stock, "price": price, "snippet": page_text[:200]}


# ---------- Décision & notification ----------
def is_deal(res: dict, max_price: float | None) -> bool:
    if res["in_stock"] is not True:
        return False
    if max_price is None or res["price"] is None:
        return True  # prix illisible : on préfère une alerte en trop
    return res["price"] <= max_price


def notify(topic: str, title: str, body: str, url: str, priority: str = "high"):
    requests.post(
        f"https://ntfy.sh/{topic}",
        data=body.encode("utf-8"),
        headers={"Title": title, "Click": url, "Priority": priority, "Tags": "video_game,rotating_light"},
        timeout=15,
    ).raise_for_status()


def load_state() -> dict:
    return json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}


def main():
    ap = argparse.ArgumentParser()
    # --inspect = alias de --dry-run (c'est le flag que passe le workflow en mode calibrage)
    ap.add_argument("--dry-run", "--inspect", dest="dry_run", action="store_true")
    ap.add_argument("--test-notif", action="store_true")
    args = ap.parse_args()

    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    topic = os.getenv("NTFY_TOPIC") or cfg.get("ntfy_topic")
    if not topic and (not args.dry_run or args.test_notif):
        sys.exit("NTFY_TOPIC manquant (secret GitHub ou ntfy_topic dans config.yaml)")

    if args.test_notif:
        notify(topic, "Test watcher", "Les notifications fonctionnent.", "https://ntfy.sh")
        return print("Notif de test envoyée.")

    state, new_state, errors = load_state(), {}, 0
    for product in cfg["products"]:
        if not product.get("enabled", True):
            continue
        pname, p_max = product["name"], product.get("max_price")
        for site in product["sites"]:
            key = f"{pname}|{site['name']}"
            max_price = site.get("max_price", p_max)
            try:
                html = fetch(site["url"], render=site.get("render", False))
                check_not_blocked(html)
                res = analyse(html, site)
            except Exception as e:  # un site HS ne doit pas bloquer les autres
                errors += 1
                print(f"[ERREUR] {key}: {e}")
                new_state[key] = state.get(key, {})
                continue

            deal = is_deal(res, max_price)
            prev = state.get(key, {})
            print(f"[{'DEAL' if deal else '  - '}] {key}: stock={res['in_stock']} prix={res['price']} (max={max_price})")

            # on notifie à l'apparition du deal, ou si le prix change pendant qu'il dure
            if deal and (not prev.get("deal") or prev.get("price") != res["price"]) and not args.dry_run:
                price_txt = f"{res['price']:.2f} EUR" if res["price"] else "prix non lu"
                notify(topic, f"{pname} dispo - {site['name']}", f"{price_txt} chez {site['name']}", site["url"])
            if args.dry_run and (res["in_stock"] is None or res["price"] is None):  # aide au calibrage : ce que la page contient vraiment
                print(f"        aperçu de la page : {res['snippet']!r}")
            new_state[key] = {"deal": deal, "price": res["price"]}
            time.sleep(random.uniform(1, 3))  # on reste poli avec les sites

    if not args.dry_run:
        STATE_PATH.write_text(json.dumps(new_state, indent=2, ensure_ascii=False))
    if errors:
        print(f"{errors} site(s) en erreur (403 = anti-bot ; essaie render: true).")


if __name__ == "__main__":
    try:
        main()
    finally:
        close_browser()
