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

now = datetime.now()
date_aujourdhui_str = now.strftime("%d/%m/%Y")
date_now_str = now.strftime("%d/%m/%Y @ %H:%M")
heure_actuelle_str = now.strftime("%H:%M")
limite_conservation = now - timedelta(days=5)


def normaliser_url(url):
    """Clé stable pour éviter les doublons si le protocole, le slash final ou des utm changent."""
    url_propre = url.strip()
    parts = urlsplit(url_propre)
    query_filtree = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in PARAMS_TRACKING
    ]
    path = parts.path.rstrip("/")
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

    # Format avec points et mois texte : 25.dec.2026
    m_alpha = re.search(r"\b(\d{1,2})\s*[.\s/-]\s*([a-z]{3,})\s*[.\s/-]\s*(\d{4})\b", t)
    if m_alpha and m_alpha.group(2) in mois_en_to_num:
        jour = m_alpha.group(1).zfill(2)
        mois = mois_en_to_num[m_alpha.group(2)]
        annee = m_alpha.group(3)
        return f"{jour}/{mois}/{annee}", m_alpha.start()

    # Format avec points et mois numérique : 27.11.2026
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


# --- 1B. INITIALISATION FIREBASE ---
firebase_key_raw = os.environ.get("FIREBASE_KEY")
if not firebase_key_raw:
    raise ValueError("Le secret FIREBASE_KEY est introuvable dans l'environnement.")

if not firebase_admin._apps:
    cred_json = json.loads(firebase_key_raw)
    cred = credentials.Certificate(cred_json)
    firebase_admin.initialize_app(cred)

db = firestore.client()

# --- 2. CHARGEMENT & NETTOYAGE DE L'HISTORIQUE ---
anciens_liens = {}
if os.path.exists(filename):
    try:
        with open(filename, mode="r", encoding="utf-8") as json_file:
            data_chargee = json.load(json_file)
            if isinstance(data_chargee, list):
                for item in data_chargee:
                    if "lienurl" in item:
                        cle = normaliser_url(item["lienurl"])
                        try:
                            date_objet = datetime.strptime(item.get("date", ""), "%d/%m/%Y")
                            if date_objet >= limite_conservation:
                                anciens_liens[cle] = item
                        except Exception:
                            anciens_liens[cle] = item
    except Exception as e:
        print(f"[Attention] Impossible de lire l'historique JSON : {e}")

# Client anti-bot pour contourner Cloudflare
scraper = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})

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

    keywords = [
        "mply.io",
        "monopolygo",
        "scopely",
        "s.scope.ly",
        "adj.st",
        "reward-link",
        "t.co",
        "bit.ly",
    ]
    domaines_exclus = [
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
            if href.startswith("/") or any(p in href.lower() for p in domaines_exclus):
                continue

            if any(key in href.lower() for key in keywords):
                cle = normaliser_url(href)
                if cle in liens_visites_session:
                    continue
                liens_visites_session.add(cle)

                if cle in anciens_liens:
                    ancien = anciens_liens[cle]
                    date_premier_scraping_str = ancien.get("date_scraping", date_now_str)
                    badge_actuel = calculer_badge(current_date_str, date_premier_scraping_str)

                    json_data.append({
                        "source": ancien.get("source", "mosttechs"),
                        "date_scraping": date_premier_scraping_str,
                        "date_scraping1": ancien.get("date_scraping1", f"{current_date_str} @ {heure_actuelle_str}"),
                        "date": current_date_str,
                        "heure": ancien.get("heure", "00:00"),
                        "recompense": ancien.get("recompense", type_recompense),
                        "lienurl": href,
                        "badge": badge_actuel,
                    })
                else:
                    est_du_jour = current_date_str == date_aujourdhui_str
                    if est_du_jour:
                        nouveaux_liens_detectes += 1

                    json_data.append({
                        "source": "mosttechs",
                        "date_scraping": date_now_str if est_du_jour else f"{current_date_str} @ 00:00",
                        "date_scraping1": f"{current_date_str} @ {heure_actuelle_str}",
                        "date": current_date_str,
                        "heure": heure_actuelle_str,
                        "recompense": type_recompense,
                        "lienurl": href,
                        "badge": "NEW" if est_du_jour else "",
                    })
else:
    print(f"[Erreur] Échec de la communication réseau avec Mosttechs (Code {status_code}).")


# =====================================================================
# --- 3B. SCRAPING DE GAMEWAVE ---
# =====================================================================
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
    if table:
        rows = table.find_all("tr")[1:]  # On ignore l'en-tête (Date et heure | Dés gratuits | Lien quotidien)
        for row in rows:
            cols = row.find_all("td")
            if len(cols) >= 3:
                date_heure_text = cols[0].get_text().strip()
                recompense_text = cols[1].get_text().strip()
                link_tag = cols[2].find("a", href=True)

                if link_tag:
                    href = link_tag["href"].strip()

                    match = re.search(r"(\d{2}/\d{2}/\d{4})\s+à\s+(\d{2}:\d{2})", date_heure_text)
                    if match:
                        current_date_str = match.group(1)
                        heure_str = match.group(2)
                    else:
                        current_date_str = date_aujourdhui_str
                        heure_str = "00:00"

                    try:
                        date_section = datetime.strptime(current_date_str, "%d/%m/%Y")
                        if date_section < limite_conservation:
                            continue
                    except Exception:
                        pass

                    cle = normaliser_url(href)
                    if cle in liens_visites_session:
                        continue
                    liens_visites_session.add(cle)

                    if cle in anciens_liens:
                        ancien = anciens_liens[cle]
                        date_premier_scraping_str = ancien.get("date_scraping", date_now_str)
                        badge_actuel = calculer_badge(current_date_str, date_premier_scraping_str)

                        json_data.append({
                            "source": ancien.get("source", "gamewave"),
                            "date_scraping": date_premier_scraping_str,
                            "date_scraping1": ancien.get("date_scraping1", f"{current_date_str} @ {heure_str}"),
                            "date": current_date_str,
                            "heure": ancien.get("heure", heure_str),
                            "recompense": ancien.get("recompense", recompense_text),
                            "lienurl": href,
                            "badge": badge_actuel,
                        })
                    else:
                        est_du_jour = current_date_str == date_aujourdhui_str
                        if est_du_jour:
                            nouveaux_liens_detectes += 1

                        json_data.append({
                            "source": "gamewave",
                            "date_scraping": date_now_str if est_du_jour else f"{current_date_str} @ {heure_str}",
                            "date_scraping1": f"{current_date_str} @ {heure_str}",
                            "date": current_date_str,
                            "heure": heure_str,
                            "recompense": recompense_text,
                            "lienurl": href,
                            "badge": "NEW" if est_du_jour else "",
                        })
else:
    print(f"[Erreur] Échec de la communication réseau avec Gamewave (Code {status_code}).")


# =====================================================================
# --- 4. TRAITEMENT FINAL & ENREGISTREMENT ---
# =====================================================================
if not json_data and anciens_liens:
    json_data = list(anciens_liens.values())


def extraire_cle_parution(item):
    try:
        return datetime.strptime(item.get("date", ""), "%d/%m/%Y").timestamp()
    except Exception:
        return 0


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
