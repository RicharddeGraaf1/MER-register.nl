"""add_soort_to_merdata.py — zet per traject de soort MER in web/mer-data.js.

Leest data/soort-ocd/soort_per_project.csv (gemaakt door soort_mer.py) en voegt
per traject toe:

    soort          'plan' | 'project' | 'plan+project' | 'onbekend'
    soortMethode   waar de soort op rust (lijst van bronnen, sterkste eerst)
    soortZekerheid 0..1, of null bij onbekend
    soortBewijs    de gevonden bestandsnaam of zin, ingekort

Alleen een AANTOONBARE soort telt. Er wordt niets geraden uit de titel van het
traject ('windpark', 'veehouderij'): in de toets van 2026-12-16 bleek zo'n
titel in 50 van de 64 gevallen met bewijs toch bij een plan-MER te horen.
Signalen onder MIN_ZEKERHEID worden ook 'onbekend'. 'onbekend' betekent:
niet vastgesteld — niet 'geen MER' en niet 'project-MER'.

Geen netwerk, geen database: alleen het CSV en mer-data.js.

    python add_soort_to_merdata.py [--csv pad]
"""
import argparse
import csv
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
MERDATA = HERE.parent / "web" / "mer-data.js"
CSV = HERE / "data" / "soort-ocd" / "soort_per_project.csv"

SOORTEN = ("plan", "project", "plan+project")
MIN_ZEKERHEID = 0.6
BEWIJS_MAX = 260

# Methodecodes uit soort_mer.py -> leesbare bron, in volgorde van gewicht.
METHODE = {
    "mer.document-bestandsnaam": "bestandsnaam van de MER-PDF bij de Commissie m.e.r.",
    "ocd-tekst-term": "tekst van het gekoppelde plan",
    "ocd-grondslag": "wetsartikel in de tekst van het gekoppelde plan",
    "ocd-kaderstellend": "'kaderstellend' in de tekst van het gekoppelde plan",
    "ocd-documenttype": "soort gekoppeld plan (omgevingsvisie, programma, projectbesluit)",
    "titel/bekendmakingtitel-term": "titel van het traject of van een bekendmaking",
    "ocd-mer-beoordelingsbesluit(zwak)": "m.e.r.-beoordelingsbesluit in de plantekst",
}


def methoden(code):
    code = re.sub(r"^combinatie:", "", code or "")
    out = [METHODE.get(c, c) for c in code.split("+") if c]
    return sorted(set(out), key=lambda m: list(METHODE.values()).index(m) if m in METHODE.values() else 99)


# Welke vindplaats uit de kolom 'voorbeeld' het bewijs is, per soort, sterkste
# eerst. Zwakke, ontkende of uitleg-vindplaatsen (_zwak, _neg, ocd_beoord,
# ocd_kolom_*) worden alleen getoond als er niets anders is.
BEWIJS_VOORKEUR = {
    "plan": ["pdf_plan", "titel_plan", "event_plan", "ocd_plan_term", "ocd_wm_plan", "ocd_ow_plan", "ocd_kader"],
    "project": ["pdf_proj", "titel_proj", "event_proj", "ocd_proj_term", "ocd_wm_proj", "ocd_ow_proj"],
    "plan+project": ["ocd_combi", "titel_plan", "event_plan", "titel_proj", "event_proj", "pdf_plan", "pdf_proj",
                     "ocd_plan_term", "ocd_proj_term", "ocd_wm_plan", "ocd_wm_proj"],
}


def bewijs(voorbeeld, soort):
    """De sterkste vindplaats voor deze soort, zonder de interne sleutel."""
    if not voorbeeld:
        return None
    delen = dict(d.split(": ", 1) for d in voorbeeld.split(" ¦ ") if ": " in d)
    sleutel = next((k for k in BEWIJS_VOORKEUR.get(soort, []) if k in delen), None)
    if sleutel is None:
        return None
    eerste = delen[sleutel]
    eerste = re.sub(r"^PDF\s+", "Bestand: ", eerste)
    eerste = re.sub(r"^(titel|bekendmaking): ", lambda m: m.group(1).capitalize() + ": ", eerste)
    eerste = re.sub(r"\[(wro|ow) [^\]]*\]\s*", "", eerste)    # interne verwijzing naar het tekstobject
    eerste = re.sub(r"\s+", " ", eerste).strip()
    if len(eerste) > BEWIJS_MAX:
        eerste = eerste[:BEWIJS_MAX].rsplit(" ", 1)[0] + "…"
    return eerste or None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", type=Path, default=CSV)
    args = ap.parse_args()

    by_slug = {}
    with open(args.csv, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f, delimiter=";"):
            soort = r.get("soort") or "onbekend"
            z = float(r["zekerheid"]) if r.get("zekerheid") else None
            if soort not in SOORTEN or z is None or z < MIN_ZEKERHEID:
                continue
            by_slug[r["slug"]] = {
                "soort": soort,
                "soortMethode": methoden(r.get("methode")),
                "soortZekerheid": round(z, 2),
                "soortBewijs": bewijs(r.get("voorbeeld"), soort),
            }

    js = MERDATA.read_text(encoding="utf-8")
    m = re.search(r"export const trajecten = (\[.*\]);", js, re.S)
    trajecten = json.loads(m.group(1))

    telling = {s: 0 for s in (*SOORTEN, "onbekend")}
    for t in trajecten:
        s = by_slug.get(t["id"], {"soort": "onbekend", "soortMethode": [], "soortZekerheid": None,
                                  "soortBewijs": None})
        t.update(s)
        telling[s["soort"]] += 1

    body = json.dumps(trajecten, ensure_ascii=False, indent=1)
    js = js[:m.start(1)] + body + js[m.end(1):]
    if "export const SOORTEN" not in js:
        js = js.replace("export const trajecten =",
                        "export const SOORTEN = ['plan','project','plan+project','onbekend'];\n\n"
                        "export const trajecten =", 1)
    MERDATA.write_text(js, encoding="utf-8")
    n = len(trajecten)
    bekend = n - telling["onbekend"]
    print(f"Soort gezet op {n} trajecten: " + ", ".join(f"{k} {v}" for k, v in telling.items())
          + f" -> {bekend}/{n} ({bekend / n:.1%}) aantoonbaar")


if __name__ == "__main__":
    main()
