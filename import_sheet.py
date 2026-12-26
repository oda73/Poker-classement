#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Importe l'historique du tableur Google Sheets « Parties » dans la base poker.db.

Les données (onglets Parties, Joueurs, Soirées) ont été exportées dans
donnees/import.json.

Par défaut la base est REMPLACÉE : joueurs, soirées et résultats existants
sont supprimés avant l'import (la base existante est considérée comme une
base de test). Avec --conserver, le script se contente de compléter la base
avec les soirées manquantes, sans rien modifier d'existant.

Usage : python import_sheet.py [donnees/import.json] [poker.db] [--conserver]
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
    recaves INTEGER NOT NULL DEFAULT 0,
    gain INTEGER,
    rang INTEGER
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

def _migrer(c):
    """Ajoute les colonnes manquantes sur une base créée avec un ancien schéma."""
    cols = {row[1] for row in c.execute("PRAGMA table_info(resultats)")}
    if "kills" not in cols:
        c.execute("ALTER TABLE resultats ADD COLUMN kills INTEGER NOT NULL DEFAULT 0")
    if "recaves" not in cols:
        c.execute("ALTER TABLE resultats ADD COLUMN recaves INTEGER NOT NULL DEFAULT 0")
    if "gain" not in cols:
        c.execute("ALTER TABLE resultats ADD COLUMN gain INTEGER")
    if "rang" not in cols:
        c.execute("ALTER TABLE resultats ADD COLUMN rang INTEGER")

def importer(chemin_donnees="donnees/import.json", chemin_db="poker.db", conserver=False):
    with open(chemin_donnees, encoding="utf-8") as f:
        donnees = json.load(f)
    par_jour = {}
    for r in donnees["resultats"]:
        par_jour.setdefault(r["jour"], []).append(r)

    with closing(sqlite3.connect(chemin_db)) as c, c:
        c.executescript(SCHEMA)
        _migrer(c)
        if conserver:
            existants = {row[0] for row in c.execute("SELECT jour FROM soirees")}
        else:
            c.execute("DELETE FROM resultats")
            c.execute("DELETE FROM soirees")
            c.execute("DELETE FROM joueurs")
            existants = set()

        for j in donnees["joueurs"]:
            c.execute("INSERT OR IGNORE INTO joueurs (nom) VALUES (?)", (j["nom"],))
        ids = {row[0]: row[1] for row in c.execute("SELECT nom, id FROM joueurs")}

        nb = 0
        jours_importes = []
        for s in donnees["soirees"]:
            if s["jour"] in existants:
                continue
            c.execute("INSERT INTO soirees (jour, lieu, nb_joueurs, gain1, gain2, gain3, faits) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (s["jour"], s["lieu"], s["nb_joueurs"],
                       s["gain1"], s["gain2"], s["gain3"], s["faits"]))
            for r in par_jour.get(s["jour"], []):
                c.execute("INSERT INTO resultats (jour, joueur_id, points, kills, recaves, gain) "
                          "VALUES (?,?,?,?,?,?)",
                          (s["jour"], ids[r["joueur"]], r["points"], r["kills"],
                           r["recaves"], r.get("gain")))
            nb += 1
            jours_importes.append(s["jour"])
        for jour in jours_importes:
            lignes = c.execute("SELECT id FROM resultats WHERE jour=? AND rang IS NULL "
                               "ORDER BY points + kills - recaves DESC, id", (jour,)).fetchall()
            for i, ligne in enumerate(lignes, 1):
                c.execute("UPDATE resultats SET rang=? WHERE id=?", (i, ligne[0]))
    mode = "complété" if conserver else "remplacée"
    print(f"Base {mode} : {nb} soirée(s) importée(s) depuis {chemin_donnees}")

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--conserver"]
    conserver = "--conserver" in sys.argv
    importer(*args[:2], conserver=conserver)
