#!/usr/bin/env python3
"""Veille quotidienne : collecte -> filtre -> synthèse par Claude -> data/veille.json

Usage :
  python veille.py                    # veille complète (nécessite ANTHROPIC_API_KEY)
  python veille.py --collecte-seule   # teste uniquement la collecte, sans clé ni coût
"""
import argparse
import difflib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ICI = Path(__file__).parent
CONFIG = ICI / "veille-config.json"
SORTIE = ICI / "data" / "veille.json"
CANDIDATS = ICI / "data" / "candidats.json"
MODELE = os.environ.get("VEILLE_MODELE", "claude-sonnet-5-5")
MAX_PAR_SUJET = 12
NB_ACCUEIL = 6  # 1 à la une + 5 autres

SYSTEME = (
    "Tu rédiges la veille quotidienne d'une lectrice francophone, cheffe de projet. "
    "Tu t'appuies UNIQUEMENT sur les titres fournis : tu n'ajoutes aucun fait, chiffre ou nom "
    "qui n'y figure pas. Tu écartes sans hésiter les articles hors sujet, les annonces "
    "commerciales, les petites annonces, les rétrospectives et les articles qui semblent anciens. "
    "Tu écris des phrases factuelles et directes. Tu ne commentes JAMAIS les limites des titres "
    "(n'écris pas « les titres ne permettent pas », « les titres du jour portent sur », etc.). "
    "Réponds uniquement avec un JSON valide, sans texte autour."
)


def log(msg):
    print(msg, file=sys.stderr)


# ---------- Configuration ----------
def charger_config():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def domaines(sujet):
    """Domaines autorisés (on retire les mentions '(verifier)')."""
    return [re.sub(r"\s*\(.*?\)", "", s).strip() for s in sujet["sources"]]


def requetes(sujet):
    """Liste des requêtes de recherche pour un sujet, avec les termes à combiner."""
    out = [(f'"{kw}"', (kw,)) for kw in sujet.get("mots_cles", [])]
    for kw, termes in sujet.get("mots_cles_a_combiner", {}).items():
        for t in termes:
            out.append((f'"{kw}" "{t}"', (kw, t)))
    for org in sujet.get("etudes", []):
        out.append((f'"{org}" "pouvoir d\'achat"', (org, "pouvoir d'achat")))
    return out


# ---------- Collecte ----------
def telecharger(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (veille-perso)"})
    for essai in range(2):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except Exception as e:  # réseau, quota, etc.
            if essai == 1:
                raise
            time.sleep(2)


def lire_flux(contenu):
    """Transforme un flux RSS Google Actualités en liste d'articles."""
    arts = []
    for it in ET.fromstring(contenu).iter("item"):
        titre = (it.findtext("title") or "").strip()
        src = it.find("source")
        nom_source = (src.text if src is not None else "") or ""
        url_source = src.get("url", "") if src is not None else ""
        # Google ajoute " - Nom du média" à la fin du titre
        if nom_source and titre.endswith(" - " + nom_source):
            titre = titre[: -len(nom_source) - 3].strip()
        try:
            date = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc)
        except Exception:
            continue
        arts.append({
            "titre": titre,
            "source": nom_source,
            "domaine": urllib.parse.urlparse(url_source).netloc.lower().removeprefix("www."),
            "lien": (it.findtext("link") or "").strip(),
            "date": date,
        })
    return arts


def domaine_autorise(domaine, autorises):
    return any(domaine == d or domaine.endswith("." + d) for d in autorises)


def contient(titre, terme):
    """Le titre contient-il le terme ? (insensible à la casse et au type d'apostrophe)"""
    f = lambda x: x.lower().replace("\u2019", "'")
    return f(terme) in f(titre)


def normaliser(t):
    return re.sub(r"[^a-z0-9 ]", "", t.lower())


def annee_perimee(titre):
    """Vrai si le titre cite une année révolue qui sent l'article ancien (ex. 2021 à 2024 en 2026).
    Les années plus anciennes (voitures de collection) et les années proches ou futures sont acceptées."""
    an = datetime.now(timezone.utc).year
    return any(an - 5 <= int(y) <= an - 2 for y in re.findall(r"\b(20\d{2})\b", titre))


def garder(a, sujet, cfg, limite):
    """Applique la liste blanche, la fenêtre de temps et les règles du sujet."""
    if a["date"] < limite or not domaine_autorise(a["domaine"], domaines(sujet)):
        return False
    if domaine_autorise(a["domaine"], cfg.get("domaines_exclus", [])):
        return False
    if annee_perimee(a["titre"]):
        return False
    t = a["titre"].lower()
    exclus = cfg.get("defauts_proposes_a_valider", {}).get("a_exclure", [])
    if any(x.lower() in t for x in exclus):
        return False
    obligatoires = sujet.get("doit_contenir_aussi")
    if obligatoires and not any(o.lower() in t for o in obligatoires):
        return False
    return True


def dedoublonner(arts, deja=None):
    gardes = []
    vus = list(deja or [])
    for a in sorted(arts, key=lambda x: x["date"], reverse=True):
        n = normaliser(a["titre"])
        if any(difflib.SequenceMatcher(None, n, v).ratio() > 0.82 for v in vus):
            continue
        vus.append(n)
        gardes.append(a)
    return gardes


def score(a, prioritaires):
    t = a["titre"].lower()
    return sum(1 for p in prioritaires if p.lower() in t)


def collecter(sujet, cfg):
    fen = cfg["publication"]["fenetre_heures"]
    limite = datetime.now(timezone.utc) - timedelta(hours=fen)
    sites = " OR ".join(f"site:{d}" for d in domaines(sujet))
    excl = "".join(f" -site:{d}" for d in cfg.get("domaines_exclus", []))
    jours = max(1, -(-fen // 24))
    trouves = []
    for q, combo in requetes(sujet):
        url = ("https://news.google.com/rss/search?q="
               + urllib.parse.quote(f"{q} ({sites}){excl} when:{jours}d")
               + "&hl=fr&gl=FR&ceid=FR:fr")
        try:
            arts = lire_flux(telecharger(url))
        except Exception as e:
            log(f"  ! requête échouée ({q}) : {e}")
            continue
        for a in arts:
            if not all(contient(a["titre"], c) for c in combo):
                continue
            if garder(a, sujet, cfg, limite):
                trouves.append(a)
        time.sleep(0.5)
    prio = cfg.get("defauts_proposes_a_valider", {}).get("prioritaires_accueil", [])
    uniques = dedoublonner(trouves)
    uniques.sort(key=lambda a: (score(a, prio), a["date"]), reverse=True)
    return uniques[:MAX_PAR_SUJET]


# ---------- Synthèse par Claude ----------
def extraire_json(texte):
    m = re.search(r"\{.*\}", texte, re.S)
    return json.loads(m.group(0))


def synthetiser(client, sujet, arts):
    vide = "Pas d'actualité marquante sur ce sujet aujourd'hui."
    if not arts:
        return {"resume": vide, "choix": [], "ok": True}
    lignes = "\n".join(
        f"[{i}] {a['titre']} ({a['source']}, {a['date'].astimezone().strftime('%d/%m %H:%M')})"
        for i, a in enumerate(arts)
    )
    consigne = (
        f"Nous sommes le {datetime.now(timezone.utc).astimezone().strftime('%d/%m/%Y')}. "
        "Les dates fournies par Google sont parfois fausses (articles anciens remis à jour) : "
        "écarte tout article dont le titre évoque un événement, une saison, une personne en poste "
        "ou un contexte qui ne correspondent plus à aujourd'hui.\n"
        f"Sujet : {sujet['nom']}.\n"
        f"Ce qui intéresse la lectrice : {sujet.get('focus', sujet['nom'])}\n\n"
        f"Titres collectés aujourd'hui :\n{lignes}\n\n"
        "1) Ne retiens que les articles vraiment utiles pour ce sujet (3 à 5 au maximum). "
        "Écarte tout ce qui est hors sujet ou purement commercial.\n"
        "2) Note l'importance de chaque article retenu de 1 à 5 : 5 = information majeure "
        "pour ce sujet aujourd'hui, 1 = information secondaire.\n"
        "3) Rédige un résumé de 1 à 2 phrases qui ne s'appuie que sur les articles retenus.\n"
        "Si aucun article n'est pertinent, renvoie un résumé vide et une liste vide.\n\n"
        'Réponds avec ce JSON : {"resume": "...", "choix": [{"i": numéro, "importance": 1 à 5, '
        '"pourquoi": "une phrase courte sur l\'intérêt de l\'info"}]}'
    )
    rep = client.messages.create(
        model=MODELE, max_tokens=1200, system=SYSTEME,
        messages=[{"role": "user", "content": consigne}],
    )
    texte = "".join(b.text for b in rep.content if b.type == "text")
    r = extraire_json(texte)
    if not r.get("choix"):
        r["resume"] = vide
    r["ok"] = True
    return r


def fiche(a, importance=None, pourquoi=None):
    d = {"titre": a["titre"], "source": a["source"], "lien": a["lien"],
         "date": a["date"].isoformat()}
    if importance is not None:
        d["importance"] = importance
    if pourquoi:
        d["pourquoi"] = pourquoi
    return d


def construire(cfg, resultats):
    """resultats : {id_sujet: (sujet, articles, synthese)} -> JSON final."""
    rubriques = {r["id"]: [] for r in cfg["rubriques"]}
    candidats_accueil = []
    for sid, (sujet, arts, synth) in resultats.items():
        choisis = []
        for c in synth.get("choix", []):
            i = c.get("i")
            if isinstance(i, int) and 0 <= i < len(arts):
                choisis.append((arts[i], c.get("importance", 1), c.get("pourquoi", "")))
        if not choisis and not synth.get("ok"):  # secours si la synthèse a échoué
            choisis = [(a, 1, "") for a in arts[:3]]
        rubriques[sujet["rubrique"]].append({
            "id": sid, "nom": sujet["nom"], "resume": synth.get("resume", ""),
            "actus": [fiche(a, imp, p) for a, imp, p in choisis],
        })
        for a, imp, p in choisis:
            candidats_accueil.append((imp, a["date"], sujet["nom"], a, p))
    # Accueil : les plus importants, un par sujet d'abord, sans doublon
    candidats_accueil.sort(key=lambda x: (x[0], x[1]), reverse=True)
    choisis, sujets_vus, titres = [], set(), []
    for passe in (1, 2):
        for imp, _, nom, a, p in candidats_accueil:
            n = normaliser(a["titre"])
            if len(choisis) >= NB_ACCUEIL or a in [c[3] for c in choisis]:
                continue
            if passe == 1 and nom in sujets_vus:
                continue
            if any(difflib.SequenceMatcher(None, n, v).ratio() > 0.82 for v in titres):
                continue
            choisis.append((imp, nom, a, p))
            sujets_vus.add(nom)
            titres.append(n)
    rub_de = {s["nom"]: s["rubrique"] for s, _, _ in resultats.values()}
    accueil = [dict(fiche(a, imp, p), sujet=nom, rubrique=rub_de.get(nom, "")) for imp, nom, a, p in choisis]
    return {
        "genere_le": datetime.now(timezone.utc).isoformat(),
        "rubriques": rubriques,
        "accueil": {"une": accueil[0] if accueil else None, "autres": accueil[1:]},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--collecte-seule", action="store_true")
    args = ap.parse_args()
    cfg = charger_config()

    client = None
    if not args.collecte_seule:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("ANTHROPIC_API_KEY manquante. Utilise --collecte-seule pour tester sans clé.")
        import anthropic
        client = anthropic.Anthropic()

    resultats, total = {}, 0
    for sujet in cfg["sujets"]:
        log(f"Collecte : {sujet['nom']}")
        arts = collecter(sujet, cfg)
        total += len(arts)
        log(f"  {len(arts)} article(s) retenu(s)")
        synth = None
        if client:
            try:
                synth = synthetiser(client, sujet, arts)
            except Exception as e:
                log(f"  ! synthèse échouée : {e}")
        resultats[sujet["id"]] = (sujet, arts, synth or {"resume": "Synthèse indisponible.", "choix": []})

    SORTIE.parent.mkdir(exist_ok=True)
    if args.collecte_seule:
        CANDIDATS.write_text(json.dumps(
            {sid: [fiche(a) for a in arts] for sid, (_, arts, _) in resultats.items()},
            ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"Collecte terminée : {total} article(s). Détail dans {CANDIDATS}")
        return
    SORTIE.write_text(json.dumps(construire(cfg, resultats), ensure_ascii=False, indent=2),
                      encoding="utf-8")
    log(f"Veille écrite dans {SORTIE}")
    if total == 0:
        sys.exit("Aucun article collecté : vérifier la connexion ou les sources.")


if __name__ == "__main__":
    main()
