# -*- coding: utf-8 -*-
"""Classement de poker - version bac à sable (Flask + SQLite)."""
import json
import re
import secrets
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import date, timedelta
from functools import wraps

from flask import Flask, request, redirect, render_template_string, abort, session
from werkzeug.security import check_password_hash, generate_password_hash

DB = "poker.db"
app = Flask(__name__)

# ---------- Base de données ----------

def db():
    # timeout : attend jusqu'à 30 s un verrou détenu par l'autre worker gunicorn
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn

def _colonnes(c, table):
    return {row["name"] for row in c.execute(f"PRAGMA table_info({table})")}

# Méthode de hachage imposée : le défaut de Werkzeug récent (scrypt) n'existe pas
# dans le hashlib du Python 3.8 du Synology.
_HACHAGE = "pbkdf2:sha256"

def init_db():
    """Crée les tables et migre doucement. Retente si la base est verrouillée
    (les 2 workers gunicorn peuvent démarrer simultanément)."""
    for tentative in range(3):
        try:
            _init_db()
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or tentative == 2:
                raise
            time.sleep(2)

def _init_db():
    with closing(db()) as c, c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS joueurs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nom TEXT UNIQUE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resultats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            jour TEXT NOT NULL,          -- AAAA-MM-JJ
            joueur_id INTEGER NOT NULL REFERENCES joueurs(id),
            points INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS soirees (
            jour TEXT PRIMARY KEY,       -- AAAA-MM-JJ (même clé que resultats.jour)
            lieu TEXT DEFAULT '',
            nb_joueurs INTEGER DEFAULT 0,
            gain1 INTEGER,               -- gains du 1er, 2e, 3e (entiers uniquement)
            gain2 INTEGER,
            gain3 INTEGER,
            faits TEXT DEFAULT ''        -- faits marquants
        );
        """)
        # Migration douce : kills et recaves sur chaque résultat
        # (1 kill = +1 point, 1 recave = -1 point, comptés en fin de partie)
        cols = _colonnes(c, "resultats")
        if "kills" not in cols:
            c.execute("ALTER TABLE resultats ADD COLUMN kills INTEGER NOT NULL DEFAULT 0")
        if "recaves" not in cols:
            c.execute("ALTER TABLE resultats ADD COLUMN recaves INTEGER NOT NULL DEFAULT 0")
        # Migration douce : gain net de chaque joueur (mise et recaves déduites)
        if "gain" not in cols:
            c.execute("ALTER TABLE resultats ADD COLUMN gain INTEGER")
        if "rang" not in cols:
            c.execute("ALTER TABLE resultats ADD COLUMN rang INTEGER")
            anciens = c.execute("SELECT id, jour FROM resultats "
                                "ORDER BY jour, points + kills - recaves DESC, id").fetchall()
            positions = {}
            for a in anciens:
                positions[a[1]] = positions.get(a[1], 0) + 1
                c.execute("UPDATE resultats SET rang=? WHERE id=?", (positions[a[1]], a[0]))
        # Migration douce : créer une fiche soirée pour chaque date déjà saisie
        # (écriture évitée si rien à ajouter : les 2 workers bootent ensemble)
        manquants = c.execute("SELECT DISTINCT jour FROM resultats "
                              "WHERE jour NOT IN (SELECT jour FROM soirees)").fetchall()
        if manquants:
            c.executemany("INSERT OR IGNORE INTO soirees (jour) VALUES (?)",
                          [(m[0],) for m in manquants])
        # Comptes d'accès : clé de session + mots de passe hachés (visiteur / admin)
        # (insérés seulement s'ils n'existent pas encore)
        c.executescript("""
        CREATE TABLE IF NOT EXISTS parametres (
            cle TEXT PRIMARY KEY,
            valeur TEXT NOT NULL
        );
        """)
        manquants = {cle for cle, in c.execute("SELECT cle FROM parametres")} ^ \
                    {"secret_key", "mdp_visiteur", "mdp_admin"}
        if "secret_key" in manquants:
            c.execute("INSERT INTO parametres (cle, valeur) VALUES ('secret_key', ?)",
                      (secrets.token_hex(32),))
        if "mdp_visiteur" in manquants:
            c.execute("INSERT INTO parametres (cle, valeur) VALUES ('mdp_visiteur', ?)",
                      (generate_password_hash("visiteur", method=_HACHAGE),))
        if "mdp_admin" in manquants:
            c.execute("INSERT INTO parametres (cle, valeur) VALUES ('mdp_admin', ?)",
                      (generate_password_hash("admin", method=_HACHAGE),))
        # Comptes nominatifs (login + mot de passe + rôle). Au premier passage,
        # on reprend les mots de passe visiteur/admin déjà définis.
        c.executescript("""
        CREATE TABLE IF NOT EXISTS comptes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nom TEXT UNIQUE NOT NULL,
            mdp TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'visiteur'
        );
        """)
        if c.execute("SELECT 1 FROM comptes LIMIT 1").fetchone() is None:
            def _hash_existant(cle, defaut):
                row = c.execute("SELECT valeur FROM parametres WHERE cle=?", (cle,)).fetchone()
                return row[0] if row else generate_password_hash(defaut, method=_HACHAGE)
            c.execute("INSERT INTO comptes (nom, mdp, role) VALUES ('admin', ?, 'admin')",
                      (_hash_existant("mdp_admin", "admin"),))
            c.execute("INSERT INTO comptes (nom, mdp, role) VALUES ('visiteur', ?, 'visiteur')",
                      (_hash_existant("mdp_visiteur", "visiteur"),))

# Créée au chargement du module (et pas seulement dans __main__),
# pour que ça marche aussi avec gunicorn / flask run.
init_db()

# ---------- Accès : visiteur (lecture) / admin (écriture) ----------

app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

def charger_cle_session():
    """(Re)charge la clé de signature des cookies depuis la base."""
    with closing(db()) as c:
        row = c.execute("SELECT valeur FROM parametres WHERE cle='secret_key'").fetchone()
    app.secret_key = row[0]

# Flask ouvre la session AVANT les before_request : la clé doit être chargée
# dès le démarrage, pas à la première requête.
charger_cle_session()

def _param(cle):
    with closing(db()) as c:
        row = c.execute("SELECT valeur FROM parametres WHERE cle=?", (cle,)).fetchone()
    return row[0]

def role_courant():
    return session.get("role") or ""

def admin_requis(f):
    """Réserve une route aux admins ; les autres sont renvoyés vers la connexion."""
    @wraps(f)
    def g(*args, **kwargs):
        if role_courant() != "admin":
            return redirect("/connexion?erreur=droits")
        return f(*args, **kwargs)
    return g

# ---------- Points effectifs ----------

def points_effectifs_sql():
    return "r.points + r.kills - r.recaves"

def detail_kills_recaves(points, kills, recaves):
    """« 12 +2 −1 » : points de base, puis bonus kills et malus recaves."""
    d = str(points)
    if kills:
        d += f" +{kills}"
    if recaves:
        d += f" −{recaves}"
    return d

# ---------- Gabarit commun ----------

NAV = ('<div class="nav">'
       '<a href="/">&#x1F3C6; Classement</a>'
       '<a href="/soirees">&#x1F4C5; Soirées</a>'
       '<a href="/timer">&#x23F1; Timer</a>'
       '<a href="/joueur">&#x1F464; Joueurs</a>'
       '</div>')

HEAD = """
<!doctype html>
<html lang="fr"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>{{ titre }}</title>
<style>
 body{font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;max-width:560px;margin:0 auto;
   padding:24px 14px 56px;color:#ece7df;
   background:linear-gradient(rgba(5,3,1,.84),rgba(5,3,1,.9)),
   url("/static/fond.png") center/cover fixed no-repeat #0a0705}
 h1{font-size:1.5em;color:#ffa63d;margin:16px 0 12px;text-shadow:0 2px 12px rgba(0,0,0,.6)}
 h2{margin-top:34px;font-size:1.12em;color:#dfe7f2}
 table{width:100%;border-collapse:separate;border-spacing:0;background:rgba(16,10,5,.97);
   border:1px solid rgba(255,255,255,.09);border-radius:12px;overflow:hidden;margin:10px 0 16px;
   box-shadow:0 6px 18px rgba(0,0,0,.35)}
 th{font-size:.72em;text-transform:uppercase;letter-spacing:.08em;color:#c9a97f;
   background:rgba(255,166,61,.08);padding:10px;text-align:left}
 td{padding:9px 10px;border-bottom:1px solid rgba(255,255,255,.06)}
 tr:last-child td{border-bottom:0}
 tr:hover td{background:rgba(255,166,61,.05)}
 .podium td:first-child{font-weight:700;color:#ffa63d}
 form{margin:22px 0;padding:16px 18px;background:rgba(16,10,5,.97);border:1px solid rgba(255,255,255,.09);
   border-radius:12px;box-shadow:0 6px 18px rgba(0,0,0,.35)}
 label{display:block;margin-top:10px;font-size:.92em;color:#d8c9b4}
 input,select,textarea,button{padding:9px 10px;margin:4px 0;width:100%;box-sizing:border-box;border-radius:8px}
 input,select,textarea{background:#191009;color:#f3ede4;border:1px solid #3f2d18;font-family:inherit}
 textarea{font-family:inherit;min-height:70px}
 input:focus,select,textarea:focus{outline:none;border-color:#ffa63d;box-shadow:0 0 0 3px rgba(255,166,61,.16)}
 input::placeholder,textarea::placeholder{color:#8a7a64}
 button{background:linear-gradient(180deg,#e8862a,#c46411);color:#fff;border:0;cursor:pointer;
   font-weight:600;letter-spacing:.02em;box-shadow:0 3px 10px rgba(0,0,0,.35)}
 button:hover{filter:brightness(1.12)}
 button:active{transform:translateY(1px)}
 .nav{margin:0 0 18px;display:flex;flex-wrap:wrap;gap:8px}
 .nav a{text-decoration:none;color:#ffa63d;font-weight:600;font-size:.92em;background:rgba(0,0,0,.4);
   border:1px solid rgba(255,166,61,.35);padding:7px 14px;border-radius:999px}
 .nav a:hover{background:rgba(255,166,61,.14)}
 .info{color:#bfae97;font-size:.92em;margin:6px 0}
 .gains{background:rgba(255,166,61,.10);border:1px solid rgba(255,166,61,.32);border-radius:10px;
   padding:9px 12px;margin:6px 0;font-size:.95em}
 .gains-ligne{display:flex;gap:6px;margin-top:8px}
 .gains-ligne label{flex:1;margin:0}
 .faits{background:rgba(96,150,255,.10);border:1px solid rgba(96,150,255,.28);border-radius:10px;
   padding:9px 12px;margin:6px 0;font-size:.95em}
 .petit a{color:#ffa63d;font-size:.9em}
 a.bouton{display:block;text-align:center;background:linear-gradient(180deg,#e8862a,#c46411);color:#fff;
   padding:11px;border-radius:10px;text-decoration:none;font-weight:600;margin:14px 0;
   box-shadow:0 3px 10px rgba(0,0,0,.35)}
 .ligne{display:flex;gap:6px;align-items:center}
 .ligne select{flex:2}
 .ligne input{flex:1}
 .ligne input.kr{flex:none;width:58px;text-align:center}
 .ligne .suppr{width:44px;flex:none;background:linear-gradient(180deg,#c74b42,#a33229);box-shadow:none}
 .entetes{display:flex;gap:6px;align-items:center;font-weight:600;font-size:.78em;text-transform:uppercase;
   letter-spacing:.06em;color:#c9a97f;margin:4px 0}
 .entetes .h-j{flex:2}
 .entetes .h-p{flex:1}
 .entetes .h-kr{flex:none;width:58px;text-align:center}
 .entetes .h-x{flex:none;width:44px}
 button.secondaire{background:linear-gradient(180deg,#6b5b47,#4d4132);box-shadow:none}
 fieldset{border:1px solid rgba(255,255,255,.15);border-radius:10px;margin:14px 0;padding:10px 12px}
 legend{font-weight:600;padding:0 6px;color:#ffa63d}
 .erreur{color:#ffb4ab;background:rgba(199,75,66,.16);border:1px solid rgba(199,75,66,.45);
   border-radius:10px;padding:9px 12px;margin:6px 0;font-weight:600}
 form.mini{display:flex;gap:6px;align-items:center;margin:0;padding:0;background:none;border:0;
   border-radius:0;box-shadow:none}
 .mini input{margin:0;flex:1}
 .mini button{width:auto;margin:0;flex:none}
 button.rouge{background:linear-gradient(180deg,#c74b42,#a33229);box-shadow:none}
 td.act{width:1%;white-space:nowrap}
 td.zero{color:#7d6f5c}
 .compte{display:flex;justify-content:flex-end;align-items:center;gap:12px;margin:0 2px 12px}
 .compte a{color:#c9a97f;font-size:.85em;text-decoration:none}
 .compte a:hover{color:#ffa63d}
 .badge{font-size:.78em;font-weight:600;padding:4px 10px;border-radius:999px}
 .b-admin{background:rgba(255,166,61,.16);color:#ffa63d;border:1px solid rgba(255,166,61,.4)}
 .b-vis{background:rgba(96,150,255,.12);color:#9dc0ff;border:1px solid rgba(96,150,255,.35)}
 :root{color-scheme:dark}
</style>
<div class="compte">
{% if role == 'admin' %}
  <span class="badge b-admin">&#x1F6E1; Admin{% if nom %} &middot; {{ nom }}{% endif %}</span>
  <a href="/parametres">&#x2699; Comptes</a>
  <a href="/deconnexion">Se déconnecter</a>
{% elif role == 'visiteur' %}
  <span class="badge b-vis">&#x1F441; Visiteur{% if nom %} &middot; {{ nom }}{% endif %}</span>
  <a href="/deconnexion">Se déconnecter</a>
{% else %}
  <a href="/connexion">&#x1F512; Connexion</a>
{% endif %}
</div>
{{ nav|safe }}
"""
def page(titre, corps, **ctx):
    """Assemble l'en-tête commun et le corps de la page (autoescape Jinja actif)."""
    ctx.setdefault("role", session.get("role") or "")
    ctx.setdefault("nom", session.get("nom") or "")
    return render_template_string(HEAD + corps, titre=titre, nav=NAV, **ctx)

# ---------- Page : classement général ----------

CLASSEMENT = """
<h1>&#x1F3C6; Classement de la saison</h1>
<form method="get" action="/">
  <label>Saison
    <select name="saison" onchange="this.form.submit()">
      <option value="">Toutes les saisons</option>
      {% for s in saisons %}
      <option value="{{ s }}" {% if s == saison %}selected{% endif %}>Saison {{ s }}</option>
      {% endfor %}
    </select>
  </label>
</form>
<table>
<tr><th>#</th><th>Joueur</th><th>Points</th><th>Kills</th><th>Recaves</th><th>Victoires</th><th>Soirées</th><th>Gains</th></tr>
{% for i, nom, pts, kills, recaves, wins, nb, gain in lignes %}
<tr class="podium">
    <td>{{ i }}</td><td>{{ nom }}</td><td>{{ pts }}</td>
    <td {% if not kills %}class="zero"{% endif %}>{{ kills }}</td>
    <td {% if not recaves %}class="zero"{% endif %}>{{ recaves }}</td>
    <td {% if not wins %}class="zero"{% endif %}>{{ wins }}</td>
    <td>{{ nb }}</td><td>{{ gain }} &euro;</td></tr>
{% else %}
<tr><td colspan="8">Aucun résultat pour l'instant</td></tr>
{% endfor %}
</table>
<p class="info">Points = somme des points de chaque soirée + 1 par kill − 1 par recave.
   Victoires = soirées terminées à la 1<sup>re</sup> place.
   Gains = somme des gains de chaque soirée, mise de 5 &euro; et recaves déduites.</p>
"""

def saison_de(jour):
    y, m = int(jour[:4]), int(jour[5:7])
    return f"{y - 1}-{y}" if m < 9 else f"{y}-{y + 1}"

def saison_courante():
    return saison_de(date.today().isoformat())

@app.route("/")
def classement():
    with closing(db()) as c:
        rows = c.execute("""
            SELECT r.jour, j.nom, r.points, r.kills, r.recaves, r.gain
            FROM resultats r JOIN joueurs j ON j.id = r.joueur_id
        """).fetchall()

    saisons = sorted({saison_de(r["jour"]) for r in rows} | {saison_courante()}, reverse=True)
    saison = request.args.get("saison", saison_courante())
    if saison in saisons:
        rows = [r for r in rows if saison_de(r["jour"]) == saison]
    else:
        saison = ""

    # Classement de chaque soirée (aux points effectifs) pour compter les victoires
    par_jour = defaultdict(list)
    for r in rows:
        par_jour[r["jour"]].append(r)
    totaux = defaultdict(lambda: {"pts": 0, "kills": 0, "recaves": 0,
                                  "wins": 0, "nb": 0, "gain": 0})
    for jour, res in par_jour.items():
        res.sort(key=lambda r: r["points"] + r["kills"] - r["recaves"], reverse=True)
        for i, r in enumerate(res):
            t = totaux[r["nom"]]
            t["pts"] += r["points"] + r["kills"] - r["recaves"]
            t["kills"] += r["kills"]
            t["recaves"] += r["recaves"]
            t["nb"] += 1
            t["gain"] += r["gain"] or 0
            if i == 0:
                t["wins"] += 1
    lignes = [(i + 1, nom, v["pts"], v["kills"], v["recaves"], v["wins"], v["nb"], v["gain"])
              for i, (nom, v) in enumerate(
                  sorted(totaux.items(), key=lambda kv: (-kv[1]["pts"], -kv[1]["gain"])))]
    return page("Classement Poker", CLASSEMENT, lignes=lignes, saisons=saisons, saison=saison)

# ---------- Page : les soirées (détail + mini-classements) ----------

SOIREES = """
<h1>&#x1F4C5; Les soirées</h1>
<form method="get" action="/soirees">
  <label>Saison
    <select name="saison" onchange="this.form.submit()">
      <option value="">Toutes les saisons</option>
      {% for s in saisons %}
      <option value="{{ s }}" {% if s == saison %}selected{% endif %}>Saison {{ s }}</option>
      {% endfor %}
    </select>
  </label>
</form>
{% if admin %}<a class="bouton" href="/soiree">&#x2795; Ajouter une soirée</a>{% endif %}
{% for s in soirees %}
  <h2>Soirée du {{ s['jour'] }}</h2>
  {% if s['lieu'] or s['nb_joueurs'] %}
  <p class="info">&#x1F4CD; {{ s['lieu'] or 'lieu non renseigné' }}
     &middot; &#x1F465; {{ s['nb_joueurs'] or '?' }} joueurs</p>
  {% endif %}
  {% if s['gain1'] or s['gain2'] or s['gain3'] %}
  <p class="gains">&#x1F4B0; Gains :
     1<sup>er</sup> {{ s['gain1'] or 0 }} &euro;
     &middot; 2<sup>e</sup> {{ s['gain2'] or 0 }} &euro;
     &middot; 3<sup>e</sup> {{ s['gain3'] or 0 }} &euro;</p>
  {% endif %}
  {% if s['faits'] %}
  <p class="faits">&#x2728; {{ s['faits'] }}</p>
  {% endif %}
  {% if s['lignes'] %}
  <table>
  <tr><th>#</th><th>Joueur</th><th>Points</th><th>Kills</th><th>Recaves</th><th>Gain</th></tr>
  {% for i, nom, pts, kills, recaves, gain in s['lignes'] %}
  <tr class="podium">
      <td>{{ i }}</td><td>{{ nom }}</td><td>{{ pts }}</td>
      <td {% if not kills %}class="zero"{% endif %}>{{ kills }}</td>
      <td {% if not recaves %}class="zero"{% endif %}>{{ recaves }}</td>
      <td>{% if gain is not none %}{{ gain }} &euro;{% endif %}</td></tr>
  {% endfor %}
  </table>
  {% else %}
  <p class="info">Aucun résultat enregistré pour cette soirée.</p>
  {% endif %}
  {% if admin %}<p class="petit"><a href="/soiree/{{ s['jour'] }}/modifier">&#x270F; Modifier cette soirée</a></p>{% endif %}
{% else %}
  <p>Aucune soirée enregistrée pour l'instant.</p>
{% endfor %}
"""

@app.route("/soirees")
def liste_soirees():
    with closing(db()) as c:
        fiches = c.execute("SELECT * FROM soirees ORDER BY jour DESC").fetchall()
        rows = c.execute(f"""
            SELECT r.jour, j.nom, r.points, r.kills, r.recaves, r.gain
            FROM resultats r JOIN joueurs j ON j.id = r.joueur_id
            ORDER BY {points_effectifs_sql()} DESC, r.jour DESC, r.id
        """).fetchall()
    saisons = sorted({saison_de(f["jour"]) for f in fiches} | {saison_courante()}, reverse=True)
    saison = request.args.get("saison", saison_courante())
    if saison in saisons:
        fiches = [f for f in fiches if saison_de(f["jour"]) == saison]
    else:
        saison = ""
    par_jour = defaultdict(list)
    for r in rows:
        par_jour[r["jour"]].append(r)
    soirees = []
    for f in fiches:
        lignes = []
        for i, r in enumerate(par_jour.get(f["jour"], [])):
            pts = r["points"] + r["kills"] - r["recaves"]
            lignes.append((i + 1, r["nom"], pts, r["kills"], r["recaves"], r["gain"]))
        soirees.append(dict(f, lignes=lignes))
    return page("Classement Poker - Soirées", SOIREES, soirees=soirees,
                saisons=saisons, saison=saison, admin=role_courant() == "admin")

# ---------- Page : timer des blinds ----------

DEFAUT_TIMER = [
    {"type": "blind", "sb": 10, "bb": 20, "duree": 20},
    {"type": "blind", "sb": 20, "bb": 40, "duree": 20},
    {"type": "pause", "duree": 10},
    {"type": "blind", "sb": 40, "bb": 80, "duree": 20},
    {"type": "blind", "sb": 80, "bb": 160, "duree": 20},
]

def _timer_etapes():
    with closing(db()) as c:
        row = c.execute("SELECT valeur FROM parametres WHERE cle='timer_etapes'").fetchone()
    if row:
        try:
            etapes = json.loads(row["valeur"])
            if isinstance(etapes, list) and etapes:
                return etapes
        except ValueError:
            pass
    return DEFAUT_TIMER

def _etapes_du_form(form):
    claves = ("type", "sb", "bb", "duree")
    listes = [form.getlist(k) for k in claves]
    if len({len(l) for l in listes}) != 1:
        return None
    return [dict(zip(claves, vals)) for vals in zip(*listes)]

def _valider_etapes(rows):
    if rows is None:
        return None, "Requête invalide."
    if not 1 <= len(rows) <= 100:
        return None, "Le nombre d'étapes doit être entre 1 et 100."
    etapes = []
    for e in rows:
        d = e["duree"].strip()
        if not re.fullmatch(r"[0-9]+", d) or not 1 <= int(d) <= 240:
            return None, "La durée de chaque étape doit être un entier entre 1 et 240 minutes."
        if e["type"] == "blind":
            sb, bb = e["sb"].strip(), e["bb"].strip()
            if not re.fullmatch(r"[0-9]+", sb) or not re.fullmatch(r"[0-9]+", bb):
                return None, "Les blinds doivent être des nombres entiers positifs."
            if int(bb) < int(sb):
                return None, "La grosse blind doit être supérieure ou égale à la petite blind."
            etapes.append({"type": "blind", "sb": int(sb), "bb": int(bb), "duree": int(d)})
        elif e["type"] == "pause":
            etapes.append({"type": "pause", "duree": int(d)})
        else:
            return None, "Type d'étape inconnu."
    if not any(e["type"] == "blind" for e in etapes):
        return None, "Ajoutez au moins un niveau de blind."
    return etapes, None

REGLAGES_TIMER = """
{% macro ligne(e) %}
<div class="ligne">
  <input type="hidden" name="type" value="{{ e.type }}">
  <span class="t-label">{{ 'Niveau' if e.type == 'blind' else 'Pause' }}</span>
  {% if e.type == 'blind' %}
  <input type="number" step="1" min="0" name="sb" value="{{ e.sb }}" title="Petite blind">
  <input type="number" step="1" min="0" name="bb" value="{{ e.bb }}" title="Grosse blind">
  {% else %}
  <input type="hidden" name="sb" value="">
  <input type="hidden" name="bb" value="">
  {% endif %}
  <input type="number" step="1" min="1" name="duree" value="{{ e.duree }}" title="Durée en minutes">
  <button type="button" class="suppr" title="Retirer cette étape">&#x2715;</button>
</div>
{% endmacro %}
<style>
.ligne .t-label{flex:2;font-weight:600;color:#d8c9b4}
</style>
<h1>&#x2699; Réglages du timer</h1>
<form method="post" action="/timer/reglages">
  {% if erreur %}<p class="erreur">{{ erreur }}</p>{% endif %}
  <p class="info">Niveaux de blind (petite / grosse blind) et pauses, dans l'ordre du tournoi.
     La durée de chaque étape est en minutes.</p>
  <div class="entetes">
    <span class="h-j">Étape</span>
    <span class="h-p">SB</span>
    <span class="h-p">BB</span>
    <span class="h-p">Min</span>
    <span class="h-x"></span>
  </div>
  <div id="lignes">
    {% for e in etapes %}{{ ligne(e) }}{% endfor %}
  </div>
  <button type="button" id="add-blind" class="secondaire">&#xFF0B; Ajouter un niveau</button>
  <button type="button" id="add-pause" class="secondaire">&#x23F8; Ajouter une pause</button>
  <button type="submit">Enregistrer</button>
</form>
<template id="modele-blind">
  <div class="ligne">
    <input type="hidden" name="type" value="blind">
    <span class="t-label">Niveau</span>
    <input type="number" step="1" min="0" name="sb" value="20" title="Petite blind">
    <input type="number" step="1" min="0" name="bb" value="40" title="Grosse blind">
    <input type="number" step="1" min="1" name="duree" value="20" title="Durée en minutes">
    <button type="button" class="suppr" title="Retirer cette étape">&#x2715;</button>
  </div>
</template>
<template id="modele-pause">
  <div class="ligne">
    <input type="hidden" name="type" value="pause">
    <span class="t-label">Pause</span>
    <input type="hidden" name="sb" value="">
    <input type="hidden" name="bb" value="">
    <input type="number" step="1" min="1" name="duree" value="10" title="Durée en minutes">
    <button type="button" class="suppr" title="Retirer cette étape">&#x2715;</button>
  </div>
</template>
<script>
(function () {
  var conteneur = document.getElementById('lignes');
  document.getElementById('add-blind').addEventListener('click', function () {
    conteneur.appendChild(document.getElementById('modele-blind').content.cloneNode(true));
  });
  document.getElementById('add-pause').addEventListener('click', function () {
    conteneur.appendChild(document.getElementById('modele-pause').content.cloneNode(true));
  });
  conteneur.addEventListener('click', function (e) {
    if (!e.target.classList.contains('suppr')) return;
    var l = e.target.closest('.ligne');
    if (conteneur.children.length > 1) l.remove();
  });
})();
</script>
<p class="petit"><a href="/timer">&#x2190; Retour au timer</a></p>
"""

TIMER = """
<style>
#t-temps{font-size:4em;font-weight:700;color:#ffa63d;text-align:center;margin:12px 0;
  font-variant-numeric:tabular-nums;text-shadow:0 2px 18px rgba(0,0,0,.6)}
#t-blinds{font-size:2em;font-weight:700;text-align:center;color:#f3ede4}
#t-niveau,#t-suivant{text-align:center}
.t-controles{display:flex;gap:8px;justify-content:center;margin:16px 0;flex-wrap:wrap}
.t-controles button{width:auto;min-width:64px;padding:12px 16px;font-size:1.1em}
#t-play{min-width:150px}
.t-options{display:flex;gap:10px;align-items:center;justify-content:center;flex-wrap:wrap;margin:10px 0}
.t-options label{display:flex;align-items:center;gap:6px;margin:0}
.t-options input{width:auto;margin:0}
.t-options button{width:auto}
</style>
<h1>&#x23F1; Timer des blinds</h1>
<p class="info" id="t-niveau"></p>
<div id="t-temps">--:--</div>
<div id="t-blinds"></div>
<p class="info" id="t-suivant"></p>
<div class="t-controles">
  <button type="button" id="t-prev" title="Étape précédente">&#x23EE;</button>
  <button type="button" id="t-play">&#x25B6; Démarrer</button>
  <button type="button" id="t-next" title="Étape suivante">&#x23ED;</button>
  <button type="button" id="t-reset" class="secondaire" title="Revenir au début">&#x21BA;</button>
</div>
<div class="t-options">
  <label><input type="checkbox" id="t-son" checked> Son aux changements</label>
  <button type="button" id="t-son-test" class="secondaire">&#x1F50A; Tester</button>
  <button type="button" id="t-full" class="secondaire">&#x26F6; Plein écran</button>
</div>
{% if admin %}<a class="bouton" href="/timer/reglages">&#x2699; Réglages du timer</a>{% endif %}
<script>
(function () {
  var ETAPES = {{ etapes|tojson }};
  var CLE = 'poker-timer-etat';
  var etat = null;
  var sonActif = localStorage.getItem('poker-timer-son') !== '0';
  var ctx = null;

  function duree(e) { return e.duree * 60; }
  function nbBlinds() {
    return ETAPES.filter(function (e) { return e.type === 'blind'; }).length;
  }
  function numeroBlind(i) {
    var n = 0;
    for (var k = 0; k <= i; k++) { if (ETAPES[k].type === 'blind') n++; }
    return n;
  }
  function fmt(secondes) {
    var m = Math.floor(secondes / 60), s = secondes % 60;
    return (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
  }
  function sauver() {
    localStorage.setItem(CLE, JSON.stringify({ etapes: ETAPES, etat: etat }));
  }
  function charger() {
    try {
      var s = JSON.parse(localStorage.getItem(CLE));
      if (s && s.etat && JSON.stringify(s.etapes) === JSON.stringify(ETAPES)) {
        etat = s.etat;
        return;
      }
    } catch (err) {}
    etat = { i: 0, reste: duree(ETAPES[0]), marche: false, fin: 0 };
  }
  function resteCourant() {
    if (!etat.marche) return etat.reste;
    return Math.max(0, Math.round((etat.fin - Date.now()) / 1000));
  }
  function audio() {
    if (!ctx) {
      var AC = window.AudioContext || window.webkitAudioContext;
      if (AC) {
        try { ctx = new AC(); } catch (err) { ctx = null; }
      }
    }
    if (ctx && ctx.state === 'suspended') ctx.resume();
    return ctx;
  }
  function bip(freq, retard, dureeSon) {
    var c = audio();
    if (!c) return;
    var o = c.createOscillator(), g = c.createGain();
    o.connect(g); g.connect(c.destination);
    o.type = 'square'; o.frequency.value = freq;
    var t = c.currentTime + retard;
    g.gain.setValueAtTime(0.0001, t);
    g.gain.exponentialRampToValueAtTime(0.25, t + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, t + dureeSon);
    o.start(t); o.stop(t + dureeSon + 0.05);
  }
  function son() {
    if (!sonActif) return;
    bip(880, 0, 0.15);
    bip(880, 0.25, 0.15);
  }
  function afficher() {
    var e = ETAPES[etat.i];
    var reste = resteCourant();
    document.getElementById('t-temps').textContent = fmt(reste);
    if (e.type === 'blind') {
      document.getElementById('t-niveau').textContent =
        'Niveau ' + numeroBlind(etat.i) + ' sur ' + nbBlinds();
      document.getElementById('t-blinds').textContent = e.sb + ' / ' + e.bb;
    } else {
      document.getElementById('t-niveau').textContent = 'Pause';
      document.getElementById('t-blinds').textContent = '⏸';
    }
    var suivant = ETAPES[etat.i + 1];
    if (suivant) {
      document.getElementById('t-suivant').textContent = 'Suivant : ' +
        (suivant.type === 'blind' ? suivant.sb + ' / ' + suivant.bb : 'Pause') +
        ' · ' + suivant.duree + ' min';
    } else {
      document.getElementById('t-suivant').textContent = 'Dernière étape';
    }
    document.getElementById('t-play').textContent = etat.marche ? '⏸ Pause'
      : (reste <= 0 && etat.i === ETAPES.length - 1 ? '↺ Recommencer' : '▶ Démarrer');
  }
  function aller(i) {
    etat.i = Math.max(0, Math.min(ETAPES.length - 1, i));
    etat.reste = duree(ETAPES[etat.i]);
    etat.fin = Date.now() + etat.reste * 1000;
    son(); sauver(); afficher();
  }
  function tick() {
    if (!etat.marche) return;
    if (resteCourant() <= 0) {
      if (etat.i < ETAPES.length - 1) {
        son();
        etat.i++;
        etat.reste = duree(ETAPES[etat.i]);
        etat.fin = Date.now() + etat.reste * 1000;
        sauver(); afficher();
      } else {
        son();
        etat.marche = false;
        etat.reste = 0;
        sauver(); afficher();
      }
    } else {
      afficher();
    }
  }
  document.getElementById('t-play').addEventListener('click', function () {
    audio();
    if (etat.marche) {
      etat.reste = resteCourant();
      etat.marche = false;
    } else {
      if (etat.reste <= 0) {
        etat.i = 0;
        etat.reste = duree(ETAPES[0]);
      }
      etat.marche = true;
      etat.fin = Date.now() + etat.reste * 1000;
    }
    sauver(); afficher();
  });
  document.getElementById('t-prev').addEventListener('click', function () { aller(etat.i - 1); });
  document.getElementById('t-next').addEventListener('click', function () { aller(etat.i + 1); });
  document.getElementById('t-reset').addEventListener('click', function () {
    etat = { i: 0, reste: duree(ETAPES[0]), marche: false, fin: 0 };
    sauver(); afficher();
  });
  var caseSon = document.getElementById('t-son');
  caseSon.checked = sonActif;
  caseSon.addEventListener('change', function () {
    sonActif = caseSon.checked;
    localStorage.setItem('poker-timer-son', sonActif ? '1' : '0');
  });
  document.getElementById('t-son-test').addEventListener('click', function () {
    bip(880, 0, 0.15); bip(880, 0.25, 0.15);
  });
  document.getElementById('t-full').addEventListener('click', function () {
    if (document.fullscreenElement) { document.exitFullscreen(); }
    else if (document.documentElement.requestFullscreen) {
      document.documentElement.requestFullscreen();
    }
  });
  function deverrouillerAudio() {
    audio();
    if (ctx && ctx.state === 'running') {
      document.removeEventListener('pointerdown', deverrouillerAudio);
      document.removeEventListener('keydown', deverrouillerAudio);
    }
  }
  document.addEventListener('pointerdown', deverrouillerAudio);
  document.addEventListener('keydown', deverrouillerAudio);
  charger();
  afficher();
  setInterval(tick, 250);
})();
</script>
"""

@app.route("/timer")
def timer():
    return page("Classement Poker - Timer", TIMER, etapes=_timer_etapes(),
                admin=role_courant() == "admin")

@app.route("/timer/reglages", methods=["GET", "POST"])
@admin_requis
def reglages_timer():
    if request.method == "POST":
        rows = _etapes_du_form(request.form)
        etapes, erreur = _valider_etapes(rows)
        if erreur:
            return page("Timer - Réglages", REGLAGES_TIMER,
                        etapes=rows or [], erreur=erreur), 400
        with closing(db()) as c, c:
            c.execute("INSERT OR REPLACE INTO parametres (cle, valeur) VALUES ('timer_etapes', ?)",
                      (json.dumps(etapes),))
        return redirect("/timer")
    return page("Timer - Réglages", REGLAGES_TIMER, etapes=_timer_etapes(), erreur=None)

# ---------- Outils de validation ----------

def _gains_automatiques(rows):
    """Total = nb joueurs×5 + recaves×5 ; 3e = 5, 2e = 10, 1er = le reste."""
    n = len(rows)
    recaves = sum(int(r) for _, _, _, r in rows)
    total = n * 5 + recaves * 5
    gain3 = 5 if n >= 3 else 0
    gain2 = 10 if n >= 2 else 0
    gain1 = total - gain2 - gain3
    return gain1, gain2, gain3

def _lire_gains(form, auto):
    """Gains des trois premières places ; champ vide = valeur calculée par défaut."""
    gains = []
    for champ, defaut in zip(("gain1", "gain2", "gain3"), auto):
        brut = form.get(champ, "").strip()
        if not brut:
            gains.append(defaut)
        elif re.fullmatch(r"[0-9]+", brut):
            gains.append(int(brut))
        else:
            return None, "Les gains doivent être des nombres entiers positifs."
    return gains, None

def _gain_net(gains, rang, recaves):
    """Gain enregistré au classement : gain de rang − mise de 5 € − 5 € par recave."""
    brut = gains[rang - 1] if rang and rang <= 3 else 0
    return brut - 5 - 5 * recaves

def _lire_resultats(form):
    """Liste de (joueur_id, rang, kills, recaves) saisis ; lignes entièrement vides ignorées."""
    lignes = zip(form.getlist("joueur_id"), form.getlist("rang"),
                 form.getlist("kills"), form.getlist("recaves"))
    rows = []
    for j, rg, k, r in lignes:
        j, rg, k, r = j.strip(), rg.strip(), k.strip(), r.strip()
        if j or rg or k or r:
            rows.append((j, rg, k or "0", r or "0"))
    return rows

def _erreur_resultats(rows, ids_valides):
    vus = set()
    rangs = set()
    n = len(rows)
    for jid, rang, kills, recaves in rows:
        if not jid:
            return "Choisissez un joueur pour chaque ligne de résultat."
        if not re.fullmatch(r"[0-9]+", jid) or int(jid) not in ids_valides:
            return "Joueur inconnu."
        if int(jid) in vus:
            return "Un joueur ne peut apparaître qu'une seule fois par soirée."
        vus.add(int(jid))
        if rang:
            if not re.fullmatch(r"[0-9]+", rang) or not 1 <= int(rang) <= n:
                return f"Le rang de chaque joueur doit être un entier entre 1 et {n}."
            if int(rang) in rangs:
                return "Deux joueurs ne peuvent pas avoir le même rang."
            rangs.add(int(rang))
        for kr in (kills, recaves):
            if not re.fullmatch(r"[0-9]+", kr):
                return "Les kills et recaves doivent être des nombres entiers positifs."
    return None

def _points_du_rang(rang, nb_joueurs):
    """(nb joueurs − rang)×2, bonus podium : 1er +5, 2e +3, 3e +1."""
    bonus = {1: 5, 2: 3, 3: 1}.get(rang, 0)
    return (nb_joueurs - rang) * 2 + bonus

# ---------- Page : ajouter / modifier une soirée (résultats inclus) ----------

FORM_SOIREE = """
{% macro ligne(jid, rang, kills, recaves) %}
<div class="ligne">
  <select name="joueur_id">
    <option value="">&mdash; joueur &mdash;</option>
    {% for j in joueurs %}
    <option value="{{ j['id'] }}" {% if j['id']|string == jid %}selected{% endif %}>{{ j['nom'] }}</option>
    {% endfor %}
  </select>
  <input type="number" step="1" min="1" name="rang" value="{{ rang }}" placeholder="Rang" title="Rang final du joueur (1 = vainqueur, facultatif)">
  <input type="number" step="1" min="0" class="kr" name="kills" value="{{ kills }}" placeholder="K" title="Kills (+1 chacun)">
  <input type="number" step="1" min="0" class="kr" name="recaves" value="{{ recaves }}" placeholder="R" title="Recaves (&minus;1 chacune)">
  <button type="button" class="suppr" title="Retirer cette ligne">&#x2715;</button>
</div>
{% endmacro %}

<h1>{% if modif %}&#x270F; Soirée du {{ jour }}{% else %}&#x2795; Nouvelle soirée{% endif %}</h1>
<form method="post" action="{{ action }}">
  {% if erreur %}<p class="erreur">{{ erreur }}</p>{% endif %}

  {% if not modif %}
  <label>Date <input type="date" name="jour" value="{{ f.get('jour', '') }}" required></label>
  {% endif %}
  <label>Lieu
    <select name="lieu">
      <option value="">&mdash; lieu &mdash;</option>
      {% for l in lieux %}
      <option value="{{ l }}" {% if f.get('lieu', '') == l %}selected{% endif %}>{{ l }}</option>
      {% endfor %}
    </select>
  </label>
  <label>Faits marquants <textarea name="faits" placeholder="Main du soir, bad beat, ...">{{ f.get('faits', '') }}</textarea></label>

  <fieldset>
    <legend>&#x1F4B0; Gains</legend>
    <p class="info">Par d&eacute;faut : total = nb de joueurs &times; 5 &euro; + recaves &times; 5 &euro;,
       3<sup>e</sup> = 5 &euro;, 2<sup>e</sup> = 10 &euro;, 1<sup>er</sup> = le reste.
       Modifiables manuellement ; au classement, la mise de 5 &euro; et les recaves
       de chaque joueur sont d&eacute;duites.</p>
    <div class="gains-ligne">
      <label>1<sup>er</sup> (&euro;) <input type="number" step="1" min="0" id="gain1" name="gain1" value="{{ f.get('gain1', '') }}"></label>
      <label>2<sup>e</sup> (&euro;) <input type="number" step="1" min="0" id="gain2" name="gain2" value="{{ f.get('gain2', '') }}"></label>
      <label>3<sup>e</sup> (&euro;) <input type="number" step="1" min="0" id="gain3" name="gain3" value="{{ f.get('gain3', '') }}"></label>
    </div>
    <p class="gains" id="apercu-gains" hidden></p>
  </fieldset>

  <fieldset>
    <legend>&#x1F3C6; Résultats</legend>
    <p class="info">Saisissez le rang final de chaque joueur (1 = vainqueur).
       Points = (nb de joueurs &minus; rang) &times; 2, bonus : 1<sup>er</sup> +5,
       2<sup>e</sup> +3, 3<sup>e</sup> +1.
       K = kills (+1 point chacun) &middot; R = recaves (&minus;1 point chacune).
       Le rang est facultatif : sans rang, le joueur a 0 point de base,
       mais ses kills et recaves sont enregistrés.</p>
    {% if not joueurs %}
    <p class="info">Aucun joueur pour l'instant : ajoutez-les d'abord via <a href="/joueur">« &#x1F464; Joueurs »</a>.</p>
    {% endif %}
    <div class="entetes">
      <span class="h-j">Joueur</span>
      <span class="h-p">Rang</span>
      <span class="h-kr" title="Kills (+1 chacun)">K</span>
      <span class="h-kr" title="Recaves (&minus;1 chacune)">R</span>
      <span class="h-x"></span>
    </div>
    <div id="lignes">
      {% for jid, rang, kills, recaves in rows %}{{ ligne(jid, rang, kills, recaves) }}{% endfor %}
    </div>
    <button type="button" id="ajout-ligne" class="secondaire">&#x2795; Ajouter un joueur</button>
    <p class="info">Le nombre de joueurs est déduit des lignes saisies ; le classement de la soirée
       est établi d'après points + kills &minus; recaves ; les lignes vides sont ignorées.</p>
  </fieldset>

  <button type="submit">{% if modif %}Enregistrer{% else %}Créer la soirée{% endif %}</button>
</form>
{% if modif %}
<form class="mini" method="post" action="/soiree/{{ jour }}/supprimer"
      onsubmit="return confirm('Supprimer la soirée du {{ jour }} et tous ses résultats ?')">
  <button type="submit" class="rouge">&#x1F5D1; Supprimer cette soirée</button>
</form>
{% endif %}
<p class="petit"><a href="/soirees">&#x2190; Retour aux soirées</a></p>

<template id="modele">{{ ligne('', '', '', '') }}</template>
<script>
(function () {
  var conteneur = document.getElementById('lignes');
  var gainsInputs = ['gain1', 'gain2', 'gain3'].map(function (id) {
    return document.getElementById(id);
  });
  var modifie = gainsInputs.map(function (i) { return i.value !== ''; });
  gainsInputs.forEach(function (inp, i) {
    inp.addEventListener('input', function () {
      modifie[i] = inp.value !== '';
      majGains();
    });
  });
  document.getElementById('ajout-ligne').addEventListener('click', function () {
    conteneur.appendChild(document.getElementById('modele').content.cloneNode(true));
    majGains();
  });
  conteneur.addEventListener('click', function (e) {
    if (!e.target.classList.contains('suppr')) return;
    var l = e.target.closest('.ligne');
    if (conteneur.children.length > 1) {
      l.remove();
    } else {
      l.querySelector('select').value = '';
      l.querySelectorAll('input').forEach(function (i) { i.value = ''; });
    }
    majGains();
  });
  conteneur.addEventListener('input', majGains);
  conteneur.addEventListener('change', majGains);

  function majGains() {
    var joueurs = Array.prototype.filter.call(conteneur.querySelectorAll('.ligne'),
                    function (l) { return l.querySelector('select').value; });
    var n = joueurs.length;
    var rec = joueurs.reduce(function (s, l) {
      return s + (parseInt(l.querySelector('input[name="recaves"]').value, 10) || 0);
    }, 0);
    var total = n * 5 + rec * 5;
    var auto = [total, n >= 2 ? 10 : 0, n >= 3 ? 5 : 0];
    auto[0] = total - auto[1] - auto[2];
    gainsInputs.forEach(function (inp, i) {
      if (!modifie[i]) inp.value = auto[i];
    });
    var box = document.getElementById('apercu-gains');
    if (!n) { box.hidden = true; return; }
    box.innerHTML = '&#x1F4B0; Cagnotte : ' + total + ' &euro; ('
      + n + ' joueur(s), ' + rec + ' recave(s))';
    box.hidden = false;
  }
  majGains();
})();
</script>
"""

def _page_soiree(jour=None):
    """Formulaire commun : création (jour=None) ou modification (jour existant)."""
    modif = jour is not None
    with closing(db()) as c:
        joueurs = c.execute("SELECT id, nom FROM joueurs ORDER BY nom COLLATE NOCASE").fetchall()
        existante = anciens = None
        if modif:
            existante = c.execute("SELECT * FROM soirees WHERE jour=?", (jour,)).fetchone()
            if existante is None:
                abort(404, "Soirée inconnue")
            anciens = c.execute(f"""SELECT joueur_id, rang, kills, recaves FROM resultats r
                                    WHERE jour=? ORDER BY {points_effectifs_sql()} DESC, id""",
                                (jour,)).fetchall()
    ids_valides = {j["id"] for j in joueurs}
    action = f"/soiree/{jour}/modifier" if modif else "/soiree"
    titre = "Modifier la soirée" if modif else "Nouvelle soirée"

    lieux = [f"Chez {j['nom']}" for j in joueurs]
    if modif and existante["lieu"] and existante["lieu"] not in lieux:
        lieux.insert(0, existante["lieu"])  # ancien lieu saisi librement, à conserver

    def rendu(f, rows, erreur=None, code=200):
        return page(titre, FORM_SOIREE, joueurs=joueurs, lieux=lieux,
                    f=f, rows=rows or [("", "", "", "")],
                    erreur=erreur, modif=modif, jour=jour, action=action), code

    if request.method == "POST":
        f = request.form.to_dict()
        rows = _lire_resultats(request.form)
        erreur = None
        jour_saisi = jour
        if not modif:
            try:
                jour_saisi = date.fromisoformat(f.get("jour", "")).isoformat()
            except ValueError:
                erreur = "Date invalide."
        if not erreur:
            erreur = _erreur_resultats(rows, ids_valides)
        gains = None
        if not erreur:
            gains, erreur = _lire_gains(request.form, _gains_automatiques(rows))
        if not erreur and not modif:
            with closing(db()) as c:
                if c.execute("SELECT 1 FROM soirees WHERE jour=?", (jour_saisi,)).fetchone():
                    erreur = (f"Une soirée existe déjà le {jour_saisi} : "
                              "ouvrez-la depuis « Soirées » pour la modifier.")
        if erreur:
            return rendu(f, rows, erreur, 400)

        with closing(db()) as c, c:   # une seule transaction : tout ou rien
            c.execute("INSERT OR IGNORE INTO soirees (jour) VALUES (?)", (jour_saisi,))
            c.execute("""UPDATE soirees SET lieu=?, nb_joueurs=?, gain1=?, gain2=?, gain3=?, faits=?
                         WHERE jour=?""",
                      (request.form.get("lieu", "").strip(),
                       len(rows),
                       *gains,
                       request.form.get("faits", "").strip(),
                       jour_saisi))
            c.execute("DELETE FROM resultats WHERE jour=?", (jour_saisi,))
            c.executemany("INSERT INTO resultats (jour, joueur_id, points, kills, recaves, gain, rang) "
                          "VALUES (?,?,?,?,?,?,?)",
                          [(jour_saisi, int(j),
                            _points_du_rang(int(rg), len(rows)) if rg else 0,
                            int(k), int(r),
                            _gain_net(gains, int(rg) if rg else None, int(r)),
                            int(rg) if rg else None)
                           for j, rg, k, r in rows])
        return redirect("/soirees")

    if modif:
        f = {k: ("" if v is None else v) for k, v in dict(existante).items()}
        if f["nb_joueurs"] == 0:
            f["nb_joueurs"] = ""
        rows = [(str(a["joueur_id"]), str(a["rang"] or ""), str(a["kills"]), str(a["recaves"]))
                for a in anciens]
    else:
        f = {"jour": date.today().isoformat()}
        rows = [("", "", "", "")] * 3
    return rendu(f, rows)

@app.route("/soiree", methods=["GET", "POST"])
@admin_requis
def nouvelle_soiree():
    return _page_soiree()

@app.route("/soiree/<jour>/modifier", methods=["GET", "POST"])
@admin_requis
def modifier_soiree(jour):
    return _page_soiree(jour)

@app.route("/soiree/<jour>/supprimer", methods=["POST"])
@admin_requis
def supprimer_soiree(jour):
    """Supprime une soirée saisie par erreur : fiche et résultats."""
    with closing(db()) as c, c:
        if c.execute("SELECT 1 FROM soirees WHERE jour=?", (jour,)).fetchone() is None:
            abort(404, "Soirée inconnue")
        c.execute("DELETE FROM resultats WHERE jour=?", (jour,))
        c.execute("DELETE FROM soirees WHERE jour=?", (jour,))
    return redirect("/soirees")

@app.route("/resultat")
def ancien_menu_resultat():
    # L'ancienne page a été fusionnée dans le formulaire de soirée
    return redirect("/soirees")

# ---------- Pages : connexion, déconnexion, mots de passe ----------

FORM_CONNEXION = """
<h1>&#x1F512; Connexion</h1>
{% if erreur %}<p class="erreur">{{ erreur }}</p>{% endif %}
<form method="post" action="/connexion">
  <label>Utilisateur <input name="utilisateur" required autofocus autocomplete="username"></label>
  <label>Mot de passe <input type="password" name="mdp" required autocomplete="current-password"></label>
  <button type="submit">Se connecter</button>
</form>
<p class="info">Un compte visiteur permet de consulter le classement et les soirées.
   Un compte admin permet en plus d'ajouter et de modifier soirées et joueurs.</p>
"""

MESSAGES_CONNEXION = {
    "droits": "Connexion avec un compte admin requise pour cette action.",
    "mdp": "Utilisateur ou mot de passe incorrect.",
}

@app.route("/connexion", methods=["GET", "POST"])
def connexion():
    if request.method == "POST":
        nom = request.form.get("utilisateur", "").strip()
        mdp = request.form.get("mdp", "")
        with closing(db()) as c:
            ct = c.execute("SELECT nom, mdp, role FROM comptes WHERE nom = ? COLLATE NOCASE",
                           (nom,)).fetchone()
        if ct and check_password_hash(ct["mdp"], mdp):
            session["role"] = ct["role"]
            session["nom"] = ct["nom"]
            session.permanent = True
            return redirect("/")
        return redirect("/connexion?erreur=mdp")
    erreur = MESSAGES_CONNEXION.get(request.args.get("erreur", ""))
    return page("Connexion", FORM_CONNEXION, erreur=erreur)

@app.route("/deconnexion")
def deconnexion():
    session.clear()
    return redirect("/")

FORM_COMPTES = """
<h1>&#x2699; Comptes</h1>
{% if erreur %}<p class="erreur">{{ erreur }}</p>{% endif %}
{% if ok %}<p class="gains">{{ ok }}</p>{% endif %}

<form method="post" action="/parametres">
  <label>Nouveau compte <input name="nom" required placeholder="Prénom ou pseudo"></label>
  <label>Mot de passe <input type="password" name="mdp" required minlength="4"></label>
  <label>Rôle
    <select name="role">
      <option value="visiteur">Visiteur (lecture seule)</option>
      <option value="admin">Admin (lecture + écriture)</option>
    </select>
  </label>
  <button type="submit" name="action" value="ajouter">Ajouter le compte</button>
</form>

<h2>Comptes existants ({{ comptes|length }})</h2>
<table>
{% for ct in comptes %}
<tr>
  <td>{{ ct['nom'] }}
      <span class="badge {{ 'b-admin' if ct['role'] == 'admin' else 'b-vis' }}">{{ ct['role'] }}</span></td>
  <td class="act">
    <form class="mini" method="post" action="/parametres">
      <input type="hidden" name="action" value="mdp">
      <input type="hidden" name="cid" value="{{ ct['id'] }}">
      <input type="password" name="mdp" placeholder="Nouveau mdp" required minlength="4">
      <button type="submit" class="secondaire" title="Changer le mot de passe">&#x1F511;</button>
    </form>
  </td>
  <td class="act">
    <form class="mini" method="post" action="/parametres">
      <input type="hidden" name="action" value="role">
      <input type="hidden" name="cid" value="{{ ct['id'] }}">
      <button type="submit" class="secondaire"
              title="{{ 'Rétrograder en visiteur' if ct['role'] == 'admin' else 'Promouvoir en admin' }}">
        {{ 'Repasser visiteur' if ct['role'] == 'admin' else 'Promouvoir admin' }}
      </button>
    </form>
  </td>
  <td class="act">
    <form class="mini" method="post" action="/parametres"
          onsubmit="return confirm('Supprimer le compte {{ ct['nom'] }} ?')">
      <input type="hidden" name="action" value="supprimer">
      <input type="hidden" name="cid" value="{{ ct['id'] }}">
      <button type="submit" class="rouge" title="Supprimer ce compte">&#x1F5D1;</button>
    </form>
  </td>
</tr>
{% else %}
<tr><td>Aucun compte pour l'instant</td></tr>
{% endfor %}
</table>
<p class="info">Visiteur = consultation seule ; admin = gestion des soirées et des joueurs.
   Il faut toujours garder au moins un compte admin. Minimum 4 caractères pour les mots de passe.</p>
"""

MESSAGES_COMPTES = {
    "vide": "Le nom et le mot de passe ne peuvent pas être vides.",
    "court": "Le mot de passe doit faire au moins 4 caractères.",
    "doublon": "Un compte porte déjà ce nom.",
    "inconnu": "Compte introuvable.",
    "dernier_admin": "Impossible : il faut garder au moins un compte admin.",
}

@app.route("/parametres", methods=["GET", "POST"])
@admin_requis
def parametres_mdp():
    erreur = ok = None
    if request.method == "POST":
        action = request.form.get("action", "")
        with closing(db()) as c, c:
            nb_admins = c.execute("SELECT COUNT(*) FROM comptes WHERE role='admin'").fetchone()[0]
            if action == "ajouter":
                nom = request.form.get("nom", "").strip()
                mdp = request.form.get("mdp", "")
                role = request.form.get("role", "visiteur")
                if role not in ("visiteur", "admin"):
                    role = "visiteur"
                if not nom or not mdp:
                    erreur = MESSAGES_COMPTES["vide"]
                elif len(mdp) < 4:
                    erreur = MESSAGES_COMPTES["court"]
                elif c.execute("SELECT 1 FROM comptes WHERE nom = ? COLLATE NOCASE", (nom,)).fetchone():
                    erreur = MESSAGES_COMPTES["doublon"]
                else:
                    c.execute("INSERT INTO comptes (nom, mdp, role) VALUES (?, ?, ?)",
                              (nom, generate_password_hash(mdp, method=_HACHAGE), role))
                    ok = f"Compte « {nom} » créé ({role})."
            else:
                cid = request.form.get("cid", "")
                ct = c.execute("SELECT * FROM comptes WHERE id=?", (cid,)).fetchone() \
                    if cid.isdigit() else None
                if ct is None:
                    erreur = MESSAGES_COMPTES["inconnu"]
                elif action == "mdp":
                    mdp = request.form.get("mdp", "")
                    if len(mdp) < 4:
                        erreur = MESSAGES_COMPTES["court"]
                    else:
                        c.execute("UPDATE comptes SET mdp=? WHERE id=?",
                                  (generate_password_hash(mdp, method=_HACHAGE), ct["id"]))
                        ok = f"Mot de passe de « {ct['nom']} » modifié."
                elif action == "role":
                    if ct["role"] == "admin" and nb_admins <= 1:
                        erreur = MESSAGES_COMPTES["dernier_admin"]
                    else:
                        nouveau = "visiteur" if ct["role"] == "admin" else "admin"
                        c.execute("UPDATE comptes SET role=? WHERE id=?", (nouveau, ct["id"]))
                        ok = f"« {ct['nom']} » est maintenant {nouveau}."
                elif action == "supprimer":
                    if ct["role"] == "admin" and nb_admins <= 1:
                        erreur = MESSAGES_COMPTES["dernier_admin"]
                    else:
                        c.execute("DELETE FROM comptes WHERE id=?", (ct["id"],))
                        ok = f"Compte « {ct['nom']} » supprimé."
    with closing(db()) as c:
        comptes = c.execute("SELECT * FROM comptes ORDER BY (role = 'admin') DESC,"
                            " nom COLLATE NOCASE").fetchall()
    return page("Comptes", FORM_COMPTES, comptes=comptes, erreur=erreur, ok=ok)

# ---------- Page : joueurs (ajouter / renommer / supprimer) ----------

FORM_JOUEUR = """
<h1>&#x1F464; Joueurs</h1>
{% if erreur %}<p class="erreur">{{ erreur }}</p>{% endif %}
{% if admin %}
<form method="post" action="/joueur">
  <label>Nouveau joueur <input name="nom" required placeholder="Prénom ou pseudo"></label>
  <button type="submit">Ajouter</button>
</form>
{% else %}
<p class="info">Connectez-vous en admin pour ajouter, renommer ou supprimer des joueurs.</p>
{% endif %}

<h2>Joueurs existants ({{ joueurs|length }})</h2>
<table>
{% for j in joueurs %}
<tr>
  <td>
    {% if admin %}
    <form class="mini" method="post" action="/joueur/{{ j['id'] }}/renommer">
      <input name="nom" value="{{ j['nom'] }}" required>
      <button type="submit">Renommer</button>
    </form>
    {% else %}{{ j['nom'] }}{% endif %}
  </td>
  {% if admin %}
  <td class="act">
    <form class="mini" method="post" action="/joueur/{{ j['id'] }}/supprimer"
          onsubmit="return confirm('Supprimer ce joueur ?')">
      <button type="submit" class="rouge" title="Supprimer ce joueur">&#x1F5D1;</button>
    </form>
  </td>
  {% endif %}
</tr>
{% else %}
<tr><td>Aucun joueur pour l'instant</td></tr>
{% endfor %}
</table>
<p class="info">La suppression est refusée si le joueur a déjà des résultats enregistrés.</p>
"""

# Messages d'erreur identifiés par un code : l'adresse ne transporte jamais de texte libre
MESSAGES_JOUEUR = {
    "vide": "Le nom ne peut pas être vide.",
    "doublon": "Un joueur porte déjà ce nom.",
    "utilise": "Suppression impossible : ce joueur a des résultats enregistrés.",
}

def _nom_deja_pris(c, nom, sauf_id=None):
    """Doublon sans tenir compte des majuscules (Marc = marc)."""
    return c.execute("SELECT 1 FROM joueurs WHERE nom = ? COLLATE NOCASE AND id IS NOT ?",
                     (nom, sauf_id)).fetchone() is not None

@app.route("/joueur", methods=["GET", "POST"])
def ajouter_joueur():
    if request.method == "POST":
        if role_courant() != "admin":
            return redirect("/connexion?erreur=droits")
        nom = request.form.get("nom", "").strip()
        if not nom:
            return redirect("/joueur?erreur=vide")
        with closing(db()) as c, c:
            if _nom_deja_pris(c, nom):
                return redirect("/joueur?erreur=doublon")
            c.execute("INSERT INTO joueurs (nom) VALUES (?)", (nom,))
        return redirect("/joueur")
    with closing(db()) as c:
        joueurs = c.execute("SELECT id, nom FROM joueurs ORDER BY nom COLLATE NOCASE").fetchall()
    erreur = MESSAGES_JOUEUR.get(request.args.get("erreur", ""))
    return page("Joueurs", FORM_JOUEUR, joueurs=joueurs, erreur=erreur,
                admin=role_courant() == "admin")

@app.route("/joueur/<int:jid>/renommer", methods=["POST"])
@admin_requis
def renommer_joueur(jid):
    nom = request.form.get("nom", "").strip()
    if not nom:
        return redirect("/joueur?erreur=vide")
    with closing(db()) as c, c:
        if _nom_deja_pris(c, nom, sauf_id=jid):
            return redirect("/joueur?erreur=doublon")
        c.execute("UPDATE joueurs SET nom=? WHERE id=?", (nom, jid))
    return redirect("/joueur")

@app.route("/joueur/<int:jid>/supprimer", methods=["POST"])
@admin_requis
def supprimer_joueur(jid):
    with closing(db()) as c, c:
        nb = c.execute("SELECT COUNT(*) FROM resultats WHERE joueur_id=?", (jid,)).fetchone()[0]
        if nb:
            return redirect("/joueur?erreur=utilise")
        c.execute("DELETE FROM joueurs WHERE id=?", (jid,))
    return redirect("/joueur")

if __name__ == "__main__":
    # Accessible depuis le réseau local UNIQUEMENT (ne pas ouvrir sur la box)
    # Port 5055 : le port 5000 est réservé à l'interface DSM sur Synology
    app.run(host="0.0.0.0", port=5055, debug=False)
