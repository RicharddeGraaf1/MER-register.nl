"""soort_mer.py — plan-MER of project-MER per Commissie-project, alleen uit de LOKALE OCD-database.

Alleen-lezen: verbinding met default_transaction_read_only=on; geen DDL, geen writes, geen netwerk
buiten localhost:5434. mer.project_regeling bestaat lokaal niet, dus de koppeling project→regeling
wordt hier in geheugen nagebouwd met dezelfde logica als harvest/build_regeling_links.py (A) plus
een uitgebreide variant (B) voor projecten zonder instrument.

Uitvoer: data/soort-ocd/soort_per_project.csv + resultaat.json (gitignored).
Daarna: python add_soort_to_merdata.py  (zet soort/bewijs in web/mer-data.js).

    OCD_LOCAL_URL="postgresql://postgres:...@localhost:5434/dso" python soort_mer.py

Zonder OCD_LOCAL_URL: localhost:5434/dso met de standaard Docker-inlog.
"""
import csv
import json
import os
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import psycopg

from build_links import norm_bg, tokens                         # noqa: E402
from build_regeling_links import laag_of, distinct_tokens, containment  # noqa: E402
from export_mer_data import instrument_from_title               # noqa: E402

OUT = Path(__file__).resolve().parent / "data" / "soort-ocd"


def deaccent(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def plain(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"&nbsp;|&#160;", " ", s)
    return re.sub(r"\s+", " ", s)


# ---------- tekstpatronen (op lowercase, ontaccent) ----------
MER = r"m\.?\s?e\.?\s?r\.?"
PLAN_RX = re.compile(r"\bplan[\s-]?" + MER + r"(?![a-z])|plan[\s-]?milieu[\s-]?effect[\s-]?rapport|\bpmer\b|strategische milieubeoordeling|\bsmb\b")
# NB: "Besluit m.e.r." / "Besluit-m.e.r." is de AMvB, géén project-MER
PROJ_RX = re.compile(r"\bproject[\s-]?" + MER + r"(?![a-z])|project[\s-]?milieu[\s-]?effect[\s-]?rapport"
                     r"|\bbmer\b")   # besluit-MER weggelaten: 'Besluit-m.e.r.' is ook schrijfwijze van de AMvB
COMBI_RX = re.compile(r"plan[\s-]+en[\s-]+project[\s-]?(" + MER + r"|milieu)|gecombineerd (plan[\s-]|mer\b|m\.e\.r|milieueffect)")
NEG_RX = re.compile(r"\b(geen|niet|zonder)\b")
PLICHT_RX = re.compile(r"^[.\s-]*(\(?beoordelings\)?[\s-]*)?(plicht|beoordeling)")
BEOORD_RX = re.compile(MER + r"[\s-]?beoordelingsbesluit|mer[\s-]beoordelingsbesluit")   # zwak project-signaal
KADER_RX = re.compile(r"kaderstellend")
ANYMER_RX = re.compile(r"\b" + MER + r"(?![a-z])|milieueffect")
# grondslag
WM_PLAN = re.compile(r"(artikel|art\.?)\s*7\.(?:7|8|9|10|11|12|13|14|15|2a)\b[^.]{0,60}(wet milieubeheer|wm\b)|7\.2,?\s*(eerste lid,?\s*)?(onder|sub)\s*a\b|7\.2a")
WM_PROJ = re.compile(r"(artikel|art\.?)\s*7\.(?:1[6-9]|2[0-9]|3[0-5])\b[^.]{0,60}(wet milieubeheer|wm\b)|7\.2,?\s*(eerste lid,?\s*)?(onder|sub)\s*b\b")
OW_PLAN = re.compile(r"(artikel|art\.?)\s*16\.(?:3[4-9]|4[0-2])\b[^.]{0,60}omgevingswet")
OW_PROJ = re.compile(r"(artikel|art\.?)\s*16\.(?:4[3-9]|5[0-3])\b[^.]{0,60}omgevingswet")
KOLOM_PLAN = re.compile(r"kolom\s*3\b[^.]{0,80}(onderdeel|bijlage|besluit m\.?e\.?r)|(onderdeel|bijlage)[^.]{0,80}kolom\s*3\b")
KOLOM_PROJ = re.compile(r"kolom\s*4\b[^.]{0,80}(onderdeel|bijlage|besluit m\.?e\.?r)|(onderdeel|bijlage)[^.]{0,80}kolom\s*4\b")

PREFILTER_SQL = r"(m\.?e\.?r|milieueffect|milieu-effect|kaderstellend|kolom [34]|strategische milieu|SMB)"

# PDF-bestandsnamen (mer.document) en event-/projecttitels
FN_PLAN = re.compile(r"plan[-_ ]?m\.?e\.?r|pmer|plan[-_ ]?milieu")
FN_PROJ = re.compile(r"project[-_ ]?m\.?e\.?r|besluit[-_ ]?m\.?e\.?r|bmer")


def scan(text, hits, bron, ident):
    """Tel patronen in één tekst en bewaar een voorbeeldzin per soort.

    plan_term/proj_term tellen alleen 'feitelijke' vermeldingen: niet in een definitie-context
    (plan- én project-term binnen 150 tekens), niet ontkend (geen/niet/zonder in de 60 tekens ervoor)
    en niet als '-plicht'/'-beoordeling' (dat is een plicht-discussie, geen rapport).
    Die gevallen gaan naar *_zwak. 'plan- en project-MER'/'gecombineerd MER' → combi (telt voor beide).
    """
    orig = plain(text)
    t = deaccent(orig.lower())
    if not ANYMER_RX.search(t) and not KADER_RX.search(t) and "kolom" not in t and "smb" not in t:
        return
    vb = hits.setdefault("_vb", {})

    def note(key, m):
        hits[key] += 1
        if key not in vb:
            vb[key] = f"[{bron} {ident}] …{orig[max(0, m.start() - 140): m.end() + 140].strip()}…"

    for m in COMBI_RX.finditer(t):
        note("combi", m)
    pm, qm = list(PLAN_RX.finditer(t)), list(PROJ_RX.finditer(t))
    for key, ms, other in (("plan_term", pm, qm), ("proj_term", qm, pm)):
        for m in ms:
            voor = t[max(0, m.start() - 60): m.start()]
            na = t[m.end(): m.end() + 25]
            if NEG_RX.search(voor):
                note(key + "_neg", m)
            elif PLICHT_RX.search(na) or any(abs(o.start() - m.start()) < 150 for o in other):
                note(key + "_zwak", m)
            else:
                note(key, m)
    for key, rx in (("beoord", BEOORD_RX), ("wm_plan", WM_PLAN), ("wm_proj", WM_PROJ), ("ow_plan", OW_PLAN),
                    ("ow_proj", OW_PROJ), ("kolom_plan", KOLOM_PLAN), ("kolom_proj", KOLOM_PROJ)):
        for m in rx.finditer(t):
            if NEG_RX.search(t[max(0, m.start() - 80): m.start()]):
                continue
            note(key, m)
    if KADER_RX.search(t) and ANYMER_RX.search(t):
        m = KADER_RX.search(t)
        if not NEG_RX.search(t[max(0, m.start() - 40): m.start()]):
            note("kader", m)


def conn():
    opts = "-c default_transaction_read_only=on -c statement_timeout=300000"
    url = os.environ.get("OCD_LOCAL_URL")
    if url:
        return psycopg.connect(url, options=opts)
    return psycopg.connect(host="localhost", port=5434, dbname="dso", user="postgres", password="postgres",
                           options=opts)


def main():
    pg = conn()
    cur = pg.cursor()
    cur.execute("SHOW default_transaction_read_only")
    assert cur.fetchone()[0] == "on"
    cur.execute("SELECT inet_server_addr()::text")
    print("server", cur.fetchone()[0])

    # ---------- bronnen ----------
    cur.execute("SELECT overheidscode,naam,bestuurslaag FROM core.bronhouder")
    bh = defaultdict(dict)
    for code, naam, laag in cur.fetchall():
        bh[norm_bg(naam)][laag] = code

    def resolve(bg):
        opties = bh.get(norm_bg(bg))
        if not opties:
            return None
        laag = laag_of(bg)
        if laag and laag in opties:
            return opties[laag]
        return next(iter(opties.values())) if len(opties) == 1 else None

    cur.execute("SELECT bronhouder,documenttype,frbr_work,coalesce(opschrift,citeertitel,'') FROM p2p.regeling WHERE NOT inactief")
    reg = defaultdict(list)
    for code, dt, work, ops in cur.fetchall():
        reg[(code, dt)].append((work, ops))

    cur.execute("SELECT bronhouder,idn,naam,type_plan,planstatus FROM wro.ruimtelijk_instrument")
    wro_all = defaultdict(list)
    wro_info = {}
    for code, idn, naam, tp, st in cur.fetchall():
        wro_all[code].append((idn, naam or "", tp, st))
        wro_info[idn] = (naam, tp, st)

    cur.execute("SELECT slug,project_nr,titel,bevoegd_gezag,instrument FROM mer.project")
    projects = cur.fetchall()

    cur.execute("SELECT project_slug,soort,bestandsnaam FROM mer.document")
    docs = defaultdict(list)
    for s, so, fn in cur.fetchall():
        docs[s].append((so, fn or ""))

    cur.execute("SELECT l.project_slug,e.titel,e.instrument,e.event_type FROM mer.project_event_link l JOIN mer.event e USING(koop_id)")
    evs = defaultdict(list)
    for s, t, ins, et in cur.fetchall():
        evs[s].append((t or "", ins, et))

    # ---------- koppeling ----------
    DT_1OP1 = {"omgevingsplan": "Omgevingsplan", "omgevingsvisie": "Omgevingsvisie"}
    DT_TITEL = {"programma": "Programma", "projectbesluit": "Projectbesluit"}
    links = defaultdict(list)   # slug -> [(doel_type, doel_id, label, documenttype, methode, zekerheid)]
    stats = Counter()
    for slug, nr, titel, bg, instr in projects:
        code = resolve(bg)
        if code:
            stats["bg_resolved"] += 1
        else:
            continue
        # A: productie-logica (alleen op ingevuld instrument)
        if instr in DT_1OP1:
            c = reg.get((code, DT_1OP1[instr]), [])
            if c:
                links[slug].append(("ow", c[0][0], c[0][1], DT_1OP1[instr], "A:bronhouder+documenttype", 0.90))
        elif instr in DT_TITEL:
            pt = distinct_tokens(titel, bg)
            best = max(((w, o, containment(pt, o)) for w, o in reg.get((code, DT_TITEL[instr]), [])), key=lambda x: x[2], default=None)
            if best and best[2] >= 0.5:
                links[slug].append(("ow", best[0], best[1], DT_TITEL[instr], "A:bronhouder+documenttype+titel", round(best[2], 2)))
        elif instr == "bestemmingsplan":
            pt = distinct_tokens(titel, bg)
            best = max(((i, n, containment(pt, n)) for i, n, tp, st in wro_all.get(code, []) if st == "vastgesteld"),
                       key=lambda x: x[2], default=None)
            if best and best[2] >= 0.5:
                links[slug].append(("wro", best[0], best[1], wro_info[best[0]][1], "A:wro-naam", round(best[2], 2)))
        if links[slug]:
            continue
        # B: uitgebreid — ieder project, titel-match op Wro-naam en Ow-opschrift (strenger: ≥0.6 én ≥2 tokens)
        pt = distinct_tokens(titel, bg)
        if len(pt) < 2:
            continue
        tnum = set(re.findall(r"\b\d{1,3}[a-z]?\b", (titel or "").lower()))

        def num_ok(naam):
            nnum = set(re.findall(r"\b\d{1,3}[a-z]?\b", (naam or "").lower()))
            return not tnum or not nnum or bool(tnum & nnum)
        cands = []
        for i, n, tp, st in wro_all.get(code, []):
            if st in ("vastgesteld", "onherroepelijk", "vigerend", "goedgekeurd"):
                ov = pt & tokens(n)
                if len(ov) >= 2 and num_ok(n):
                    cands.append(("wro", i, n, tp, len(ov) / len(pt)))
        for dt in ("Programma", "Projectbesluit", "Omgevingsvisie", "Omgevingsplan", "Omgevingsverordening"):
            for w, o in reg.get((code, dt), []):
                ov = pt & tokens(o)
                if len(ov) >= 2 and num_ok(o):
                    cands.append(("ow", w, o, dt, len(ov) / len(pt)))
        if cands:
            best = max(cands, key=lambda x: x[4])
            if best[4] >= 0.6:
                links[slug].append((best[0], best[1], best[2], best[3], "B:titel-overlap", round(best[4], 2)))
    for slug, ls in links.items():
        for l in ls:
            stats[f"link_{l[4].split(':')[0]}_{l[0]}"] += 1
    linked = {s for s, ls in links.items() if ls}
    print("gekoppeld", len(linked), dict(stats))

    # ---------- signalen uit OCD-tekst ----------
    wro_ids = sorted({l[1] for ls in links.values() for l in ls if l[0] == "wro"})
    ow_works = sorted({l[1] for ls in links.values() for l in ls if l[0] == "ow"})
    hits_by_doel = defaultdict(lambda: Counter())
    tekst_geladen = Counter()

    if wro_ids:
        for tbl in ("wro.wro_tekst_object", "wro.wro_tekst_object_v2"):
            cur.execute(f"SELECT instrument_idn, count(*) FROM {tbl} WHERE instrument_idn = ANY(%s) GROUP BY 1", (wro_ids,))
            for idn, n in cur.fetchall():
                tekst_geladen[idn] += n
            cur.execute(f"""SELECT instrument_idn, coalesce(naam,'') || ' ' || coalesce(inhoud,''), object_type
                            FROM {tbl} WHERE instrument_idn = ANY(%s) AND (inhoud ~* %s OR naam ~* %s)""",
                        (wro_ids, PREFILTER_SQL, PREFILTER_SQL))
            for idn, txt, ot in cur.fetchall():
                scan(txt, hits_by_doel[idn], f"wro {ot}", idn)
        cur.execute("SELECT instrument_idn, bestandsnaam FROM wro.wro_bronbestand WHERE instrument_idn = ANY(%s)", (wro_ids,))
        for idn, fn in cur.fetchall():
            f = deaccent(fn.lower())
            if FN_PLAN.search(f):
                hits_by_doel[idn]["fn_plan"] += 1
            if FN_PROJ.search(f):
                hits_by_doel[idn]["fn_proj"] += 1

    extref = defaultdict(list)
    if ow_works:
        cur.execute("""SELECT r.frbr_work, count(te.id) FROM p2p.regeling r JOIN p2p.tekst_element te
                       ON te.regeling_expression = r.frbr_expression WHERE r.frbr_work = ANY(%s) AND NOT r.inactief GROUP BY 1""", (ow_works,))
        for w, n in cur.fetchall():
            tekst_geladen[w] += n
        cur.execute("""SELECT r.frbr_work, coalesce(te.opschrift,'') || ' ' || te.inhoud_plain, te.element_type
                       FROM p2p.regeling r JOIN p2p.tekst_element te ON te.regeling_expression = r.frbr_expression
                       WHERE r.frbr_work = ANY(%s) AND NOT r.inactief AND te.inhoud_plain ~* %s""", (ow_works, PREFILTER_SQL))
        for w, txt, et in cur.fetchall():
            scan(txt, hits_by_doel[w], f"ow {et}", w.split("/")[-2] if "/" in w else w)
        cur.execute("""SELECT r.frbr_work, ir.soort, ir.target_ref, left(te.inhoud_plain, 300)
                       FROM p2p.regeling r JOIN p2p.tekst_element te ON te.regeling_expression = r.frbr_expression
                       JOIN p2p.tekst_inline_referentie ir ON ir.tekst_element_id = te.id
                       WHERE r.frbr_work = ANY(%s) AND NOT r.inactief AND ir.soort IN ('ExtIoRef','ExtRef')
                         AND (ir.target_ref ~* 'mer|milieueffect' OR te.inhoud_plain ~* %s)""", (ow_works, PREFILTER_SQL))
        for w, so, tgt, ctx in cur.fetchall():
            extref[w].append((so, tgt, ctx))
            tg = deaccent((tgt or '').lower())   # alleen het doel (bestandsnaam/URL) telt, niet de omringende tekst
            for key, rx in (("extref_plan", FN_PLAN), ("extref_proj", FN_PROJ)):
                if rx.search(tg):
                    hits_by_doel[w][key] += 1
                    hits_by_doel[w].setdefault("_vb", {}).setdefault(key, f"[{so}] {tgt}")

    # ---------- per project afleiden ----------
    def heuristiek(titel, instr):
        ins = instr or instrument_from_title(titel)
        t = deaccent((titel or "").lower())
        if re.search(r"plan[-\s]?m\.?e\.?r|omgevingsvisie|structuurvisie|streekplan|programma|beleidsplan|"
                     r"omgevingsplan buitengebied|bestemmingsplan buitengebied|regionaal waterplan|waterbeheerplan|"
                     r"verkeers- en vervoerplan|gebiedsvisie|ruimtelijke visie|provinciale|nationaal|structuurplan", t):
            return ins, "plan"
        if ins in ("omgevingsvisie", "programma"):
            return ins, "plan"
        if ins in ("omgevingsvergunning", "projectbesluit"):
            return ins, "project"
        if re.search(r"windpark|windturbine|zonnepark|veehouderij|varkenshouderij|pluimvee|melkvee|stal|"
                     r"uitbreiding|ontgronding|zandwinning|kleiwinning|tracebesluit|aanleg|verbreding|reconstructie|"
                     r"centrale|fabriek|bedrijf|hoogspanning|leiding|dijkversterking|dijkverbetering|haven|"
                     r"vergunning|boring|gaswinning|opslag|installatie|n\d{2,3}\b|a\d{1,2}\b", t):
            return ins, "project"
        return ins, "onbekend"

    rows = []
    for slug, nr, titel, bg, instr in projects:
        sig = Counter()
        vb = {}
        bronnen = []
        # PDF (mer.document)
        for so, fn in docs.get(slug, []):
            f = deaccent(fn.lower())
            if FN_PLAN.search(f):
                sig["pdf_plan"] += 1; vb.setdefault("pdf_plan", f"PDF {fn}")
            if FN_PROJ.search(f):
                sig["pdf_proj"] += 1; vb.setdefault("pdf_proj", f"PDF {fn}")
        # Commissie-titel + gekoppelde KOOP-eventtitels (in OCD: mer.event)
        # 'gecombineerd plan- en project-MER' telt voor beide soorten (anders pakt
        # PROJ_RX alleen het tweede deel en wordt het ten onrechte 'project').
        tt = deaccent((titel or "").lower())
        combi = COMBI_RX.search(tt)
        if PLAN_RX.search(tt) or combi:
            sig["titel_plan"] += 1; vb.setdefault("titel_plan", f"titel: {titel}")
        if PROJ_RX.search(tt) or combi:
            sig["titel_proj"] += 1; vb.setdefault("titel_proj", f"titel: {titel}")
        for et, eins, etype in evs.get(slug, []):
            e = deaccent(et.lower())
            combi = COMBI_RX.search(e)
            if PLAN_RX.search(e) or combi:
                sig["event_plan"] += 1; vb.setdefault("event_plan", f"bekendmaking: {et}")
            if PROJ_RX.search(e) or combi:
                sig["event_proj"] += 1; vb.setdefault("event_proj", f"bekendmaking: {et}")
        # gekoppelde regeling(en)
        doel_lbl = []
        for dt, did, lbl, doctype, meth, z in links.get(slug, []):
            doel_lbl.append(f"{dt}:{doctype}:{lbl[:70]} [{did}] ({meth} {z}; tekst-elementen={tekst_geladen.get(did, 0)})")
            h = hits_by_doel.get(did, Counter())
            if dt == "ow" and doctype == "Omgevingsplan":
                continue   # heel-gemeente-omgevingsplan: tekst gaat niet over dít project → niet gebruiken
            for k in ("plan_term", "proj_term", "plan_term_zwak", "proj_term_zwak", "plan_term_neg", "proj_term_neg",
                      "combi", "beoord", "wm_plan", "wm_proj", "ow_plan", "ow_proj",
                      "kolom_plan", "kolom_proj", "kader", "fn_plan", "fn_proj", "extref_plan", "extref_proj"):
                if h.get(k):
                    sig["ocd_" + k] += h[k]
            for k, v in h.get("_vb", {}).items() if isinstance(h, dict) else []:
                vb.setdefault("ocd_" + k, v)
            if dt == "ow" and doctype in ("Omgevingsvisie", "Programma"):
                sig["ocd_doctype_plan"] += 1
            if dt == "wro" and doctype and "structuurvisie" in doctype:
                sig["ocd_doctype_plan"] += 1
            if dt == "ow" and doctype == "Projectbesluit":
                sig["ocd_doctype_proj"] += 1
        # vb uit hits_by_doel (Counter heeft geen .get('_vb') als dict-attr → los ophalen)
        for dt, did, _l, doctype, *_ in links.get(slug, []):
            if doctype == "Omgevingsplan":
                continue
            for k, v in hits_by_doel.get(did, {}).get("_vb", {}).items():
                vb.setdefault("ocd_" + k, v)

        # --- beslisregel ---
        ocd_plan_sterk = sig["ocd_plan_term"] + sig["ocd_fn_plan"] + sig["ocd_extref_plan"] + sig["ocd_combi"]
        ocd_proj_sterk = sig["ocd_proj_term"] + sig["ocd_fn_proj"] + sig["ocd_extref_proj"] + sig["ocd_combi"]
        # kolom 3/4 alleen informatief: komt vooral voor in uitleg-tekst over het Besluit m.e.r.
        grond_plan = sig["ocd_wm_plan"] + sig["ocd_ow_plan"]
        grond_proj = sig["ocd_wm_proj"] + sig["ocd_ow_proj"]

        def beslis(p, q):
            if p and q:
                if p >= 3 * q:
                    return "plan"
                if q >= 3 * p:
                    return "project"
                return "plan+project"
            return "plan" if p else ("project" if q else None)

        soort_ocd, methode_ocd, zek = None, "", None
        s = beslis(ocd_plan_sterk, ocd_proj_sterk)
        if sig["ocd_combi"]:
            s = "plan+project"
        if s:
            soort_ocd, methode_ocd, zek = s, "ocd-tekst-term", 0.85
        else:
            s = beslis(grond_plan, grond_proj)
            if s:
                soort_ocd, methode_ocd, zek = s, "ocd-grondslag", 0.75
            elif sig["ocd_kader"]:
                soort_ocd, methode_ocd, zek = "plan", "ocd-kaderstellend", 0.6
            elif sig["ocd_doctype_plan"] and not sig["ocd_doctype_proj"]:
                soort_ocd, methode_ocd, zek = "plan", "ocd-documenttype", 0.5
            elif sig["ocd_doctype_proj"]:
                soort_ocd, methode_ocd, zek = "project", "ocd-documenttype", 0.5
            elif sig["ocd_beoord"]:
                soort_ocd, methode_ocd, zek = "project", "ocd-mer-beoordelingsbesluit(zwak)", 0.35
        link_zek = max((l[5] for l in links.get(slug, [])), default=None)
        if soort_ocd and link_zek is not None:
            zek = round(zek * min(1.0, float(link_zek) + 0.1), 2)

        # PDF/titel/event-signaal (OCD mer-schema, niet de regeling)
        s_pdf = beslis(sig["pdf_plan"], sig["pdf_proj"])
        s_ev = beslis(sig["titel_plan"] + sig["event_plan"], sig["titel_proj"] + sig["event_proj"])

        # combinatie: sterk > zwak
        kandid = [(soort_ocd, methode_ocd, zek or 0)] if soort_ocd else []
        if s_pdf:
            kandid.append((s_pdf, "mer.document-bestandsnaam", 0.8))
        if s_ev:
            kandid.append((s_ev, "titel/bekendmakingtitel-term", 0.8))
        if kandid:
            soorten = {k[0] for k in kandid if k[2] >= 0.6}
            if len(soorten) > 1:
                eind = "plan+project" if {"plan", "project"} <= soorten or "plan+project" in soorten else sorted(soorten)[0]
                eind_m = "combinatie:" + "+".join(k[1] for k in kandid)
                eind_z = 0.6
            else:
                best = max(kandid, key=lambda k: k[2])
                eind, eind_m, eind_z = best
                if len(kandid) > 1 and len({k[0] for k in kandid}) == 1:
                    eind_m = "+".join(k[1] for k in kandid)
                    eind_z = min(0.95, best[2] + 0.1)
        else:
            eind, eind_m, eind_z = "onbekend", "", None

        h_ins, h_soort = heuristiek(titel, instr)
        oneens = (eind in ("plan", "project") and h_soort in ("plan", "project") and eind != h_soort)
        rows.append({
            "slug": slug, "project_nr": nr, "titel": titel, "bevoegd_gezag": bg,
            "instrument_ocd": instr or "", "gekoppeld": "ja" if links.get(slug) else "nee",
            "regelingen": " || ".join(doel_lbl),
            "soort_ocd_regeling": soort_ocd or "", "methode_ocd_regeling": methode_ocd, "zekerheid_ocd_regeling": zek or "",
            "soort_pdf": s_pdf or "", "soort_titel_event": s_ev or "",
            "soort": eind, "methode": eind_m, "zekerheid": eind_z if eind_z is not None else "",
            "heuristiek_instrument": h_ins, "heuristiek_soort": h_soort, "oneens_met_heuristiek": "ja" if oneens else "",
            "signalen": json.dumps({k: v for k, v in sig.items() if v}, ensure_ascii=False),
            "voorbeeld": " ¦ ".join(f"{k}: {v}" for k, v in list(vb.items())[:3]),
        })

    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / "soort_per_project.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()), delimiter=";")
        w.writeheader()
        w.writerows(rows)

    # ---------- heel OCD (los van koppeling), alleen via trigram-indexen (OR → BitmapOr) ----------
    totaal = {}
    plan_like = ["%planmer%", "%plan-mer%", "%plan-m.e.r%", "%planmilieueffect%", "%plan-milieueffect%"]
    proj_like = ["%projectmer%", "%project-mer%", "%project-m.e.r%", "%besluit-mer%", "%besluit-m.e.r%", "%projectmilieueffect%"]

    def ors(col, pats):
        return "(" + " OR ".join(f"{col} ILIKE '{x}'" for x in pats) + ")"

    try:
        for soort, pats in (("plan", plan_like), ("project", proj_like)):
            cur.execute(f"""SELECT ri.type_plan, count(DISTINCT t.instrument_idn) FROM wro.wro_tekst_object t
                            JOIN wro.ruimtelijk_instrument ri ON ri.idn=t.instrument_idn
                            WHERE {ors('t.inhoud', pats)} GROUP BY 1 ORDER BY 2 DESC""")
            totaal[f"wro_tekst_object_{soort}_per_type_plan"] = cur.fetchall()
            cur.execute(f"SELECT count(DISTINCT instrument_idn) FROM wro.wro_tekst_object t WHERE {ors('t.inhoud', pats)}")
            totaal[f"wro_tekst_object_{soort}"] = cur.fetchone()[0]
            cur.execute(f"""SELECT r.documenttype, count(DISTINCT r.frbr_work) FROM p2p.tekst_element te
                            JOIN p2p.regeling r ON r.frbr_expression=te.regeling_expression
                            WHERE {ors('te.inhoud_plain', pats)} GROUP BY 1 ORDER BY 2 DESC""")
            totaal[f"p2p_{soort}_per_documenttype"] = cur.fetchall()
            cur.execute(f"""SELECT count(DISTINCT r.frbr_work) FROM p2p.tekst_element te
                            JOIN p2p.regeling r ON r.frbr_expression=te.regeling_expression WHERE {ors('te.inhoud_plain', pats)}""")
            totaal[f"p2p_{soort}"] = cur.fetchone()[0]
        cur.execute(f"""SELECT count(DISTINCT instrument_idn) FROM wro.wro_tekst_object t
                        WHERE {ors('t.inhoud', plan_like)} AND {ors('t.inhoud', proj_like)}""")
        totaal["wro_tekst_object_beide_zelfde_element"] = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM wro.wro_bronbestand")
        totaal["wro_bronbestand_rijen"] = cur.fetchone()[0]
    except Exception as e:
        pg.rollback()
        totaal["fout"] = f"overgeslagen ({type(e).__name__}: {e})"
    pg.rollback()
    pg.close()

    res = {"projecten": len(projects), "stats": dict(stats), "gekoppeld": len(linked),
           "wro_ids": len(wro_ids), "ow_works": len(ow_works),
           "doelen_met_tekst": sum(1 for d in wro_ids + ow_works if tekst_geladen.get(d)),
           "doelen_met_mer_hit": sum(1 for d in wro_ids + ow_works if any(k != "_vb" and v for k, v in hits_by_doel.get(d, {}).items())),
           "extref_n": sum(len(v) for v in extref.values()),
           "extref_vb": [(w, x) for w, v in list(extref.items())[:5] for x in v[:2]],
           "totaal": totaal}
    (OUT / "resultaat.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str)[:4000])


if __name__ == "__main__":
    main()
