import json
import os
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
import cloudscraper
from bs4 import BeautifulSoup
import firebase_admin
from firebase_admin import credentials, firestore

# --- 1. CONFIGURATION ---
url_mosttechs = "https://mosttechs.com/monopoly-go-free-dice/"
url_pockettactics = "https://www.pockettactics.com/free-monopoly-go-dice"
url_gamewave = "https://gamewave.fr/monopoly-go/monopoly-go-liens-des-lancers-de-de-et-d-argent-gratuits/"
filename = "scrapmonopolygo.json"


mois_en_to_num = {
    "january": "01", "jan": "01", "januray": "01",
    "february": "02", "feb": "02",
    "march": "03", "mar": "03",
    "april": "04", "apr": "04",
    "may": "05",
    "june": "06", "jun": "06",
    "july": "07", "jul": "07",
    "august": "08", "aug": "08",
    "september": "09", "sep": "09", "sept": "09",
    "october": "10", "oct": "10",
    "november": "11", "nov": "11",
    "december": "12", "dec": "12"
}

PARAMS_TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "fbclid"}
RACCOURCISSEURS = ("mply.io", "t.co", "bit.ly", "s.scope.ly")
KEYWORDS_REWARD = [
    "mply.io",
    "monopolygo",
    "scopely",
    "s.scope.ly",
    "adj.st",
    "reward-link",
    "t.co",
    "bit.ly",
]
DOMAINES_EXCLUS = [
    "t.me",
    "telegram.me",
    "twitter.com",
    "facebook.com",
    "whatsapp",
    "pinterest",
    "reddit.com",
    "apple.com",
    "google.com",
]

now = datetime.now()
date_aujourdhui_str = now.strftime("%d/%m/%Y")
date_now_str = now.strftime("%d/%m/%Y @ %H:%M")
heure_actuelle_str = now.strftime("%H:%M")
limite_conservation = now - timedelta(days=5)

cache_resolutions = {}


def resoudre_url_finale(url, scraper_client=None):
    """Suit les redirections des raccourcisseurs pour retrouver le reward-link cible."""
    url_propre = url.strip()
    if not scraper_client:
        return url_propre
    host = urlsplit(url_propre).netloc.lower()
    if not any(r in host for r in RACCOURCISSEURS):
        return url_propre
    if url_propre in cache_resolutions:
        return cache_resolutions[url_propre]

    url_finale = url_propre
    try:
        resp = scraper_client.get(url_propre, allow_redirects=True, timeout=8, stream=True)
        url_finale = resp.url or url_propre
        resp.close()
    except Exception:
        pass

    cache_resolutions[url_propre] = url_finale
    return url_finale


def normaliser_url(url, scraper_client=None):
    """Clé unique par récompense : reward-link:<id> si résolu, sinon l'URL d'origine nettoyée."""
    url_propre = url.strip()
    cible = resoudre_url_finale(url_propre, scraper_client)

    parts_cible = urlsplit(cible.strip())
    match_reward = re.search(r"/reward-link/([^/?#]+)", parts_cible.path, re.IGNORECASE)
    if match_reward:
        return f"reward-link:{match_reward.group(1).lower()}"

    parts = urlsplit(url_propre)
    path = parts.path.rstrip("/")
    query_filtree = sorted(
        (k.lower(), v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in PARAMS_TRACKING and not k.lower().startswith("adjust_")
    )
    return urlunsplit(("https", parts.netloc.lower(), path, urlencode(query_filtree), ""))


def calculer_badge(date_lien_str, date_premier_scraping_str):
    """N'active NEW que si la date publiée est celle d'aujourd'hui et depuis moins de 6 h."""
    if date_lien_str != date_aujourdhui_str:
        return ""
    try:
        dt_premier = datetime.strptime(date_premier_scraping_str, "%d/%m/%Y @ %H:%M")
        return "NEW" if timedelta(0) <= (now - dt_premier) < timedelta(hours=6) else ""
    except Exception:
        return ""


def extraire_date_mosttechs(texte):
    """Parse les formats '25.Dec.2026', '27.11.2026' ou '25 December 2026'."""
    t = texte.strip().lower()

    m_alpha = re.search(r"\b(\d{1,2})\s*[.\s/-]\s*([a-z]{3,})\s*[.\s/-]\s*(\d{4})\b", t)
    if m_alpha and m_alpha.group(2) in mois_en_to_num:
        jour = m_alpha.group(1).zfill(2)
        mois = mois_en_to_num[m_alpha.group(2)]
        annee = m_alpha.group(3)
        return f"{jour}/{mois}/{annee}", m_alpha.start()

    m_num = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", t)
    if m_num:
        jour = m_num.group(1).zfill(2)
        mois = m_num.group(2).zfill(2)
        annee = m_num.group(3)
        try:
            datetime.strptime(f"{jour}/{mois}/{annee}", "%d/%m/%Y")
            return f"{jour}/{mois}/{annee}", m_num.start()
        except ValueError:
            return None, None

    return None, None


def extraire_recompense_mosttechs(texte, pos_date):
    """Extrait le libellé avant la date (ex: '2. 150 dice 25.Dec.2026' -> '150 dice')."""
    avant_date = texte[:pos_date].strip() if pos_date is not None else texte.strip()
    avant_date = re.sub(r"^\d+\.\s*", "", avant_date).strip(" -–:|")
    return avant_date if avant_date else "Dés gratuits"


def extraire_infos_pockettactics(texte):
    """Parse 'Link - 25 free dice, added December 24' ou 'Link - ..., active October 7 to January 8'."""
    propre = re.sub(r"^link\s*[-–:]\s*", "", texte.strip(), flags=re.IGNORECASE)
    recompense = re.split(r",\s*(?:added|active)\b", propre, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    if not recompense:
        recompense = "Dés gratuits"

    m_date = re.search(r"\b(?:added|active)\s+([a-z]+)\s+(\d{1,2})\b", propre, re.IGNORECASE)
    if m_date and m_date.group(1).lower() in mois_en_to_num:
        num_mois = int(mois_en_to_num[m_date.group(1).lower()])
        jour = m_date.group(2).zfill(2)
        annee = now.year - 1 if num_mois > now.month else now.year
        est_plage_active = bool(re.search(r",\s*active\b", propre, re.IGNORECASE))
        return f"{jour}/{str(num_mois).zfill(2)}/{annee}", recompense, est_plage_active

    return date_aujourdhui_str, recompense, False


def enregistrer_lien(source, href, date_str, heure_str, recompense, scraper_client):
    """Déduplique et ajoute un lien à json_data sans rajeunir un lien déjà connu."""
    global nouveaux_liens_detectes

    cle = normaliser_url(href, scraper_client)
    if cle in liens_visites_session:
        print(f"[Doublon ignoré] {source} | {recompense} | {href} -> {cle}")
        return
    liens_visites_session.add(cle)

    if cle in anciens_liens:
        ancien = anciens_liens[cle]
        date_origine = ancien.get("date", date_str)
        date_premier_scraping_str = ancien.get("date_scraping", date_now_str)

        try:
            dt_ancien = datetime.strptime(date_premier_scraping_str, "%d/%m/%Y @ %H:%M")
            dt_vue = datetime.strptime(date_str, "%d/%m/%Y")
            if dt_ancien < limite_conservation and dt_vue >= limite_conservation:
                date_origine = date_str
                date_premier_scraping_str = f"{date_str} @ {heure_str}"
        except Exception:
            pass

        badge_actuel = calculer_badge(date_origine, date_premier_scraping_str)

        json_data.append({
            "source": ancien.get("source", source),
            "date_scraping": date_premier_scraping_str,
            "date_scraping1": date_premier_scraping_str,
            "date": date_origine,
            "heure": ancien.get("heure", heure_str),
            "recompense": ancien.get("recompense", recompense),
            "lienurl": href,
            "badge": badge_actuel,
        })
    else:
        est_du_jour = date_str == date_aujourdhui_str
        if est_du_jour:
            nouveaux_liens_detectes += 1

        json_data.append({
            "source": source,
            "date_scraping": date_now_str if est_du_jour else f"{date_str} @ {heure_str}",
            "date_scraping1": f"{date_str} @ {heure_str}",
            "date": date_str,
            "heure": heure_str,
            "recompense": recompense,
            "lienurl": href,
            "badge": "NEW" if est_du_jour else "",
        })


# --- 1B. INITIALISATION FIREBASE ---
firebase_key_raw = os.environ.get("FIREBASE_KEY")
if not firebase_key_raw:
    raise ValueError("Le secret FIREBASE_KEY est introuvable dans l'environnement.")

if not firebase_admin._apps:
    cred_json = json.loads(firebase_key_raw)
    cred = credentials.Certificate(cred_json)
    firebase_admin.initialize_app(cred)

db = firestore.client()

# Client anti-bot pour contourner Cloudflare et résoudre les redirections
scraper = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})

# --- 2. CHARGEMENT & NETTOYAGE DE L'HISTORIQUE ---
anciens_liens = {}
if os.path.exists(filename):
    try:
        with open(filename, mode="r", encoding="utf-8") as json_file:
            data_chargee = json.load(json_file)
            if isinstance(data_chargee, list):
                for item in data_chargee:
                    if "lienurl" in item:
                        cle = normaliser_url(item["lienurl"], scraper)
                        if cle in anciens_liens:
                            continue
                        anciens_liens[cle] = item
    except Exception as e:
        print(f"[Attention] Impossible de lire l'historique JSON : {e}")

json_data = []
liens_visites_session = set()
nouveaux_liens_detectes = 0

# =====================================================================
# --- 3A. SCRAPING DE MOSTTECHS (MONOPOLY GO) ---
# =====================================================================
try:
    response = scraper.get(url_mosttechs, timeout=15)
    status_code = response.status_code
    html_text = response.text
except Exception as e:
    status_code = 500
    html_text = ""
    print(f"[Erreur Mosttechs] Connexion impossible : {e}")

if status_code == 200:
    soup = BeautifulSoup(html_text, "html.parser")
    entry_content = soup.find(class_="entry-content") or soup
    current_date_str = date_aujourdhui_str

    for element in entry_content.find_all(["p", "li"]):
        text = element.get_text(" ", strip=True)
        date_trouvee, pos_date = extraire_date_mosttechs(text)
        if date_trouvee:
            current_date_str = date_trouvee

        try:
            date_section = datetime.strptime(current_date_str, "%d/%m/%Y")
            if date_section < limite_conservation:
                continue
        except Exception:
            pass

        links = element.find_all("a", href=True)
        if not links:
            continue

        type_recompense = extraire_recompense_mosttechs(text, pos_date)

        for link in links:
            href = link["href"].strip()
            if href.startswith("/") or any(p in href.lower() for p in DOMAINES_EXCLUS):
                continue

            if any(key in href.lower() for key in KEYWORDS_REWARD):
                enregistrer_lien("mosttechs", href, current_date_str, heure_actuelle_str, type_recompense, scraper)
else:
    print(f"[Erreur] Échec de la communication réseau avec Mosttechs (Code {status_code}).")

# =====================================================================
# --- 3B. SCRAPING DE POCKET TACTICS (MONOPOLY GO) ---
# =====================================================================
nb_pt_ajoutes = 0

try:
    response = scraper.get(url_pockettactics, timeout=15)
    status_code = response.status_code
    html_text = response.text
except Exception as e:
    status_code = 500
    html_text = ""
    print(f"[Erreur Pocket Tactics] Connexion impossible : {e}")

if status_code == 200:
    soup = BeautifulSoup(html_text, "html.parser")
    zone_article = soup.find("article") or soup.find("main") or soup

    for element in zone_article.find_all(["p", "h2", "h3", "h4", "li"]):
        text = re.sub(r"\s+", " ", element.get_text(" ", strip=True))
        text_clean = text.lower().strip(" :.-")

        if element.name != "li" and text_clean.startswith("expired links") and len(text_clean) < 25:
            break

        if element.name != "li":
            continue

        liens_trouves = [
            a["href"].strip()
            for a in element.find_all("a", href=True)
            if not a["href"].strip().startswith("/")
            and not any(p in a["href"].lower() for p in DOMAINES_EXCLUS)
            and any(key in a["href"].lower() for key in KEYWORDS_REWARD)
        ]
        if not liens_trouves:
            continue

        current_date_str, type_recompense, est_plage_active = extraire_infos_pockettactics(text)

        if est_plage_active:
            continue

        try:
            date_section = datetime.strptime(current_date_str, "%d/%m/%Y")
            if date_section < limite_conservation:
                continue
        except Exception:
            pass

        for href in liens_trouves:
            enregistrer_lien("pockettactics", href, current_date_str, heure_actuelle_str, type_recompense, scraper)
            nb_pt_ajoutes += 1

    print(f"[Pocket Tactics] {nb_pt_ajoutes} lien(s) actif(s) repéré(s).")
else:
    print(f"[Erreur] Échec de la communication réseau avec Pocket Tactics (Code {status_code}).")

# =====================================================================
# --- 3C. SCRAPING DE GAMEWAVE ---
# =====================================================================
nb_gw_ajoutes = 0

try:
    response = scraper.get(url_gamewave, timeout=15)
    status_code = response.status_code
    html_text = response.text
except Exception as e:
    status_code = 500
    html_text = ""
    print(f"[Erreur Gamewave] Connexion impossible : {e}")

if status_code == 200:
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table")

    if not table:
        print(f"[Gamewave] Aucun tableau HTML trouvé sur {response.url}.")
    else:
        rows = table.find_all("tr")[1:]
        for row in rows:
            cols = row.find_all("td")
            if len(cols) < 3:
                continue

            date_heure_text = cols[0].get_text(" ", strip=True)
            recompense_text = cols[1].get_text(" ", strip=True)
            link_tag = cols[2].find("a", href=True)
            if not link_tag:
                continue

            href = link_tag["href"].strip()
            match_dt = re.search(r"(\d{2}/\d{2}/\d{4})(?:\s+à\s+(\d{2}:\d{2}))?", date_heure_text)
            if match_dt:
                current_date_str = match_dt.group(1)
                heure_str = match_dt.group(2) or "00:00"
            else:
                current_date_str = date_aujourdhui_str
                heure_str = "00:00"

            try:
                date_section = datetime.strptime(current_date_str, "%d/%m/%Y")
                if date_section < limite_conservation:
                    continue
            except Exception:
                pass

            enregistrer_lien("gamewave", href, current_date_str, heure_str, recompense_text, scraper)
            nb_gw_ajoutes += 1

        print(f"[Gamewave] {nb_gw_ajoutes} lien(s) actif(s) repéré(s).")
else:
    print(f"[Erreur] Échec de la communication réseau avec Gamewave (Code {status_code}).")

# =====================================================================
# --- 4. TRAITEMENT FINAL & ENREGISTREMENT ---
# =====================================================================
if not json_data and anciens_liens:
    json_data = list(anciens_liens.values())


def est_recent(item):
    try:
        dt_scraping = datetime.strptime(item.get("date_scraping", ""), "%d/%m/%Y @ %H:%M")
        return dt_scraping >= limite_conservation
    except Exception:
        return True


json_data = [item for item in json_data if est_recent(item)]


def extraire_cle_parution(item):
    try:
        ts_scraping = datetime.strptime(item.get("date_scraping", ""), "%d/%m/%Y @ %H:%M").timestamp()
    except Exception:
        ts_scraping = 0
    try:
        ts_parution = datetime.strptime(
            f"{item.get('date', '')} {item.get('heure', '00:00')}",
            "%d/%m/%Y %H:%M",
        ).timestamp()
    except Exception:
        ts_parution = 0
    return (ts_scraping, ts_parution)


json_data.sort(key=extraire_cle_parution, reverse=True)

with open(filename, mode="w", encoding="utf-8") as json_file:
    json.dump(json_data, json_file, indent=4, ensure_ascii=False)

print(f"[Terminé] Fichier Monopoly GO {filename} mis à jour ({len(json_data)} liens valides).")

# --- 6. PUSH FIREBASE ---
if nouveaux_liens_detectes > 0:
    try:
        from firebase_admin import messaging

        db.collection("notifications").add({
            "title": "🎲 Monopoly GO Reward ! 🎁",
            "body": "New free dice have just been added !",
            "nom_du_jeu": "monopoly_go",
            "created_at": firestore.SERVER_TIMESTAMP,
        })
        print("[Firebase] Enregistrement d'historique créé.")

        message = messaging.Message(
            notification=messaging.Notification(
                title="🎲 Monopoly GO Reward ! 🎁",
                body="New free dice have just been added !",
            ),
            topic="monopoly_go",
        )

        response = messaging.send(message)
        print(f"[Firebase Push] Notification propulsée en direct avec succès ! (ID: {response})")

    except Exception as e:
        print(f"[Firebase] [Erreur] Impossible d'écrire ou d'envoyer l'alerte push direct : {e}")

