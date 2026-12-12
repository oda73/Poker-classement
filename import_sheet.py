# -*- coding: utf-8 -*-
"""Importe l'historique du tableur Google Sheets « Parties » dans la base poker.db.

Les données (onglets Parties, Joueurs, Soirées) ont été exportées dans
donnees/import.json. Le script est idempotent : les soirées déjà présentes
(même date) ne sont jamais modifiées, il ne complète que ce qui manque.

Usage : python import_sheet.py [donnees/import.json] [poker.db]
"""
import json
import sqlite3
import sys
from contextlib import closing

SCHEMA = """
CREATE TABLE IF NOT EXISTS joueurs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nom TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS resultats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    jour TEXT NOT NULL,
    joueur_id INTEGER NOT NULL REFERENCES joueurs(id),
    points INTEGER NOT NULL,
    kills INTEGER NOT NULL DEFAULT 0,
    recaves INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS soirees (
    jour TEXT PRIMARY KEY,
    lieu TEXT DEFAULT '',
    nb_joueurs INTEGER DEFAULT 0,
    gain1 INTEGER,
    gain2 INTEGER,
    gain3 INTEGER,
    faits TEXT DEFAULT ''
);
"""

def importer(chemin_donnees="donnees/import.json", chemin_db="poker.db"):
    with open(chemin_donnees, encoding="utf-8") as f:
        donnees = json.load(f)
    par_jour = {}
    for r in donnees["resultats"]:
        par_jour.setdefault(r["jour"], []).append(r)

    with closing(sqlite3.connect(chemin_db)) as c, c:
        c.executescript(SCHEMA)
        for j in donnees["joueurs"]:
            c.execute("INSERT OR IGNORE INTO joueurs (nom) VALUES (?)", (j["nom"],))
        ids = {row[0]: row[1] for row in c.execute("SELECT nom, id FROM joueurs")}
        existants = {row[0] for row in c.execute("SELECT jour FROM soirees")}

        nb = 0
        for s in donnees["soirees"]:
            if s["jour"] in existants:
                continue
            c.execute("INSERT INTO soirees (jour, lieu, nb_joueurs, gain1, gain2, gain3, faits) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (s["jour"], s["lieu"], s["nb_joueurs"],
                       s["gain1"], s["gain2"], s["gain3"], s["faits"]))
            for r in par_jour.get(s["jour"], []):
                c.execute("INSERT INTO resultats (jour, joueur_id, points, kills, recaves) "
                          "VALUES (?,?,?,?,?)",
                          (s["jour"], ids[r["joueur"]], r["points"], r["kills"], r["recaves"]))
            nb += 1
    print(f"{nb} soirée(s) importée(s) depuis {chemin_donnees}")

if __name__ == "__main__":
    importer(*sys.argv[1:3])
