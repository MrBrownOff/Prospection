#!/usr/bin/env python3
"""Generation des catalogues Interbois : FR / EN, avec et sans PDSF.

Sources :
  - Catalogue_Interbois_2026.xlsx : donnees techniques et PDSF (cle : colonne "Code").
  - Products-FR.csv / Products-EN.csv (export Airtable) : statut de publication
    (post_status), nom anglais, URL de l'image (thumbnail_url).

Regles :
  - Seuls les produits dont post_status = "publish" sont inclus.
  - Jointure Airtable <-> XLSX : sku = Code, en ignorant le texte entre
    parentheses a la fin du code, ex. "(4 pcs)", "(PQT 10)", "(10-Pack)".
  - Le script s'arrete avec un message clair si un produit "publish" n'a pas de
    ligne dans le XLSX (sauf codes listes dans --ignorer) ou si les listes FR et
    EN ne contiennent pas les memes produits.

Sorties (dans --sortie) :
  Catalogue_FR_sans_PDSF.pdf, Catalogue_FR_avec_PDSF.pdf,
  Catalogue_EN_sans_PDSF.pdf, Catalogue_EN_avec_PDSF.pdf, rapport_ecarts.txt

Usage :
  python3 generer_catalogues.py --xlsx Catalogue_Interbois_2026.xlsx \
      --csv-fr Products-FR.csv --csv-en Products-EN.csv --sortie ./sortie
"""
import argparse
import concurrent.futures as cf
import datetime
import difflib
import hashlib
import html
import io
import re
import sys
from collections import OrderedDict
from fractions import Fraction
from pathlib import Path

import pandas as pd
import requests
from PIL import Image

ICI = Path(__file__).resolve().parent
LOGO = ICI / "assets" / "logo_interbois.png"
LIGNES_PAR_PAGE = 12
TELEPHONE = "1 844 330-9345"

# --------------------------------------------------------------------------
# Tables de reference (FR -> EN)
# --------------------------------------------------------------------------
CAT_PARENT = {
    "Moulures et accessoires": 0,
    "Lambris, shiplap et motifs muraux": 1,
    "Fausses poutres": 1,
    "Revêtements de murs et plafonds": 1,
    "Composantes de portes et fenêtres": 2,
    "Composantes de planchers et d'escaliers": 3,
}
PARENT_TXT = {
    0: ("MOULURES ET ACCESSOIRES", "MOULDINGS AND ACCESSORIES"),
    1: ("REVÊTEMENTS DE MURS ET PLAFONDS", "WALL AND CEILING COVERINGS"),
    2: ("COMPOSANTES DE PORTES ET FENÊTRES", "DOOR AND WINDOW COMPONENTS"),
    3: ("COMPOSANTES DE PLANCHERS ET D'ESCALIERS", "FLOORING AND STAIR COMPONENTS"),
}
ESSENCE_BANNIERE = {
    "MDF": ("MDF", "MDF"),
    "Pin sélect": ("Pin sélect", "Select Pine"),
    "Pin jointé": ("Pin jointé", "Finger-jointed Pine"),
    "Chêne rouge": ("Chêne rouge", "Red Oak"),
    "Érable": ("Érable", "Maple"),
    "PVC": ("PVC", "PVC"),
    "Pin noueux": ("Pin noueux", "Knotty Pine"),
    "Peuplier": ("Peuplier", "Poplar"),
}
FINITION_BANNIERE = {
    "Apprêt blanc": ("avec apprêt blanc", "with white primer"),
    "Naturel": ("Naturel", "Natural"),
    "Blanc": ("Blanc", "White"),
    "Prêt à teindre ou vernir": ("prêt à teindre ou vernir", "ready to stain or varnish"),
}
POINT_COULEUR = {
    "MDF": "#8e1a1d", "Pin jointé": "#086623", "Pin sélect": "#ddbd56",
    "Chêne rouge": "#f37a21", "Érable": "#f37a21", "Peuplier": "#f37a21",
    "PVC": "#0282c0", "Pin noueux": "#b5842a",
}
# Libelles EN des lignes en italique (essence / finition) sous la description
ESSENCE_EN = {
    "MDF": "MDF", "MDF noir": "Black MDF", "Pin noueux": "Knotty Pine",
    "Chêne rouge": "Red Oak", "Érable": "Maple", "Pin sélect": "Select Pine",
    "Pin jointé": "Finger-jointed Pine", "PVC": "PVC", "Peuplier": "Poplar",
    "Contreplaqué de merisier": "Birch Plywood",
}
FINITION_EN = {
    "Apprêt blanc": "White Primer", "Blanc inox": "Stainless White",
    "Cuivre": "Copper", "Prêt à teindre ou vernir": "Ready to Stain or Varnish",
    "Fini chêne blanc": "White Oak Finish", "Fini Teck": "Teak Finish",
    "Fini blanc": "White Finish", "Fini Noyer": "Walnut Finish",
    "Placage de chêne blanc": "White Oak Veneer", "Naturel": "Natural", "Blanc": "White",
}

TEXTES = {
    "fr": {
        "no": "NO", "dessin": "DESSIN", "desc": "DESCRIPTION", "dim": "DIMENSIONS",
        "qte": "QTÉ MCX", "pal": "PAL", "pqt": "PQT", "long": "LONGUEUR", "prix": "*PDSF", "esc": "ESCOMPTE<br>{p} %",
        "code": "Code :", "upc": "UPC :", "unite": "/ch", "unite_kit": "/kit",
        "unite_pl": "/p.l.",
        "note": "*Prix de détail suggéré par le fournisseur (le détaillant peut vendre à un prix différent).",
        "page": "Page {i} / {n}", "lang": "fr",
    },
    "en": {
        "no": "NO", "dessin": "DRAWING", "desc": "DESCRIPTION", "dim": "DIMENSIONS",
        "qte": "PACKAGING QTY", "pal": "SKID", "pqt": "PKG", "long": "LENGTH", "prix": "*MSRP", "esc": "{p}%<br>DISCOUNT",
        "code": "Code:", "upc": "UPC:", "unite": "/ea", "unite_kit": "/kit",
        "unite_pl": "/lf",
        "note": "*Manufacturer's suggested retail price (retailer may sell at a different price).",
        "page": "Page {i} of {n}", "lang": "en",
    },
}

# --------------------------------------------------------------------------
# Utilitaires
# --------------------------------------------------------------------------
def norm(code: str) -> str:
    """Retire le texte entre parentheses a la fin d'un code."""
    return re.sub(r"\s*\(.*\)\s*$", "", str(code)).strip()


def lire_csv(chemin) -> pd.DataFrame:
    texte = Path(chemin).read_text(encoding="utf-8").lstrip("﻿")  # BOM (parfois double)
    return pd.read_csv(io.StringIO(texte), dtype=str, keep_default_na=False)


def fraction_pouces(txt: str) -> float:
    txt = txt.replace(",", ".").strip().strip('"')
    total = Fraction(0)
    for morceau in txt.split("-"):
        morceau = morceau.strip()
        if morceau:
            total += Fraction(morceau)
    return float(total)


def dims_numeriques(dim: str):
    """(epaisseur, largeur) en pouces pour le tri ; (0, 0) si illisible."""
    def premier(t):
        m = re.findall(r"\d+(?:[.,]\d+)?(?:-\d+/\d+|/\d+)?", t)
        try:
            return fraction_pouces(m[0]) if m else 0.0
        except (ValueError, ZeroDivisionError):
            return 0.0
    parts = [p.strip() for p in str(dim).split(" x ")]
    return (premier(parts[0]), premier(parts[-1]) if len(parts) > 1 else 0.0)


def prix_txt(valeur: float, lang: str) -> str:
    if lang == "fr":
        s = f"{valeur:,.2f}".replace(",", " ").replace(".", ",")
        return f"{s} $"
    return f"${valeur:,.2f}"


def prix_escompte(valeur: str, pct: int) -> float:
    """PDSF apres escompte, arrondi au cent (demi vers le haut), calcul decimal exact."""
    from decimal import Decimal, ROUND_HALF_UP
    net = Decimal(str(valeur)) * (Decimal(100) - Decimal(pct)) / Decimal(100)
    return float(net.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def upc_txt(v: str) -> str:
    """UPC complete a 12 chiffres (zeros de tete) ; vide si absent."""
    v = str(v).strip()
    return v.zfill(12) if v.isdigit() else v


def ecrire_excel(sections, chemin, pct):
    """Excel FR : une ligne par produit, dans l'ordre du PDF (sections, puis lignes)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "Catalogue"
    entetes = ["Section", "Catégorie", "No", "Description", "Essence", "Finition", "Dimensions", "Longueur",
               "Couvrance", "Code", "UPC", "Pal.", "Pqt.", "Unité", "PDSF", f"Escompte {pct} %"]
    ws.append(entetes)
    t = TEXTES["fr"]
    for s, lignes in sections:
        section = " / ".join(s["fr"])
        for r in lignes:
            pdsf = float(r["PDSF"])
            ws.append([section, r["Catégorie"], r["No"], r["_desc"], r["Essence"], r["Finition"],
                       r["Dimensions"], r["Longueur"], r["Couvrance"], r["Code"], upc_txt(r["UPC"]),
                       r["Pal."], r["Pqt."], unite_txt(r, t), pdsf, prix_escompte(r["PDSF"], pct)])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="111111")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for row in ws.iter_rows(min_row=2):
        row[10].number_format = "@"  # UPC en texte (zeros de tete)
        for c in (row[14], row[15]):
            c.number_format = '#,##0.00 "$"'
    larg = [38, 24, 8, 22, 12, 22, 18, 10, 14, 16, 15, 8, 8, 8, 12, 14]
    for i, w in enumerate(larg):
        ws.column_dimensions[chr(65 + i)].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(chemin)


def unite_txt(ligne, t) -> str:
    if ligne["Code"].upper().endswith("-KIT"):
        return t["unite_kit"]
    if "pi li" in ligne["Couvrance"].lower():
        return t["unite_pl"]
    return t["unite"]


# --------------------------------------------------------------------------
# Sections (une page de titre par section)
# --------------------------------------------------------------------------
def ordonner_fr(lignes):
    """FR : ordre du XLSX, avec un produit mal place ramene dans son groupe.

    Les groupes (meme description) gardent leur ordre d'apparition dans le XLSX.
    A l'interieur d'un groupe : epaisseur puis largeur croissantes (tri stable,
    donc l'ordre du XLSX est conserve a dimensions egales).
    Retourne (lignes, codes deplaces).
    """
    groupes = OrderedDict()
    for r in lignes:
        groupes.setdefault(r["Description"].strip().lower(), []).append(r)
    resultat = []
    for groupe in groupes.values():
        resultat += sorted(groupe, key=lambda r: dims_numeriques(r["Dimensions"]))
    avant = [r["Code"] for r in lignes]
    apres = [r["Code"] for r in resultat]
    deplaces = []
    for op, _, _, j1, j2 in difflib.SequenceMatcher(None, avant, apres, autojunk=False).get_opcodes():
        if op in ("insert", "replace"):
            deplaces += apres[j1:j2]
    return resultat, deplaces


def definir_section(ligne):
    cat, ess, fin = ligne["Catégorie"], ligne["Essence"], ligne["Finition"]
    if cat not in CAT_PARENT:
        raise SystemExit(f"Categorie inconnue : {cat!r} (code {ligne['Code']})")
    parent = CAT_PARENT[cat]
    if cat == "Lambris, shiplap et motifs muraux":
        return dict(cle=(cat,), parent=parent, meta=True, point=None,
                    fr=["Lambris, shiplap", "et motifs muraux"],
                    en=["Panelling, shiplap", "and wall patterns"])
    if cat == "Fausses poutres":
        return dict(cle=(cat,), parent=parent, meta=True, point=None,
                    fr=["Fausses", "poutres"], en=["Faux", "beams"])
    if ess not in ESSENCE_BANNIERE:
        raise SystemExit(f"Essence inconnue : {ess!r} (code {ligne['Code']})")
    if ess == "Pin sélect" and cat != "Revêtements de murs et plafonds":
        # Toutes les finitions de Pin sélect sont regroupees, sans ligne de finition
        return dict(cle=(cat, ess), parent=parent, meta=False, point=POINT_COULEUR[ess],
                    fr=["Pin", "sélect"], en=["Select", "Pine"])
    if fin not in FINITION_BANNIERE:
        raise SystemExit(f"Finition inconnue : {fin!r} (code {ligne['Code']})")
    return dict(cle=(cat, ess, fin), parent=parent, meta=False, point=POINT_COULEUR[ess],
                fr=[ESSENCE_BANNIERE[ess][0], FINITION_BANNIERE[fin][0]],
                en=[ESSENCE_BANNIERE[ess][1], FINITION_BANNIERE[fin][1]])


# --------------------------------------------------------------------------
# Images
# --------------------------------------------------------------------------
def telecharger_image(url: str, cache: Path):
    cle = hashlib.sha1(url.encode()).hexdigest()
    sortie = cache / f"{cle}.jpg"
    if sortie.exists():
        return sortie
    derniere = None
    for _ in range(3):
        try:
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            img = Image.open(io.BytesIO(r.content))
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                fond = Image.new("RGB", img.size, (255, 255, 255))
                fond.paste(img, mask=img.split()[-1])
                img = fond
            else:
                img = img.convert("RGB")
            img.thumbnail((450, 450))
            img.save(sortie, "JPEG", quality=88)
            return sortie
        except Exception as e:  # noqa: BLE001
            derniere = e
    print(f"  ! image indisponible : {url} ({derniere})", file=sys.stderr)
    return None


def preparer_images(urls, cache: Path):
    cache.mkdir(parents=True, exist_ok=True)
    uniques = sorted(set(u for u in urls if u))
    resultat = {}
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        for url, chemin in zip(uniques, ex.map(lambda u: telecharger_image(u, cache), uniques)):
            resultat[url] = chemin
    return resultat


# --------------------------------------------------------------------------
# HTML / CSS
# --------------------------------------------------------------------------
def css(avec_prix: bool, escompte=None) -> str:
    if escompte is not None:
        cols = [33.8, 68.0, 80.0, 74.0, 36.0, 36.0, 130.0, 52.0, 57.6]
    elif avec_prix:
        cols = [33.8, 73.4, 90.7, 79.9, 39.6, 39.6, 141.1, 69.1]
    else:
        cols = [40.3, 84.2, 102.2, 85.0, 45.4, 45.4, 164.9]
    colcss = "".join(f".c{i}{{width:{w}pt}}" for i, w in enumerate(cols))
    return f"""
@page {{ size: 612pt 792pt; margin: 0; }}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
html, body {{ width: 612pt; font-family: 'Liberation Sans', Arial, Helvetica, sans-serif; color: #000; }}
.page {{ position: relative; width: 612pt; height: 792pt; overflow: hidden; page-break-after: always; background: #fff; }}
.page:last-child {{ page-break-after: auto; }}
.banniere {{ position: absolute; left: 22.3pt; top: 18pt; width: 567.4pt; height: 55.4pt; background: #010206; border-radius: 3pt; }}
.logo {{ position: absolute; left: 33.8pt; top: 35.2pt; width: 92.3pt; }}
.parent {{ position: absolute; right: var(--droite); top: 29pt; font-size: 6.6pt; font-weight: 700;
          letter-spacing: .55pt; color: #d9d9d9; text-align: right; white-space: nowrap; line-height: 8pt; }}
.titre {{ position: absolute; right: var(--droite); top: 40pt; font-size: 10.6pt; font-weight: 700; color: #fff;
          text-align: right; line-height: 12.4pt; white-space: nowrap; }}
.point {{ position: absolute; left: 547pt; top: 32.4pt; width: 26pt; height: 26pt; border-radius: 50%; }}
table.t {{ position: absolute; left: 22.3pt; top: 84.2pt; width: 567.4pt; table-layout: fixed; border-collapse: collapse; }}
{colcss}
th {{ background: #111; color: #fff; font-weight: 700; font-size: 9.6pt; text-align: center; border: .6pt solid #000;
      padding: 3.8pt 2pt; height: 20.2pt; line-height: 1.2; vertical-align: middle; }}
th.esc {{ font-size: 7.6pt; line-height: 1.25; }}
th.sub {{ font-size: 6.8pt; padding: 0 1pt; height: 11.4pt; background: #111; border-color: #2a2a2a; }}
td {{ height: 48.8pt; border: .5pt solid #222; text-align: center; vertical-align: middle; padding: 1pt 3pt; overflow: hidden; }}
td.desc {{ padding: 1pt 6pt; }}
td.no {{ font-weight: 700; font-size: 9.8pt; }}
td.img img {{ height: 42.7pt; max-width: 64pt; object-fit: contain; display: block; margin: 0 auto; }}
td.desc .d {{ font-weight: 700; font-size: 9pt; letter-spacing: .25pt; text-transform: lowercase; line-height: 1.15; }}
td.desc .m {{ font-style: italic; font-size: 6.4pt; color: #555; line-height: 1.15; margin-top: 1.5pt; }}
td.dim .d {{ font-size: 9pt; line-height: 1.12; }}
td.dim .m {{ font-size: 6pt; color: #555; margin-top: 1pt; }}
td.q {{ font-size: 9pt; }}
td.lg .l {{ font-weight: 700; font-size: 9.4pt; }}
td.lg .c {{ font-size: 6.7pt; color: #444; line-height: 1.22; }}
td.px .p {{ font-weight: 700; font-size: 9.2pt; }}
td.px .u {{ font-size: 6.2pt; color: #555; margin-top: 2pt; }}
.note {{ position: absolute; left: 22.3pt; top: 750.5pt; font-size: 5.3pt; font-style: italic; color: #222; }}
.pied {{ position: absolute; left: 22.3pt; width: 567.4pt; top: 763.5pt; height: 8pt; font-size: 6pt; color: #8a8a8a; }}
.pied .g {{ position: absolute; left: 0; }}
.pied .m {{ position: absolute; left: 270pt; width: 100pt; text-align: center; }}
.pied .d {{ position: absolute; right: 0; color: #000; font-size: 6.4pt; }}
"""


def page_html(sect, lignes, i, n, t, lang, avec_prix, date_txt, images, logo_uri, escompte=None):
    e = html.escape
    point = sect["point"]
    # bord droit du texte : 536.4pt si point de couleur, sinon 573pt (en pt depuis la gauche de la page)
    droite_pt = 612 - (536.4 if point else 573.0)
    titres = sect[lang]
    parent_txt = PARENT_TXT[sect["parent"]][0 if lang == "fr" else 1]
    h = [f'<div class="page" style="--droite:{droite_pt}pt">']
    h.append('<div class="banniere"></div>')
    h.append(f'<img class="logo" src="{logo_uri}">')
    h.append(f'<div class="parent">{e(parent_txt)}</div>')
    h.append('<div class="titre">' + "<br>".join(e(x) for x in titres) + "</div>")
    if point:
        h.append(f'<div class="point" style="background:{point}"></div>')
    # tableau
    h.append('<table class="t"><colgroup>' + "".join(
        f'<col class="c{k}">' for k in range((9 if escompte is not None else 8) if avec_prix else 7)) + "</colgroup>")
    h.append("<thead><tr>")
    h.append(f'<th>{t["no"]}</th><th>{t["dessin"]}</th><th>{t["desc"]}</th><th>{t["dim"]}</th>'
             f'<th colspan="2">{t["qte"]}</th><th>{t["long"]}</th>')
    if avec_prix:
        h.append(f'<th>{t["prix"]}</th>')
    if escompte is not None:
        h.append('<th class="esc">' + t["esc"].format(p=escompte) + '</th>')
    h.append(f'</tr><tr><th class="sub"></th><th class="sub"></th><th class="sub"></th><th class="sub"></th>'
             f'<th class="sub">{t["pal"]}</th><th class="sub">{t["pqt"]}</th><th class="sub"></th>')
    if avec_prix:
        h.append('<th class="sub"></th>')
    if escompte is not None:
        h.append('<th class="sub"></th>')
    h.append("</tr></thead><tbody>")
    for r in lignes:
        img = images.get(r["_img"]) if r["_img"] else None
        img_html = f'<img src="{img.as_uri()}">' if img else ""
        meta = ""
        if sect["meta"]:
            meta = f'<div class="m">{e(r["_meta"])}</div>'
        couv = f'<div class="m">{e(r["Couvrance"])}</div>' if r["Couvrance"] else ""
        h.append("<tr>")
        h.append(f'<td class="no">{e(r["No"])}</td>')
        h.append(f'<td class="img">{img_html}</td>')
        h.append(f'<td class="desc"><div class="d">{e(r["_desc"])}</div>{meta}</td>')
        h.append(f'<td class="dim"><div class="d">{e(r["Dimensions"])}</div>{couv}</td>')
        h.append(f'<td class="q">{e(r["Pal."])}</td><td class="q">{e(r["Pqt."])}</td>')
        h.append(f'<td class="lg"><div class="l">{e(r["Longueur"])}</div>'
                 f'<div class="c">{t["code"]} {e(r["Code"])}<br>{t["upc"]} {e(upc_txt(r["UPC"]))}</div></td>')
        if avec_prix:
            h.append(f'<td class="px"><div class="p">{e(prix_txt(float(r["PDSF"]), lang))}</div>'
                     f'<div class="u">{e(unite_txt(r, t))}</div></td>')
        if escompte is not None:
            h.append(f'<td class="px"><div class="p">{e(prix_txt(prix_escompte(r["PDSF"], escompte), lang))}</div>'
                     f'<div class="u">{e(unite_txt(r, t))}</div></td>')
        h.append("</tr>")
    h.append("</tbody></table>")
    if avec_prix:
        h.append(f'<div class="note">{e(t["note"])}</div>')
    h.append(f'<div class="pied"><span class="g">interbois.ca &nbsp;|&nbsp; {TELEPHONE}</span>'
             f'<span class="m">{e(date_txt)}</span>'
             f'<span class="d">{e(t["page"].format(i=i, n=n))}</span></div>')
    h.append("</div>")
    return "\n".join(h)


def construire_html(sections, lang, avec_prix, date_txt, images, logo_uri, escompte=None):
    t = TEXTES[lang]
    pages = []
    for sect, lignes in sections:
        for k in range(0, len(lignes), LIGNES_PAR_PAGE):
            pages.append((sect, lignes[k:k + LIGNES_PAR_PAGE]))
    n = len(pages)
    corps = "\n".join(page_html(s, l, i + 1, n, t, lang, avec_prix, date_txt, images, logo_uri, escompte)
                      for i, (s, l) in enumerate(pages))
    doc = (f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8">'
           f"<style>{css(avec_prix, escompte)}</style></head><body>{corps}</body></html>")
    return doc, n


def rendre_pdf(html_doc: str, chemin_html: Path, chemin_pdf: Path):
    from playwright.sync_api import sync_playwright
    chemin_html.write_text(html_doc, encoding="utf-8")
    with sync_playwright() as p:
        options = {}
        if Path("/opt/pw-browsers/chromium").is_file():  # Chromium preinstalle (environnement cloud)
            options = {"executable_path": "/opt/pw-browsers/chromium", "args": ["--no-sandbox"]}
        nav = p.chromium.launch(**options)
        page = nav.new_page()
        page.goto(chemin_html.as_uri(), wait_until="load")
        page.pdf(path=str(chemin_pdf), width="8.5in", height="11in", print_background=True,
                 prefer_css_page_size=True)
        nav.close()


# --------------------------------------------------------------------------
# Programme principal
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--xlsx", required=True)
    ap.add_argument("--csv-fr", required=True)
    ap.add_argument("--csv-en", required=True)
    ap.add_argument("--sortie", required=True)
    ap.add_argument("--date", default=datetime.date.today().strftime("%Y/%m/%d"),
                    help="date du pied de page (defaut : date du jour, AAAA/MM/JJ)")
    ap.add_argument("--ignorer", default="MM1441263,M14896",
                    help="codes 'publish' a ignorer meme sans PDSF (separes par des virgules)")
    ap.add_argument("--escompte", type=int, default=None,
                    help="mode revendeur : produits avec UPC (Airtable) et PDSF seulement, "
                         "colonne de prix apres escompte de N %% a cote du PDSF, 2 PDF (FR, EN)")
    ap.add_argument("--exclure", default="",
                    help="codes a exclure du catalogue (separes par des virgules)")
    ap.add_argument("--cache", default=None, help="dossier de cache des images")
    args = ap.parse_args()

    sortie = Path(args.sortie).resolve()
    sortie.mkdir(parents=True, exist_ok=True)
    cache = Path(args.cache).resolve() if args.cache else sortie / "_cache_images"
    ignores = {norm(c) for c in args.ignorer.split(",") if c.strip()}
    rapport = []

    x = pd.read_excel(args.xlsx, dtype=str, keep_default_na=False)
    for c in ["Catégorie", "No", "Description", "Essence", "Finition", "Dimensions", "Longueur",
              "Couvrance", "Code", "UPC", "Pal.", "Pqt.", "PDSF"]:
        if c not in x.columns:
            raise SystemExit(f"Colonne manquante dans le XLSX : {c}")
    x["Code"] = x["Code"].str.strip()
    if x["Code"].duplicated().any():
        raise SystemExit("Codes en double dans le XLSX : " + ", ".join(x.loc[x.Code.duplicated(), "Code"]))
    x["_k"] = x["Code"].map(norm)
    if x["_k"].duplicated().any():
        raise SystemExit("Codes en double apres retrait des parentheses : " +
                         ", ".join(x.loc[x._k.duplicated(), "Code"]))
    manquants_prix = x[(x["PDSF"] == "") | (x["PDSF"].map(lambda v: not re.match(r"^\d+(\.\d+)?$", str(v))))]

    csv = {"fr": lire_csv(args.csv_fr), "en": lire_csv(args.csv_en)}
    publies = {}
    for lang, d in csv.items():
        p = d[d["post_status"] == "publish"].copy()
        p["_k"] = p["sku"].map(norm)
        if p["_k"].duplicated().any():
            raise SystemExit(f"SKU 'publish' en double ({lang.upper()}) : " +
                             ", ".join(p.loc[p._k.duplicated(keep=False), "sku"]))
        publies[lang] = p
        rapport.append(f"{lang.upper()} : {len(d)} lignes, {len(p)} 'publish', "
                       f"{(d.post_status == 'draft').sum()} 'draft', {(d.post_status == 'private').sum()} 'private'")
    cles = {lang: set(p["_k"]) for lang, p in publies.items()}
    if cles["fr"] != cles["en"]:
        raise SystemExit("Les produits 'publish' FR et EN different.\n  FR seulement : "
                         f"{sorted(cles['fr'] - cles['en'])}\n  EN seulement : {sorted(cles['en'] - cles['fr'])}")
    publish = cles["fr"]

    def verifier_absents(ensemble):
        absents = sorted(ensemble - set(x["_k"]) - ignores)
        if absents:
            raise SystemExit("Produits 'publish' sans ligne dans le XLSX (donc sans PDSF) :\n  "
                             + ", ".join(absents) + "\nAjoutez-les au XLSX ou passez --ignorer.")

    if args.escompte is None:
        verifier_absents(publish)
    rapport.append("Ignores volontairement (publish, absents du XLSX) : " +
                   (", ".join(sorted(ignores & publish)) or "aucun"))
    hors = x[~x["_k"].isin(publish)]
    rapport.append(f"Lignes du XLSX exclues (pas 'publish') : {len(hors)} -> " + ", ".join(hors["Code"]))

    if args.escompte is not None:
        if not 0 < args.escompte < 100:
            raise SystemExit("--escompte doit etre entre 1 et 99")
        # UPC selon Airtable (champ upc) : doit etre identique en FR et en EN
        upc_at = {}
        for lang, p in publies.items():
            upc_at[lang] = {k: str(v).strip() for k, v in zip(p["_k"], p["upc"])}
        avec_upc = {k for k in publish if upc_at["fr"].get(k, "")}  # la version FR fait reference
        exclus = {norm(c) for c in args.exclure.split(",") if c.strip()}
        rapport.append("Exclus sur demande : " + (", ".join(sorted(exclus & avec_upc)) or "aucun")
                       + (" | codes demandes introuvables ou sans UPC : " + ", ".join(sorted(exclus - avec_upc))
                          if exclus - avec_upc else ""))
        avec_upc -= exclus
        diff = sorted(k for k in publish if bool(upc_at["fr"].get(k, "")) != bool(upc_at["en"].get(k, "")))
        if diff:
            rapport.append("ATTENTION UPC present dans une seule langue (FR fait reference) : " + ", ".join(diff))
        # coherence Airtable / XLSX
        ecarts = []
        for _, r in x[x["_k"].isin(avec_upc)].iterrows():
            a = upc_at["fr"][r["_k"]]
            if re.fullmatch(r"\d+\.0+", a):
                a = a.split(".")[0]
            if a != str(r["UPC"]).strip():
                ecarts.append(f'{r["Code"]} (Airtable {a} / XLSX {r["UPC"]})')
        rapport.append("Ecarts UPC Airtable vs XLSX : " + ("; ".join(ecarts) or "aucun"))
        sans_upc = sorted(publish - avec_upc - ignores)
        rapport.append(f"Produits 'publish' exclus faute d'UPC Airtable : {len(sans_upc)} -> " + ", ".join(sans_upc))
        publish = avec_upc
        verifier_absents(publish)  # en mode escompte, seuls les produits avec UPC exigent un PDSF
        hors = x[~x["_k"].isin(publish)]
        rapport.append(f"Lignes du XLSX exclues (mode escompte) : {len(hors)}")

    retenus = x[x["_k"].isin(publish)].copy()
    sans_prix = retenus[retenus.index.isin(manquants_prix.index)]
    if len(sans_prix):
        raise SystemExit("PDSF manquant ou invalide dans le XLSX pour : " + ", ".join(sans_prix["Code"]))
    # Qte palette et paquet : toujours reprises de la version FR d'Airtable (qte_palette, qte_paquet)
    fr_pub = publies["fr"].set_index("_k")
    chg = []
    for i, r in retenus.iterrows():
        pal = str(fr_pub.at[r["_k"], "qte_palette"]).strip()
        pqt = str(fr_pub.at[r["_k"], "qte_paquet"]).strip()
        if (pal, pqt) != (r["Pal."], r["Pqt."]):
            chg.append(f'{r["Code"]} (XLSX {r["Pal."] or "vide"}/{r["Pqt."] or "vide"} -> FR {pal or "vide"}/{pqt or "vide"})')
        retenus.at[i, "Pal."], retenus.at[i, "Pqt."] = pal, pqt
    rapport.append(f"Pal./Pqt. repris de la version FR : {len(chg)} differences avec le XLSX -> " + "; ".join(chg))
    rapport.append(f"Produits retenus : {len(retenus)}")

    # ---- sections (ordre : categorie parente, puis premiere apparition dans le XLSX)
    retenus["_ordre"] = range(len(retenus))
    sect_info = OrderedDict()
    for _, r in retenus.iterrows():
        s = definir_section(r)
        sect_info.setdefault(s["cle"], dict(s, lignes=[]))["lignes"].append(r.to_dict())
    ordre = sorted(sect_info.values(), key=lambda s: (s["parent"], s["lignes"][0]["_ordre"]))

    logo_uri = LOGO.as_uri()
    pdfs = {}
    for lang in ("fr", "en"):
        pub = publies[lang].set_index("_k")
        # images
        urls = {k: pub.at[k, "thumbnail_url"] if k in pub.index else "" for k in retenus["_k"]}
        images = preparer_images(urls.values(), cache)
        sans_img = [k for k, u in urls.items() if not u or images.get(u) is None]
        rapport.append(f"[{lang.upper()}] produits sans image : " + (", ".join(sans_img) or "aucun"))
        sections = []
        for s in ordre:
            lignes = []
            for r in s["lignes"]:
                r = dict(r)
                r["_img"] = urls[r["_k"]]
                if lang == "fr":
                    r["_desc"] = r["Description"]
                    r["_meta"] = f'{r["Essence"]} / {r["Finition"]}'
                else:
                    nom = pub.at[r["_k"], "nom"].strip()
                    if not nom:
                        raise SystemExit(f"Nom anglais manquant dans Airtable EN pour {r['Code']}")
                    r["_desc"] = nom
                    if r["Essence"] not in ESSENCE_EN or r["Finition"] not in FINITION_EN:
                        raise SystemExit(f"Traduction essence/finition manquante : "
                                         f"{r['Essence']!r} / {r['Finition']!r} ({r['Code']})")
                    r["_meta"] = f'{ESSENCE_EN[r["Essence"]]} / {FINITION_EN[r["Finition"]]}'
                lignes.append(r)
            if lang == "fr":
                lignes, deplaces = ordonner_fr(lignes)
                if deplaces:
                    rapport.append("[FR] produits replaces dans leur groupe (tri par dimension) : "
                                   + ", ".join(deplaces))
            if lang == "en":
                # EN : tri alphabetique sur la description anglaise, puis dimensions, puis no
                lignes.sort(key=lambda r: (r["_desc"].lower(), *dims_numeriques(r["Dimensions"]),
                                           int(re.sub(r"\D", "", r["No"]) or 0), r["_ordre"]))
            sections.append((s, lignes))
        if lang == "fr" and args.escompte is not None:
            ecrire_excel(sections, sortie / f"Catalogue_FR_PDSF_escompte{args.escompte}.xlsx", args.escompte)
            rapport.append("Excel FR ecrit (meme ordre que le PDF)")
        for avec_prix in ((True,) if args.escompte is not None else (False, True)):
            nom_fichier = (f"Catalogue_{lang.upper()}_PDSF_escompte{args.escompte}.pdf" if args.escompte is not None
                           else f"Catalogue_{lang.upper()}_{'avec' if avec_prix else 'sans'}_PDSF.pdf")
            doc, n = construire_html(sections, lang, avec_prix, args.date, images, logo_uri, args.escompte)
            chemin_pdf = sortie / nom_fichier
            rendre_pdf(doc, sortie / f"_{nom_fichier}.html", chemin_pdf)
            (sortie / f"_{nom_fichier}.html").unlink()
            pdfs[nom_fichier] = n
            rapport.append(f"{nom_fichier} : {n} pages, {len(retenus)} produits")
            print(f"OK {nom_fichier} ({n} pages)")

    (sortie / "rapport_ecarts.txt").write_text("\n".join(rapport) + "\n", encoding="utf-8")
    print("\n".join(rapport))


if __name__ == "__main__":
    main()
