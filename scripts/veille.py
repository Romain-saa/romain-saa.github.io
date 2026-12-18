"""Veille automatique : récupère les flux RSS et écrit data/veille.json.

Lancé chaque jour par GitHub Actions (.github/workflows/veille.yml).
N'utilise que la bibliothèque standard de Python : rien à installer.

Pour ajouter une source : ajouter une ligne dans SOURCES, avec une ou
plusieurs adresses de flux (la première qui répond est utilisée).
"""
import email.utils
import html
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "veille.json"

# section, nom de la source, site, adresses du flux (essayées dans l'ordre)
# Google Actualités sert pour les sujets sans flux officiel (Blizzard, Metacritic)
GNEWS = "https://news.google.com/rss/search?hl=fr&gl=FR&ceid=FR:fr&q="

SOURCES = [
    ("jeux", "jeuxvideo.com", "https://www.jeuxvideo.com/",
     ["https://www.jeuxvideo.com/rss/rss-news.xml", "https://www.jeuxvideo.com/rss/rss.xml"]),
    ("jeux", "Instant Gaming", "https://news.instant-gaming.com/fr",
     [GNEWS + "%22Instant%20Gaming%22"]),  # pas de flux RSS officiel
    ("jeux", "Blizzard", "https://news.blizzard.com/fr-fr",
     [GNEWS + "Blizzard%20(Warcraft%20OR%20Diablo%20OR%20Overwatch%20OR%20Hearthstone)",
      "https://blizzardwatch.com/feed/"]),
    ("jeux", "Metacritic", "https://www.metacritic.com/",
     [GNEWS + "Metacritic%20jeu"]),
    ("jeux", "Gameblog", "https://www.gameblog.fr/",
     ["https://www.gameblog.fr/rssmap/rss_all.xml"]),
    ("jeux", "Tom's Hardware", "https://www.tomshardware.fr/",
     ["https://www.tomshardware.fr/feed/"]),
    ("cert", "CERT-FR", "https://cert.cyber.gouv.fr/",
     ["https://cert.cyber.gouv.fr/alerte/feed/", "https://www.cert.ssi.gouv.fr/alerte/feed/"]),
    ("cert", "CERT-FR", "https://cert.cyber.gouv.fr/",
     ["https://cert.cyber.gouv.fr/avis/feed/", "https://www.cert.ssi.gouv.fr/avis/feed/"]),
]

# nombre d'éléments gardés par section, et maximum par source (pour varier)
LIMITS = {"jeux": 12, "cert": 6}
PER_SOURCE = {"jeux": 2, "cert": 6}

# Sujets hors jeux vidéo écartés de la section jeux (séries, films…)
HORS_SUJET = re.compile(r"\b(série|séries|film|films|prime video|netflix|disney\+|cinéma|saison \d|épisode)\b", re.I)

# Risques repérés dans le texte des avis du CERT-FR (du plus grave au moins grave)
RISKS = [
    ("exécution de code arbitraire à distance", "Exécution de code à distance", 3),
    ("exécution de code arbitraire", "Exécution de code", 3),
    ("élévation de privilèges", "Élévation de privilèges", 2),
    ("contournement de la politique de sécurité", "Contournement de sécurité", 2),
    ("atteinte à la confidentialité", "Fuite de données", 2),
    ("atteinte à l'intégrité", "Atteinte à l'intégrité", 2),
    ("injection de code indirecte", "Injection (XSS)", 1),
    ("déni de service", "Déni de service", 1),
    ("falsification de requêtes", "Falsification de requêtes", 1),
]

ATOM = "{http://www.w3.org/2005/Atom}"


def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (veille automatique du portfolio de Romain Luypaerts)",
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    })
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read()


def clean(text, limit=None):
    """Retire le HTML et les espaces en trop d'un texte de flux."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:.") + "…"
    return text


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    try:
        d = email.utils.parsedate_to_datetime(value)  # format RSS
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))  # format Atom
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def parse_feed(data):
    root = ET.fromstring(data)
    items = []
    if root.tag.endswith("rss") or root.find("channel") is not None:
        for it in root.iter("item"):
            items.append({
                "title": it.findtext("title"),
                "link": it.findtext("link"),
                "date": it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date"),
                "summary": it.findtext("description"),
                "publisher": it.findtext("source"),  # Google Actualités : site d'origine
            })
    else:  # Atom
        for e in root.iter(ATOM + "entry"):
            link = e.find(ATOM + "link[@rel='alternate']")
            if link is None:
                link = e.find(ATOM + "link")
            items.append({
                "title": e.findtext(ATOM + "title"),
                "link": link.get("href") if link is not None else None,
                "date": e.findtext(ATOM + "published") or e.findtext(ATOM + "updated"),
                "summary": e.findtext(ATOM + "summary") or e.findtext(ATOM + "content"),
            })
    return items


def cert_details(title, summary, link):
    """Type (alerte/avis), référence CERTFR et risques déduits du texte."""
    ref = re.search(r"CERTFR-\d{4}-(AVI|ALE)-\d+", f"{title} {link}")
    kind = "alerte" if ("ALE" in (ref.group(0) if ref else "") or "/alerte/" in (link or "")) else "avis"
    low = (summary or "").lower()
    risks, level = [], 0
    for needle, label, lvl in RISKS:
        if needle in low and label not in risks and not (label == "Exécution de code" and "Exécution de code à distance" in risks):
            risks.append(label)
            level = max(level, lvl)
    if kind == "alerte":
        level = 3
    cves = sorted(set(re.findall(r"CVE-\d{4}-\d{4,7}", summary or "")))
    return {
        "type": kind,
        "ref": ref.group(0) if ref else None,
        "risks": risks[:3],
        "level": level,  # 3 = critique, 2 = important, 1 = modéré, 0 = non précisé
        "cves": cves[:5],
    }


def main():
    sections = {"jeux": [], "cert": []}
    report = []
    for section, name, site, urls in SOURCES:
        ok = False
        for url in urls:
            try:
                raw = parse_feed(fetch(url))
            except Exception as exc:  # flux indisponible : on essaie l'adresse suivante
                report.append({"source": name, "url": url, "ok": False, "error": str(exc)[:120]})
                continue
            for it in raw:
                title = clean(it["title"])
                summary = clean(it["summary"], 220)
                if it.get("publisher"):  # Google Actualités : « Titre - Site »
                    pub = clean(it["publisher"])
                    title = re.sub(r"\s+-\s+" + re.escape(pub) + r"$", "", title)
                    summary = "Article de " + pub
                link = (it["link"] or "").strip()
                if not title or not link.startswith("http"):
                    continue
                if section == "jeux" and HORS_SUJET.search(title):
                    continue
                d = parse_date(it["date"])
                entry = {
                    "title": title,
                    "link": link,
                    "date": d.isoformat() if d else None,
                    "source": name,
                    "summary": summary,
                }
                if section == "cert":
                    entry.update(cert_details(title, it["summary"], link))
                sections[section].append(entry)
            report.append({"source": name, "url": url, "ok": True, "items": len(raw)})
            ok = True
            break
        if not ok:
            print(f"ATTENTION : aucun flux n'a répondu pour {name}", file=sys.stderr)

    for key, items in sections.items():
        seen, per_source, kept = set(), {}, []
        for it in sorted(items, key=lambda x: x["date"] or "", reverse=True):
            if it["link"] in seen or per_source.get(it["source"], 0) >= PER_SOURCE[key]:
                continue
            seen.add(it["link"])
            per_source[it["source"]] = per_source.get(it["source"], 0) + 1
            kept.append(it)
        sections[key] = kept[:LIMITS[key]]

    # si tout a échoué, on garde l'ancien fichier plutôt que d'afficher une page vide
    if not any(sections.values()) and OUT.exists():
        print("Aucun flux n'a répondu : data/veille.json est conservé tel quel.", file=sys.stderr)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "sections": sections,
        "report": report,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    print({k: len(v) for k, v in sections.items()})


if __name__ == "__main__":
    main()
