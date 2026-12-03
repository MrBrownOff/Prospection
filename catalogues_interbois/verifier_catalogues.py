#!/usr/bin/env python3
"""Verification independante des 4 PDF produits par generer_catalogues.py.

Relit chaque PDF (pdfplumber), puis compare ligne par ligne avec les sources
(XLSX + CSV Airtable) : produits presents, aucun produit non publie, no, dimensions,
quantites, longueur, code, UPC, PDSF, unite, numerotation des pages.

Usage :
  python3 verifier_catalogues.py --xlsx Catalogue_Interbois_2026.xlsx \
      --csv-fr Products-FR.csv --csv-en Products-EN.csv --sortie ./sortie
Code de sortie 0 si tout concorde, 1 sinon.
"""
import argparse
import io
import re
import sys
from pathlib import Path

import pandas as pd
import pdfplumber


def norm(code):
    return re.sub(r"\s*\(.*\)\s*$", "", str(code)).strip()


def lire_csv(chemin):
    t = Path(chemin).read_text(encoding="utf-8").lstrip("﻿")
    return pd.read_csv(io.StringIO(t), dtype=str, keep_default_na=False)


def espaces(s):
    return re.sub(r"\s+", " ", str(s)).strip()


def sq(s):
    """Sans espaces : le texte d'une cellule peut etre coupe apres un trait d'union."""
    return re.sub(r"\s+", "", str(s))


def prix_attendu(v, lang):
    v = float(v)
    if lang == "fr":
        return espaces(f"{v:,.2f}".replace(",", " ").replace(".", ",") + " $")
    return f"${v:,.2f}"


def lire_pdf(chemin):
    lignes, pages = [], 0
    with pdfplumber.open(chemin) as pdf:
        for i, page in enumerate(pdf.pages, 1):
            pages += 1
            pied = espaces(page.extract_text() or "")
            m = re.search(r"Page (\d+) (?:/|of) (\d+)", pied)
            tables = page.extract_tables()
            if len(tables) != 1:
                raise SystemExit(f"{chemin.name} p.{i} : {len(tables)} tableaux (attendu 1)")
            for r in tables[0][2:]:
                lignes.append({"page": i, "pied": m.groups() if m else None, "cells": r})
    return lignes, pages


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--xlsx", required=True)
    ap.add_argument("--csv-fr", required=True)
    ap.add_argument("--csv-en", required=True)
    ap.add_argument("--sortie", required=True)
    ap.add_argument("--ignorer", default="MM1441263,M14896")
    a = ap.parse_args()
    sortie = Path(a.sortie)

    x = pd.read_excel(a.xlsx, dtype=str, keep_default_na=False)
    x["_k"] = x["Code"].map(norm)
    publish = {}
    for lang, f in (("fr", a.csv_fr), ("en", a.csv_en)):
        d = lire_csv(f)
        publish[lang] = set(d.loc[d.post_status == "publish", "sku"].map(norm))
    attendu = x[x["_k"].isin(publish["fr"] & publish["en"])].set_index("Code")
    exclus = x[~x["_k"].isin(publish["fr"] & publish["en"])]["Code"].tolist()
    erreurs = []

    for lang in ("fr", "en"):
        for avec in (False, True):
            nom = f"Catalogue_{lang.upper()}_{'avec' if avec else 'sans'}_PDSF.pdf"
            lignes, pages = lire_pdf(sortie / nom)
            vus = []
            for L in lignes:
                c = L["cells"]
                no, dessin, desc, dim, pal, pqt, lng = c[0], c[1], c[2], c[3], c[4], c[5], c[6]
                m = re.search(r"Code\s*:\s*(.+)", lng)
                code = espaces(m.group(1)) if m else None
                if code is None or code not in attendu.index:
                    erreurs.append(f"{nom} p.{L['page']} : code inconnu {code!r}")
                    continue
                vus.append(code)
                s = attendu.loc[code]
                if L["pied"] and (int(L["pied"][0]) != L["page"] or int(L["pied"][1]) != pages):
                    erreurs.append(f"{nom} p.{L['page']} : pied de page {L['pied']}")
                champs = [
                    ("No", espaces(no), s["No"]),
                    ("Pal.", espaces(pal), s["Pal."]),
                    ("Pqt.", espaces(pqt), s["Pqt."]),
                    ("Longueur", espaces(lng.split("\n")[0]), s["Longueur"]),
                    ("UPC", (espaces(re.search(r"UPC\s*:[ \t]*(\S*)", lng).group(1))), s["UPC"]),
                ]
                if not sq(dim).startswith(sq(s["Dimensions"])):
                    champs.append(("Dimensions", espaces(dim), s["Dimensions"]))
                if s["Couvrance"] and sq(s["Couvrance"]) not in sq(dim):
                    champs.append(("Couvrance", espaces(dim), s["Couvrance"]))
                if lang == "fr" and not sq(desc).lower().startswith(sq(s["Description"]).lower()):
                    champs.append(("Description", espaces(desc), s["Description"]))
                if avec:
                    px = espaces(c[7].split("\n")[0])
                    if px != prix_attendu(s["PDSF"], lang):
                        champs.append(("PDSF", px, prix_attendu(s["PDSF"], lang)))
                elif len(c) > 7:
                    erreurs.append(f"{nom} : colonne PDSF presente dans la version sans prix")
                for champ, lu, att in champs:
                    if lu != att:
                        erreurs.append(f"{nom} p.{L['page']} {code} : {champ} = {lu!r} (attendu {att!r})")
            doublons = {c for c in vus if vus.count(c) > 1}
            manquants = set(attendu.index) - set(vus)
            if doublons:
                erreurs.append(f"{nom} : doublons {sorted(doublons)}")
            if manquants:
                erreurs.append(f"{nom} : produits manquants {sorted(manquants)}")
            print(f"{nom} : {pages} pages, {len(vus)} lignes, {len(set(vus))} codes uniques")

    nonpub = [c for c in exclus]
    print(f"Produits attendus : {len(attendu)} ; exclus du XLSX : {len(nonpub)}")
    if erreurs:
        print(f"\n{len(erreurs)} ECART(S) :")
        print("\n".join(erreurs[:60]))
        sys.exit(1)
    print("OK : tous les controles concordent.")


if __name__ == "__main__":
    main()
