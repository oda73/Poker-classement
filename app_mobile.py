# -*- coding: utf-8 -*-
"""Classement de poker — variante mobile first (code « Claude IA » corrigé).

ATTENTION : variante expérimentale volontairement simplifiée. Elle ne gère ni
rangs, ni gains, ni kills/recaves, ni table soirees. Ne pas l'utiliser sur la
base de production du club : les points y seraient saisis à la main et
fausseraient le classement officiel (app.py).
"""
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date

from flask import Flask, request, redirect, render_template_string, abort

DB = "poker.db"
app = Flask(__name__)

# ---------- Base de données ----------

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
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
        """)

# Créée au chargement du module (et pas seulement dans __main__),
# pour que ça marche aussi avec gunicorn / flask run.
init_db()

# ---------- Filtres Jinja ----------

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]

@app.template_filter("datefr")
def datefr(iso):
    try:
        d = date.fromisoformat(iso)
        return "%s %d %s %d" % (JOURS[d.weekday()], d.day, MOIS[d.month - 1], d.year)
    except (TypeError, ValueError):
        return iso

@app.template_filter("initiale")
def initiale(nom):
    return (nom or "?").strip()[:1].upper()

@app.template_filter("teinte")
def teinte(nom):
    """Teinte (0-359) stable dérivée du nom, pour colorer l'avatar."""
    return sum(ord(ch) * (i + 1) for i, ch in enumerate(nom or "")) % 360

# ---------- Gabarit commun ----------

ONGLETS = [
    ("/",        "🏆", "Classement", "classement"),
    ("/soirees", "📅", "Soirées",    "soirees"),
    ("/soiree",  "➕", "Soirée",     "soiree"),
    ("/joueur",  "👤", "Joueurs",    "joueur"),
]

MESSAGES_OK = {"joueur": "Joueur ajouté", "soiree": "Soirée enregistrée"}
MESSAGES_ERR = {
    "joueur_doublon": "Ce joueur existe déjà.",
    "joueur_nom": "Le nom ne peut pas être vide.",
    "points": "Les points doivent être un nombre entier (ex. 120 ou -50).",
    "jour": "Date invalide.",
    "joueur_inconnu": "Joueur inconnu.",
}

HEAD = """
<!doctype html>
<html lang="fr"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#5b5bf0" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0d1017" media="(prefers-color-scheme: dark)">
<title>{{ titre }}</title>
<style>
 :root{
  --bg:#f3f5fb; --carte:#ffffff; --texte:#131a2c; --doux:#6a7287; --bord:#e3e7f1;
  --accent:#5b5bf0; --accent2:#8b5cf6; --ok:#12a05c; --neg:#e5484d;
  --or:#f5b301; --argent:#9aa4b5; --bronze:#c47a3a;
  --ombre:0 1px 2px rgba(16,24,40,.05),0 10px 28px rgba(16,24,40,.07);
  color-scheme:light dark;
 }
 @media (prefers-color-scheme:dark){
  :root{--bg:#0d1017; --carte:#171b26; --texte:#eef1f8; --doux:#98a1b6; --bord:#272d3d; --ombre:none}
 }
 *{box-sizing:border-box}
 html{-webkit-text-size-adjust:100%}
 body{margin:0;background:var(--bg);color:var(--texte);
  font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
  line-height:1.4;padding-bottom:calc(84px + env(safe-area-inset-bottom,0px))}
 .wrap{max-width:560px;margin:0 auto;padding:0 16px}

 /* Barre du haut */
 .top{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#fff;
  padding:calc(14px + env(safe-area-inset-top,0px)) 0 54px}
 .top .wrap{display:flex;align-items:center;gap:10px}
 .logo{font-size:1.6rem;line-height:1}
 .brand{font-weight:700;letter-spacing:.2px;font-size:1.05rem}
 .brand small{display:block;font-weight:500;opacity:.8;font-size:.78rem}
 main{margin-top:-38px}
 h1{font-size:1.35rem;margin:0 0 14px;color:#fff;font-weight:700}
 h2{font-size:.82rem;text-transform:uppercase;letter-spacing:.08em;color:var(--doux);margin:26px 2px 10px}

 /* Cartes */
 .carte{background:var(--carte);border:1px solid var(--bord);border-radius:18px;box-shadow:var(--ombre)}
 .pad{padding:16px}
 .liste{list-style:none;margin:0;padding:0;display:grid;gap:10px}

 /* Stats */
 .stats{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:6px}
 .stat{padding:14px 16px}
 .stat b{display:block;font-size:1.6rem;line-height:1.1}
 .stat span{color:var(--doux);font-size:.82rem}

 /* Classement */
 .rang{display:flex;align-items:center;gap:12px;padding:12px 14px}
 .badge{width:34px;text-align:center;font-weight:700;color:var(--doux);font-size:1.05rem}
 .rang-1{border-color:#e3b64a;background:linear-gradient(90deg,rgba(245,179,1,.14),var(--carte))}
 .rang-2{border-color:#b9c0cc}
 .rang-3{border-color:#d49a66}
 .badge.medaille{font-size:1.5rem}
 .avatar{flex:none;width:40px;height:40px;border-radius:50%;display:grid;place-items:center;
  color:#fff;font-weight:700;background:hsl(var(--h),62%,48%)}
 .avatar.petit{width:32px;height:32px;font-size:.85rem}
 .info{flex:1;min-width:0}
 .info strong{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 .info small{color:var(--doux)}
 .barre{height:6px;border-radius:99px;background:var(--bord);margin-top:7px;overflow:hidden}
 .barre span{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,var(--accent),var(--accent2))}
 .pts{font-weight:800;font-size:1.25rem;text-align:right;font-variant-numeric:tabular-nums}
 .pts small{display:block;font-weight:500;font-size:.7rem;color:var(--doux)}
 .neg{color:var(--neg)} .pos{color:var(--ok)}

 /* Soirées */
 .soiree-tete{display:flex;justify-content:space-between;align-items:baseline;padding:14px 16px 6px}
 .soiree-tete strong{text-transform:capitalize}
 .soiree-tete small{color:var(--doux)}
 .ligne{display:flex;align-items:center;gap:12px;padding:10px 16px;border-top:1px solid var(--bord)}
 .soiree-tete + .ligne{border-top:0}
 .ligne .n{width:22px;color:var(--doux);font-weight:600;text-align:center}
 .ligne .nom{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 .ligne .v{font-weight:700;font-variant-numeric:tabular-nums}
 .ligne.gagnant{background:rgba(245,179,1,.12)}

 /* Formulaires */
 form.carte{padding:18px;display:grid;gap:14px}
 label{display:grid;gap:6px;font-size:.85rem;font-weight:600;color:var(--doux)}
 input,select{font:inherit;font-size:1rem;color:var(--texte);background:var(--bg);
  border:1.5px solid var(--bord);border-radius:12px;padding:12px 14px;width:100%;
  outline:none;transition:border-color .15s,box-shadow .15s}
 input:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 4px rgba(91,91,240,.22)}
 button{font:inherit;font-weight:700;color:#fff;border:0;border-radius:12px;padding:13px 16px;cursor:pointer;
  background:linear-gradient(135deg,var(--accent),var(--accent2));
  box-shadow:0 6px 16px rgba(91,91,240,.38);transition:transform .1s}
 button:active{transform:scale(.98)}
 .chips{display:flex;flex-wrap:wrap;gap:8px}
 .chip{display:flex;align-items:center;gap:8px;padding:6px 14px 6px 6px;border-radius:99px;
  background:var(--carte);border:1px solid var(--bord);font-weight:600}
 .vide{padding:26px 16px;text-align:center;color:var(--doux)}
 .vide a{color:var(--accent);font-weight:700}

 /* Messages de confirmation / d'erreur */
 .flash{margin:0 0 14px;padding:12px 16px;border-radius:14px;font-weight:600;pointer-events:none;
  background:rgba(18,160,92,.14);color:var(--ok);
  border:1px solid rgba(18,160,92,.4);animation:fondu 4s forwards}
 .flash.err{background:rgba(229,72,77,.12);color:var(--neg);border-color:rgba(229,72,77,.45);
  animation:none;pointer-events:auto}
 @keyframes fondu{0%,80%{opacity:1}100%{opacity:0;height:0;padding:0;margin:0;border-width:0}}

 /* Barre d'onglets */
 .tabs{position:fixed;left:0;right:0;bottom:0;z-index:10;
  background:rgba(23,27,38,.88);
  -webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px);
  border-top:1px solid var(--bord);padding-bottom:env(safe-area-inset-bottom,0px)}
 .tabs .wrap{display:grid;grid-template-columns:repeat(4,1fr);padding:0 8px}
 .tabs a{display:grid;justify-items:center;gap:2px;padding:9px 4px 8px;text-decoration:none;
  color:var(--doux);font-size:.72rem;font-weight:600;border-radius:12px}
 .tabs a span{font-size:1.35rem;line-height:1.1;filter:grayscale(1);opacity:.7}
 .tabs a.actif{color:var(--accent)}
 .tabs a.actif span{filter:none;opacity:1}
</style>
</head>
<body>

<header class="top"><div class="wrap">
  <div class="logo">♠️</div>
  <div class="brand">Poker Club<small>Classement de la saison</small></div>
</div></header>

<main class="wrap">
{% if erreur %}<div class="flash err" role="alert">✗ {{ erreur }}</div>{% endif %}
{% if message %}<div class="flash" role="status">✓ {{ message }}</div>{% endif %}
"""

TAIL = """
</main>

<nav class="tabs" aria-label="Navigation"><div class="wrap">
{% for url, icone, libelle, cle in onglets %}
  <a href="{{ url }}" class="{{ 'actif' if cle == actif else '' }}"><span>{{ icone }}</span>{{ libelle }}</a>
{% endfor %}
</div></nav>

</body>
</html>
"""

def page(titre, actif, corps, **ctx):
    """Assemble en-tête, contenu et barre d'onglets (autoescape Jinja actif)."""
    message = MESSAGES_OK.get(request.args.get("ok"))
    erreur = MESSAGES_ERR.get(request.args.get("erreur"))
    return render_template_string(HEAD + corps + TAIL, titre=titre, actif=actif,
                                  onglets=ONGLETS, message=message, erreur=erreur, **ctx)

# ---------- Page : classement général ----------

CLASSEMENT = """
<h1>Classement</h1>

<div class="stats">
  <div class="carte stat"><b>{{ nb_joueurs }}</b><span>joueur{{ 's' if nb_joueurs > 1 else '' }}</span></div>
  <div class="carte stat"><b>{{ nb_soirees }}</b><span>soirée{{ 's' if nb_soirees > 1 else '' }} jouée{{ 's' if nb_soirees > 1 else '' }}</span></div>
</div>

<h2>Général</h2>
{% set medailles = ['🥇','🥈','🥉'] %}
{% if lignes %}
<ul class="liste">
{% for i, nom, pts, soirees, pct in lignes %}
  <li class="carte rang rang-{{ i if i <= 3 else 'n' }}">
    <span class="badge {{ 'medaille' if i <= 3 else '' }}">{{ medailles[i-1] if i <= 3 else i }}</span>
    <span class="avatar" style="--h:{{ nom|teinte }}">{{ nom|initiale }}</span>
    <div class="info">
      <strong>{{ nom }}</strong>
      <small>{{ soirees }} soirée{{ 's' if soirees > 1 else '' }}</small>
      <div class="barre"><span style="width:{{ pct }}%"></span></div>
    </div>
    <span class="pts {{ 'neg' if pts < 0 else '' }}">{{ pts }}<small>pts</small></span>
  </li>
{% endfor %}
</ul>
{% else %}
<div class="carte vide">Aucun résultat pour l'instant.<br><a href="/soiree">Enregistrer une première soirée</a></div>
{% endif %}
"""

@app.route("/")
def classement():
    with closing(db()) as c:
        rows = c.execute("""
            SELECT j.nom, SUM(r.points) AS pts, COUNT(*) AS soirees
            FROM resultats r JOIN joueurs j ON j.id = r.joueur_id
            GROUP BY r.joueur_id ORDER BY pts DESC
        """).fetchall()
        nb_joueurs = c.execute("SELECT COUNT(*) FROM joueurs").fetchone()[0]
        nb_soirees = c.execute("SELECT COUNT(DISTINCT jour) FROM resultats").fetchone()[0]
    maxi = max((r["pts"] or 0 for r in rows), default=0)
    lignes = [(i + 1, r["nom"], r["pts"] or 0, r["soirees"],
               round(max(r["pts"] or 0, 0) / maxi * 100) if maxi > 0 else 0)
              for i, r in enumerate(rows)]
    return page("Classement Poker", "classement", CLASSEMENT,
                lignes=lignes, nb_joueurs=nb_joueurs, nb_soirees=nb_soirees)

# ---------- Page : classements par soirée ----------

SOIREES = """
<h1>Soirées</h1>
{% for jour, lignes in soirees %}
<section class="carte" style="margin-bottom:12px;overflow:hidden">
  <div class="soiree-tete">
    <strong>{{ jour|datefr }}</strong>
    <small>{{ lignes|length }} joueur{{ 's' if lignes|length > 1 else '' }}</small>
  </div>
  {% for i, nom, pts in lignes %}
  <div class="ligne {{ 'gagnant' if i == 1 else '' }}">
    <span class="n">{{ '🏆' if i == 1 else i }}</span>
    <span class="avatar petit" style="--h:{{ nom|teinte }}">{{ nom|initiale }}</span>
    <span class="nom">{{ nom }}</span>
    <span class="v {{ 'neg' if pts < 0 else ('pos' if pts > 0 else '') }}">{{ '+' if pts > 0 else '' }}{{ pts }}</span>
  </div>
  {% endfor %}
</section>
{% else %}
<div class="carte vide">Aucune soirée enregistrée pour l'instant.<br><a href="/soiree">Ajouter une soirée</a></div>
{% endfor %}
"""

@app.route("/soirees")
def classements_par_soiree():
    with closing(db()) as c:
        rows = c.execute("""
            SELECT r.jour, j.nom, r.points
            FROM resultats r JOIN joueurs j ON j.id = r.joueur_id
            ORDER BY r.jour DESC, r.points DESC
        """).fetchall()
    par_jour = defaultdict(list)
    for r in rows:
        par_jour[r["jour"]].append((r["nom"], r["points"]))
    soirees = [(jour, [(i + 1, nom, pts) for i, (nom, pts) in enumerate(lignes)])
               for jour, lignes in sorted(par_jour.items(), reverse=True)]
    return page("Classement Poker — Soirées", "soirees", SOIREES, soirees=soirees)

# ---------- Page : ajouter une soirée ----------

FORM_SOIREE = """
<h1>Nouvelle soirée</h1>
{% if joueurs %}
<form class="carte" method="post" action="/soiree">
  <label>Date <input type="date" name="jour" value="{{ aujourdhui }}" required></label>
  <label>Joueur
    <select name="joueur_id">
      {% for j in joueurs %}<option value="{{ j['id'] }}">{{ j['nom'] }}</option>{% endfor %}
    </select>
  </label>
  <label>Points <input type="number" name="points" step="1" inputmode="numeric" placeholder="ex. 120 ou -50" required></label>
  <button type="submit">Enregistrer</button>
</form>
{% else %}
<div class="carte vide">Aucun joueur pour l'instant.<br><a href="/joueur">Ajoute d'abord un joueur</a></div>
{% endif %}
"""

@app.route("/soiree", methods=["GET", "POST"])
def ajouter_soiree():
    if request.method == "POST":
        jour = request.form.get("jour", "")
        try:
            jour = date.fromisoformat(jour).isoformat()
        except ValueError:
            return redirect("/soiree?erreur=jour")
        try:
            joueur_id = int(request.form["joueur_id"])
            points = int(request.form["points"])
        except (KeyError, ValueError):
            return redirect("/soiree?erreur=points")
        with closing(db()) as c, c:
            if c.execute("SELECT 1 FROM joueurs WHERE id=?", (joueur_id,)).fetchone() is None:
                return redirect("/soiree?erreur=joueur_inconnu")
            c.execute("INSERT INTO resultats (jour, joueur_id, points) VALUES (?,?,?)",
                      (jour, joueur_id, points))
        return redirect("/?ok=soiree")
    with closing(db()) as c:
        joueurs = c.execute("SELECT id, nom FROM joueurs ORDER BY nom COLLATE NOCASE").fetchall()
    return page("Ajouter une soirée", "soiree", FORM_SOIREE,
                joueurs=joueurs, aujourdhui=date.today().isoformat())

# ---------- Page : joueurs ----------

FORM_JOUEUR = """
<h1>Joueurs</h1>
<form class="carte" method="post" action="/joueur">
  <label>Nom du joueur <input name="nom" placeholder="ex. Camille" autocomplete="off" required></label>
  <button type="submit">Ajouter</button>
</form>

<h2>Joueurs existants ({{ joueurs|length }})</h2>
{% if joueurs %}
<div class="chips">
{% for j in joueurs %}
  <span class="chip"><span class="avatar petit" style="--h:{{ j['nom']|teinte }}">{{ j['nom']|initiale }}</span>{{ j['nom'] }}</span>
{% endfor %}
</div>
{% else %}
<div class="carte vide">Aucun joueur pour l'instant</div>
{% endif %}
"""

@app.route("/joueur", methods=["GET", "POST"])
def ajouter_joueur():
    if request.method == "POST":
        nom = request.form.get("nom", "").strip()
        if not nom:
            return redirect("/joueur?erreur=joueur_nom")
        with closing(db()) as c, c:
            if c.execute("SELECT 1 FROM joueurs WHERE nom=? COLLATE NOCASE", (nom,)).fetchone():
                return redirect("/joueur?erreur=joueur_doublon")
            c.execute("INSERT INTO joueurs (nom) VALUES (?)", (nom,))
        return redirect("/joueur?ok=joueur")
    with closing(db()) as c:
        joueurs = c.execute("SELECT id, nom FROM joueurs ORDER BY nom COLLATE NOCASE").fetchall()
    return page("Joueurs", "joueur", FORM_JOUEUR, joueurs=joueurs)

if __name__ == "__main__":
    # Accessible depuis le réseau local UNIQUEMENT (ne pas ouvrir sur la box)
    # Port 5055 : le port 5000 est réservé à l'interface DSM sur Synology
    app.run(host="0.0.0.0", port=5055, debug=False)
