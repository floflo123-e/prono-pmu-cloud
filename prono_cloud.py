"""Prono PMU - version cloud (GitHub Actions), fonctionne PC eteint.

Toutes les 10 min (9h-23h, heure de Paris) :
  - resultats des paris conseilles deja courus ;
  - si une course avec un cheval tres solide part dans 25 a 55 min, Claude donne le pari final
    (la notification sert de rappel "30 min avant") ;
  - (Quinte+ et chat supprimes le 19/12/2026)
  - chat : repond aux messages envoyes depuis l'appli.
L'etat est relu depuis le canal ntfy (aucun fichier a sauvegarder).

Variables d'environnement : NTFY_TOPIC (secret), CLAUDE_CODE_OAUTH_TOKEN (secret).
Usage : python prono_cloud.py [tick|chat|candidates]
"""
from __future__ import annotations
import datetime as dt
import html
import json
import re
import unicodedata
import os
import shutil
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Paris")
PMU = "https://online.turfinfo.api.pmu.fr/rest/client/1/programme"
NTFY = "https://ntfy.sh"
TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
STAKE = 1.0                 # 1 EUR par cheval en simple place
STAKE_2SUR4 = 3.0           # + un 2 sur 4 a 3 EUR avec les 2 memes chevaux
TAKE_PLACE = 0.18
MIN_RAPPORT = 1.10
HORSES_PER_RACE = 2         # 2 chevaux en simple place : le plus de chances de gagner + le plus gros consensus presse
MIN_P_TOP = 0.70            # course retenue si un cheval a 70 % ou plus d'etre place (pas de limite par jour)
SCAN_AHEAD = 180            # on regarde les courses des 3 prochaines heures a chaque passage
AFTERNOON = (11, 20)        # departs entre 11h et 20h (heure de Paris)
PLAN_FROM_HOUR = 8          # recherche des courses des 8h (avant les courses de 11h)
WINDOW = (25, 44)           # conseil final 25-44 min avant le depart (1 seul rappel cote appli)
SYSTEM = "Tu es Claude, le conseiller hippique personnel de l'utilisateur dans son appli Prono PMU. Réponds uniquement en JSON."
SYSTEM_CHAT = ("Tu es Claude, le conseiller hippique personnel de l'utilisateur dans son appli Prono PMU. "
               "Réponds en français simple, tutoiement, phrases courtes, sans markdown lourd. Sois honnête : "
               "aucun pari n'est sûr, rappelle-le quand c'est utile, sans faire la morale à chaque message.")
WEB_CHAT = (" Tu as WebSearch et WebFetch : sers-t'en vraiment, comme un turfiste sérieux. Dès que la question porte "
            "sur une course, un cheval ou un pari, fais 3 à 6 recherches (pronostics de la presse : Paris-Turf, Equidia, "
            "Geny, Zone-Turf, Turfomania, Tierce Magazine ; non-partants ; forme récente, musique, jockey/driver, "
            "entraîneur, terrain, déferrage) et ouvre avec WebFetch 1 à 3 pages utiles pour lire les vrais pronos. "
            "Croise avec les données PMU fournies (cotes, probabilités), qui priment en cas de conflit. Dans ta réponse, "
            "dis brièvement ce que disent les pronostiqueurs (consensus ou non) et cite tes sources par leur nom. "
            "Pour une simple discussion sans course, ne cherche pas. Reste concis : le message est lu sur un téléphone.")

S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 prono-pmu-cloud/1.0 usage-personnel"


def now():
    return dt.datetime.now(TZ)


def get(url):
    for i in range(3):
        try:
            time.sleep(0.2)
            r = S.get(url, timeout=30)
            if r.status_code in (204, 404):
                return None
            if r.status_code == 200:
                return r.json()
        except (requests.RequestException, ValueError):
            pass
        time.sleep(2 * (i + 1))
    return None


def fmt(d):
    return d.strftime("%d%m%Y")


def start_of(course):
    return dt.datetime.fromtimestamp(course["heureDepart"] / 1000, TZ)


def nb_places(n):
    return 3 if n >= 8 else (2 if n >= 4 else 0)


# ------------------------------------------------------------------ ntfy (etat + publication)
def read_channel(topic=None):
    r = S.get(f"{NTFY}/{topic or TOPIC}/json", params={"poll": "1", "since": "all"}, timeout=30)
    out = []
    for line in r.text.splitlines():
        try:
            m = json.loads(line)
            if m.get("event") == "message":
                m["body"] = json.loads(m.get("message") or "{}")
                out.append(m)
        except ValueError:
            continue
    return sorted(out, key=lambda m: m["time"])


def state():
    """Reconstitue l'etat du jour a partir des messages du canal."""
    today = now().date().isoformat()
    bets, quinte, chat, model, plan = {}, None, [], None, []
    boxes = set()
    for m in read_channel():
        b = m["body"]
        k = b.get("kind")
        if k == "bet":
            bets[b["bet"]["id"]] = b["bet"]
        elif k == "result" and b.get("bet_id") in bets:
            bets[b["bet_id"]].update(statut=b["statut"])
        elif k == "cancel" and b.get("bet_id") in bets:
            bets[b["bet_id"]]["statut"] = "annule"
        elif k == "quinte" and b["quinte"].get("date") == today:
            quinte = b["quinte"]
        elif k == "model" and b.get("date") == today:
            model = b
        elif k == "plan" and b.get("date") == today:
            plan = b.get("courses", [])
        elif k in ("chat_q", "chat_a"):
            chat.append({**b, "time": m["time"]})
        elif k == "chat_ping" and str(b.get("box", "")).isalnum() and 8 <= len(str(b.get("box", ""))) <= 32:
            boxes.add(b["box"])
    todays = {k: v for k, v in bets.items() if v.get("date") == today}
    return todays, quinte, chat, model, boxes, plan


def publish(kind, title, payload, priority=3, topic=None):
    body = json.dumps({"kind": kind, **payload}, ensure_ascii=False, separators=(",", ":"))
    # ntfy transforme en piece jointe au-dela de 4 Ko : on raccourcit le texte au lieu d'echouer
    while len(body.encode()) > 3900 and len(payload.get("text") or "") > 200:
        over = len(body.encode()) - 3900
        payload = {**payload, "text": payload["text"][:-max(over // 2, 40)].rstrip() + "…"}
        body = json.dumps({"kind": kind, **payload}, ensure_ascii=False, separators=(",", ":"))
    if len(body.encode()) > 4000:
        raise ValueError("message trop long")
    title = " ".join(title.split())[:200]
    r = S.post(f"{NTFY}/{topic or TOPIC}", data=body.encode(),
               headers={"Title": title.encode(), "Priority": str(priority), "Tags": "horse"}, timeout=30)
    r.raise_for_status()


# ------------------------------------------------------------------ Claude
def claude_bin():
    if shutil.which("claude"):
        return "claude"
    subprocess.run(["npm", "install", "-g", "--silent", "@anthropic-ai/claude-code"], check=True)
    return "claude"


def ask(prompt, system=SYSTEM, as_json=True, tools="", turns=6):
    extra = ["--allowedTools", tools, "--max-turns", str(turns)] if tools else []
    out = subprocess.run([claude_bin(), "-p", "--output-format", "json", "--tools", tools, *extra, "--system-prompt", system],
                         input=prompt, capture_output=True, text=True, timeout=420)
    if out.returncode != 0:
        raise RuntimeError(out.stderr[-400:] or out.stdout[-400:])
    text = json.loads(out.stdout).get("result", "")
    if not as_json:
        return text.strip()
    a, b = text.find("{"), text.rfind("}")
    return json.loads(text[a:b + 1])


# ------------------------------------------------------------------ calculs de marche
def market_probs(ps):
    q = {p["numPmu"]: (1 / p["dernierRapportDirect"]["rapport"]) ** 0.85 for p in ps}
    s = sum(q.values())
    return {k: v / s for k, v in q.items()}


def place_distribution(q, k):
    out, nums = [], list(q)

    def rec(chosen, prob, rest):
        if len(chosen) == k:
            out.append((tuple(chosen), prob))
            return
        for n in nums:
            if n not in chosen:
                rec(chosen + [n], prob * q[n] / rest, rest - q[n])

    rec([], 1.0, 1.0)
    return out


def place_pool(d, r, c):
    j = get(f"{PMU}/{fmt(d)}/R{r}/C{c}/combinaisons?specialisation=INTERNET")
    for comb in (j or {}).get("combinaisons", []):
        if comb["pariType"] == "E_SIMPLE_PLACE":
            return {x["combinaison"][0]: x["totalEnjeu"] for x in comb["listeCombinaisons"]}
    return {}


def evaluate(d, r, c, ps):
    k = nb_places(len(ps))
    if not k:
        return k, {}
    q = market_probs(ps)
    dist = place_distribution(q, k)
    pool = place_pool(d, r, c)
    total = sum(pool.values())
    cotes = {p["numPmu"]: p["dernierRapportDirect"]["rapport"] for p in ps}
    res = {}
    for n in q:
        p_place = sum(p for s, p in dist if n in s)
        rapports = []
        if pool.get(n):
            net = total * (1 - TAKE_PLACE)
            rapports = [(max(MIN_RAPPORT, 1 + (net - sum(pool.get(x, 0) for x in s)) / (k * pool[n])), p)
                        for s, p in dist if n in s]
        if rapports:
            w = sum(p for _, p in rapports)
            mean = sum(r_ * p for r_, p in rapports) / w
            lo = min(r_ for r_, _ in rapports)
            sig = [r_ for r_, p in rapports if p / w > 0.02]
            hi = max(sig) if sig else mean
        else:
            mean = max(MIN_RAPPORT, 1 + (cotes[n] - 1) * 0.3)
            lo, hi = MIN_RAPPORT, mean * 1.3
        res[n] = {"p_gagnant": round(q[n], 3), "p_place": round(p_place, 3), "rapport_min": round(lo, 2),
                  "rapport_moyen": round(mean, 2), "rapport_max": round(hi, 2)}
    return k, res


def partants(d, r, c, all_=False):
    j = get(f"{PMU}/{fmt(d)}/R{r}/C{c}/participants") or {}
    ps = j.get("participants", [])
    return ps if all_ else [p for p in ps if p.get("statut") == "PARTANT"
                            and (p.get("dernierRapportDirect") or {}).get("rapport", 0) > 0]


def races(d, lo_min, hi_min, all_countries=False):
    prog = (get(f"{PMU}/{fmt(d)}") or {}).get("programme", {})
    t = now()
    for reunion in prog.get("reunions", []):
        if not all_countries and reunion.get("pays", {}).get("code") != "FRA":
            continue
        for course in reunion.get("courses", []):
            st = start_of(course)
            if t + dt.timedelta(minutes=lo_min) <= st <= t + dt.timedelta(minutes=hi_min):
                yield reunion, course


def race_info(d, reunion, course, ps, top=4):
    r, c = reunion["numOfficiel"], course["numOrdre"]
    k, ev = evaluate(d, r, c, ps)
    if not k:
        return None
    best = sorted(ps, key=lambda p: p["dernierRapportDirect"]["rapport"])[:top]
    return {
        "course": f"R{r}C{c}", "r": r, "c": c, "nom": course.get("libelle"),
        "hippodrome": reunion["hippodrome"]["libelleCourt"], "depart": start_of(course).strftime("%H:%M"),
        "depart_ts": course["heureDepart"], "discipline": course.get("discipline"),
        "distance_m": course.get("distance"), "partants": len(ps), "chevaux_payes_en_place": k,
        "terrain": (course.get("penetrometre") or {}).get("intitule"),
        "chevaux": [{"num": p["numPmu"], "nom": p["nom"], "cote": p["dernierRapportDirect"]["rapport"],
                     "tendance_cote_pct": p["dernierRapportDirect"].get("nombreIndicateurTendance"),
                     "musique": p.get("musique"), "jockey_driver": p.get("driver"),
                     "entraineur": p.get("entraineur"), **ev.get(p["numPmu"], {})} for p in best],
    }


BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
_html_cache = {}


def get_html(url):
    if url in _html_cache:
        return _html_cache[url]
    txt = ""
    try:
        r = requests.get(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "fr-FR,fr"}, timeout=25)
        if r.status_code == 200:
            txt = r.text
    except requests.RequestException:
        pass
    _html_cache[url] = txt
    return txt


def slug(x):
    x = unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", x).strip("-")


def src_equidia_pmu(d, r, c):
    """Flux PMU : experts Equidia (fusionnes en 1 source) + autres journaux (Le Parisien, Turfomania, Corse Matin...)."""
    j = get(f"{PMU}/{fmt(d)}/R{r}/C{c}/pronostics-detailles") or {}
    out, eq = {}, {}
    for a in j.get("avis", []):
        nums = [x["numPmu"] for x in a.get("pronostics", []) if x.get("numPmu")]
        if not nums:
            continue
        soc = a.get("societe") or "?"
        if "equidia" in soc.lower():
            for i, n in enumerate(nums):
                eq[n] = eq.get(n, 0) + max(1, 5 - i)
        else:
            out[soc] = nums
    if eq:
        out["Equidia"] = [n for n, _ in sorted(eq.items(), key=lambda x: -x[1])]
    return out


def src_zoneturf(d, course_name):
    """Zone-Turf : son pronostic (5 chevaux) pour chaque course du jour."""
    page = get_html("https://www.zone-turf.fr/pronostics/" + ("" if d == now().date() else "demain/"))
    txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    key = course_name.strip()[:14]  # le PMU coupe parfois le nom (ex. « PRIX JEAN DUMOUCH »)
    m = re.search(re.escape(key) + r"(?:(?!N° Course).){0,450}?Zone-Turf\.fr((?: \d{1,2})+)", txt, re.I) if len(key) >= 6 else None
    return {"Zone-Turf": [int(x) for x in m.group(1).split()][:8]} if m else {}


def consensus(d, r, c, course_name=""):
    """Tous les pronostiqueurs gratuits lisibles automatiquement (Equidia, journaux du flux PMU, Zone-Turf).
    Par cheval : nb de sources qui le citent, points (1er = 5 pts ... 5e et au-dela = 1), nb de fois en 1er.
    Retour : (par_cheval, nb_sources, noms des sources)."""
    sources = {}
    for fn in (lambda: src_equidia_pmu(d, r, c), lambda: src_zoneturf(d, course_name)):  # Geny refuse les robots : non utilise
        try:
            for name, nums in fn().items():
                key = slug(name)
                if key and key not in {slug(k) for k in sources}:
                    sources[name] = nums
        except Exception:
            pass
    out = {}
    for name, nums in sources.items():
        for i, n in enumerate(nums[:8]):
            o = out.setdefault(n, {"cite": 0, "points": 0, "en_1er": 0, "sources": []})
            o["cite"] += 1
            o["points"] += max(1, 5 - i)
            o["en_1er"] += i == 0
            o["sources"].append(name)
    return out, len(sources), sorted(sources)


def pmu_prono(d, r, c):
    """Pronostic officiel du PMU (selection classee, source DATAHIPPIQUE) : {num: rang}. Vide si non publie."""
    j = get(f"{PMU}/{fmt(d)}/R{r}/C{c}/pronostics") or {}
    return {x["num_partant"]: x["rang"] for x in j.get("selection", []) if x.get("num_partant")}


def has_place(course):
    return any(p.get("typePari") in ("E_SIMPLE_PLACE", "SIMPLE_PLACE") for p in course.get("paris", []))


def candidates(d, lo_min, hi_min, max_races=8, top=4):
    found = []
    for reunion, course in races(d, lo_min, hi_min):
        if not has_place(course):
            continue
        ps = partants(d, reunion["numOfficiel"], course["numOrdre"])
        if len(ps) < 4:
            continue
        found.append((min(p["dernierRapportDirect"]["rapport"] for p in ps), reunion, course, ps))
    found.sort(key=lambda x: x[0])
    out = []
    for _, reunion, course, ps in found[:max_races]:
        try:
            info = race_info(d, reunion, course, ps, top)
        except Exception:
            info = None
        if info:
            out.append(info)
    return out


def score4(race):
    """Nombre moyen de chevaux payes parmi les 4 plus surs (max 3)."""
    ps = sorted((h.get("p_place", 0) for h in race["chevaux"]), reverse=True)[:HORSES_PER_RACE]
    return round(sum(ps), 3)


# ------------------------------------------------------------------ etapes
PROMPT_BET = """L'utilisateur joue 2 chevaux en SIMPLE PLACÉ dans cette course ({stake:.0f} € chacun){extra}.
Il recevra ton conseil maintenant, environ 30 minutes avant le départ. Les 2 chevaux sont déjà choisis selon sa règle :
- cheval A : celui qui a la plus grande chance d'être PLACÉ (p_place, 70 % ou plus),
- cheval B : celui qui a le plus gros CONSENSUS des pronostiqueurs (cite = nb de sources sur {nb_avis} : Equidia, journaux de presse, Zone-Turf).
Ne change pas les chevaux : explique simplement chaque choix.
rang_prono_pmu = place du cheval dans le pronostic officiel PMU (1 = favori du PMU, absent = pas dans sa sélection).
p_place = probabilité estimée d'être payé en placé ({k} places payées). Musique : chiffre = place (0 = au-delà de 9), lettre = discipline (a attelé, m monté, p plat, h haies, s steeple), D = disqualifié, T = tombé, A = arrêté.

{data}

Réponds UNIQUEMENT :
{{"chevaux": [{{"num": <numéro A>, "pourquoi": "<1 à 2 phrases, tutoiement>"}}, {{"num": <numéro B>, "pourquoi": "<1 à 2 phrases>"}}],
 "pourquoi": "<1 à 2 phrases sur la course>", "risques": "<1 phrase>"}}"""


def minutes_until(hour):
    t = now()
    return (t.replace(hour=hour, minute=0, second=0, microsecond=0) - t).total_seconds() / 60


def step_plan(d, plan, bets):
    """Toutes les 10 min (8h-20h) : ajoute chaque course francaise 11h-20h ou un cheval a 70 % ou plus d'etre place."""
    if not (PLAN_FROM_HOUR <= now().hour < AFTERNOON[1]):
        return f"plan : {', '.join(p['course'] + ' ' + p['depart'] for p in plan) or '-'}"
    bet_on = {b["course"] for b in bets.values()}
    # anciennes courses choisies avec la regle d'avant (sans p_top) et pas encore jouees : retirees
    old = [p for p in plan if "p_top" not in p and p["course"] not in bet_on]
    plan[:] = [p for p in plan if p not in old]
    lo = max(WINDOW[0], minutes_until(AFTERNOON[0]))
    hi = min(minutes_until(AFTERNOON[1]), SCAN_AHEAD)
    add = []
    if hi > lo:
        taken = {p["course"] for p in plan} | bet_on
        for c in candidates(d, lo, hi, max_races=60, top=HORSES_PER_RACE):
            p_top = max((h.get("p_place", 0) for h in c["chevaux"]), default=0)
            if c["chevaux_payes_en_place"] == 3 and c["course"] not in taken and p_top >= MIN_P_TOP:
                add.append({"course": c["course"], "r": c["r"], "c": c["c"], "hippodrome": c["hippodrome"],
                            "depart": c["depart"], "depart_ts": c["depart_ts"], "score": score4(c),
                            "p_top": round(p_top, 3)})
    if not add and not old:
        return f"rien de nouveau ; plan : {', '.join(p['course'] + ' ' + p['depart'] for p in plan) or '-'}"
    plan[:] = sorted(plan + add, key=lambda p: p["depart_ts"])
    publish("plan", "Courses du jour choisies", {"date": d.isoformat(), "courses": plan, "silent": True}, priority=1)
    return f"plan publie : {', '.join(p['course'] + ' ' + p['depart'] for p in plan) or '-'}"


def find_race(d, r, c):
    prog = (get(f"{PMU}/{fmt(d)}") or {}).get("programme", {})
    for reunion in prog.get("reunions", []):
        if reunion["numOfficiel"] == r:
            for course in reunion.get("courses", []):
                if course["numOrdre"] == c:
                    return reunion, course
    return None, None


def step_bet(d, bets, plan):
    t = now()
    done = {b["course"] for b in bets.values() if b["statut"] != "annule"}
    due = [p for p in plan if p["course"] not in done
           and WINDOW[0] * 60 <= p["depart_ts"] / 1000 - t.timestamp() <= WINDOW[1] * 60]
    if not due:
        return "aucune course prevue dans la fenetre"
    log = []
    for p in due:
        reunion, course = find_race(d, p["r"], p["c"])
        ps = partants(d, p["r"], p["c"]) if course else []
        race = race_info(d, reunion, course, ps, top=len(ps)) if len(ps) >= 4 else None
        if not race:
            log.append(f"{p['course']} : donnees indisponibles")
            continue
        cons, nb_avis, src_names = consensus(d, p["r"], p["c"], course.get("libelle", ""))
        deux4 = any("DEUX_SUR_QUATRE" in (x.get("typePari") or "") for x in course.get("paris", []))
        hs = race["chevaux"]
        top_win = max(hs, key=lambda h: (h.get("p_place", 0), h.get("p_gagnant", 0)))
        rest = [h for h in hs if h["num"] != top_win["num"]]
        ckey = lambda h: (cons.get(h["num"], {}).get("cite", 0), cons.get(h["num"], {}).get("points", 0), h.get("p_place", 0))
        top_cons = max(rest, key=ckey)
        pp = pmu_prono(d, p["r"], p["c"])
        b_src = "presse"
        if not cons.get(top_cons["num"]):  # pas d'Equidia : 1er du pronostic PMU, sinon 2e plus grande chance d'etre place
            in_pmu = [h for h in rest if h["num"] in pp]
            if in_pmu:
                top_cons, b_src = min(in_pmu, key=lambda h: pp[h["num"]]), "pmu"
            else:
                top_cons, b_src = max(rest, key=lambda h: (h.get("p_place", 0), h.get("p_gagnant", 0))), "place"
        sel = [top_win, top_cons]
        for h in sel:
            h["consensus"] = {k: v for k, v in cons.get(h["num"], {"cite": 0, "points": 0, "en_1er": 0}).items() if k != "sources"}
            h["rang_prono_pmu"] = pp.get(h["num"])
        try:
            adv = ask(PROMPT_BET.format(stake=STAKE, extra=(f", plus un 2 SUR 4 à {STAKE_2SUR4:.0f} € avec ces 2 chevaux (gagnant si les 2 finissent dans les 4 premiers)"
                                                           if deux4 else ""), nb_avis=nb_avis, k=race["chevaux_payes_en_place"],
                                        data=json.dumps({**race, "chevaux": sel}, ensure_ascii=False, separators=(",", ":"))))
        except Exception as e:
            adv = {"pourquoi": "", "risques": "", "chevaux": [], "erreur": str(e)[:100]}
        why = {x.get("num"): x for x in adv.get("chevaux", []) if isinstance(x, dict)}
        c2 = top_cons["consensus"]
        roles = [f"🎯 Plus grande chance d'être placé ({top_win['p_place'] * 100:.0f} %).",
                 (f"📰 Consensus des pronostiqueurs : cité par {c2['cite']} source{'s' if c2['cite'] > 1 else ''} sur {nb_avis}"
                  + (f", {c2['en_1er']} fois en 1er." if c2["en_1er"] else ".")) if c2["cite"]
                 else (f"📰 Aucun pronostiqueur : n°1 du pronostic PMU." if b_src == "pmu"
                       else "📰 Aucun pronostiqueur ni pronostic PMU : 2e plus grande chance d'être placé.")]
        picks = [(h, {**why.get(h["num"], {}), "role": roles[i]}) for i, h in enumerate(sel)]
        mins = int((race["depart_ts"] / 1000 - t.timestamp()) // 60)
        nums = " · ".join(f"n°{h['num']} {h['nom']}" for h, _ in picks)
        for i, (h, x) in enumerate(picks):
            bet = {
                "id": f"{d.isoformat()}-{race['course']}-{h['num']}", "date": d.isoformat(),
                "groupe": f"{d.isoformat()}-{race['course']}",
                "course": race["course"], "r": race["r"], "c": race["c"], "nom_course": race["nom"],
                "hippodrome": race["hippodrome"], "depart": race["depart"], "depart_ts": race["depart_ts"],
                "discipline": race["discipline"], "partants": race["partants"],
                "places_payees": race["chevaux_payes_en_place"], "num": h["num"], "cheval": h["nom"],
                "cote": h["cote"], "type_pari": "SIMPLE_PLACE", "type_label": "Simple placé", "mise": STAKE,
                "probabilite": round(h.get("p_place", 0), 2), "p_gagnant": h.get("p_gagnant"),
                "consensus": h.get("consensus"), "role": ["victoire", "consensus"][i],
                "prono_pmu": [n for n, _ in sorted(pp.items(), key=lambda x: x[1])][:8], "rang_pmu": pp.get(h["num"]), "source_b": b_src,
                "sources": src_names, "sources_cheval": cons.get(h["num"], {}).get("sources", []),
                "retour_min": round(h.get("rapport_min", 1.1) * STAKE, 2),
                "retour_max": round(h.get("rapport_max", 1.3) * STAKE, 2),
                "pourquoi": x["role"] + " " + (x.get("pourquoi") or "") + (" " + adv.get("pourquoi", "") if i == 0 else ""),
                "risques": adv.get("risques", ""),
                "plan_b": f"Avec lui dans cette course : {nums}",
                "source": "claude" if x.get("pourquoi") else "modele", "statut": "en_attente",
                "cree_le": t.isoformat(timespec="minutes"), "cree_ts": int(t.timestamp() * 1000), "final": True,
            }
            title = (f"⏰ Départ dans {mins} min · {race['course']} {race['hippodrome']} {race['depart']} · "
                     f"{len(picks)} × SIMPLE PLACÉ {STAKE:.0f} € : " + ", ".join(str(hh["num"]) for hh, _ in picks)
                     + (f" · 2/4 {STAKE_2SUR4:.0f} € : {top_win['num']}-{top_cons['num']}" if deux4 else ""))
            publish("bet", title, {"bet": bet, **({"silent": True} if i else {})}, priority=5 if i == 0 else 1)
        if deux4:
            a, b2 = top_win, top_cons
            bet = {**bet, "id": f"{d.isoformat()}-{race['course']}-2sur4", "num": a["num"], "num2": b2["num"],
                   "cheval": f"{a['nom']} + {b2['nom']}", "cote": 0, "type_pari": "DEUX_SUR_QUATRE", "type_label": "2 sur 4",
                   "mise": STAKE_2SUR4, "probabilite": round(a.get("p_place", 0) * b2.get("p_place", 0), 2), "p_gagnant": None, "consensus": None, "role": "deux_sur_quatre",
                   "retour_min": None, "retour_max": None, "rang_pmu": None, "sources_cheval": [],
                   "pourquoi": f"🔗 2 sur 4 : n°{a['num']} et n°{b2['num']} doivent finir tous les deux dans les 4 premiers.",
                   "risques": "", "plan_b": f"Avec lui dans cette course : {nums}"}
            publish("bet", f"2 sur 4 {STAKE_2SUR4:.0f} € · {race['course']} : {a['num']}-{b2['num']}", {"bet": bet, "silent": True}, priority=1)
        log.append(f"{race['course']} : {len(picks)} places{' + 2 sur 4' if deux4 else ''} publies ({nums})")
    return "; ".join(log)


def step_results(d, bets):
    log, ready = [], {}
    for b in bets.values():
        if b["statut"] != "en_attente" or now().timestamp() < b["depart_ts"] / 1000 + 8 * 60:
            continue
        j = get(f"{PMU}/{fmt(d)}/R{b['r']}/C{b['c']}/rapports-definitifs")
        if not j:
            continue
        rapport = None
        if b.get("type_pari") == "DEUX_SUR_QUATRE":
            want = {str(b["num"]), str(b.get("num2"))}
            for p in j:
                if "DEUX_SUR_QUATRE" in p["typePari"]:
                    for r in p.get("rapports", []):
                        if set(r["combinaison"].split("-")) == want:
                            rapport = r["dividendePourUnEuro"] / 100
                    if rapport:
                        break
        for p in ([] if b.get("type_pari") == "DEUX_SUR_QUATRE" else j):
            if p["typePari"] in ("E_SIMPLE_PLACE", "SIMPLE_PLACE"):
                for r in p.get("rapports", []):
                    if str(b["num"]) in r["combinaison"].split("-"):
                        rapport = r["dividendePourUnEuro"] / 100
                if rapport:
                    break
        ps = partants(d, b["r"], b["c"], all_=True)
        me = next((p for p in ps if p["numPmu"] == b["num"]), {})
        if b.get("num2") is not None:  # 2 sur 4 : rembourse si l'un des 2 ne court pas
            me2 = next((p for p in ps if p["numPmu"] == b["num2"]), {})
            if me2.get("statut") == "NON_PARTANT":
                me = me2
        arrivee = [p["numPmu"] for p in sorted((p for p in ps if p.get("ordreArrivee")), key=lambda p: p["ordreArrivee"])[:5]]
        if me.get("statut") == "NON_PARTANT":
            retour, verdict = b["mise"], "rembourse"
        elif rapport:
            retour, verdict = round(rapport * b["mise"], 2), "gagne"
        else:
            retour, verdict = 0.0, "perdu"
        ready.setdefault(b.get("groupe", b["id"]), []).append((b, {
            "bet_id": b["id"], "statut": verdict, "retour": retour, "gain": round(retour - b["mise"], 2),
            "rapport": rapport, "place": me.get("ordreArrivee"), "arrivee": arrivee}))
    for group, items in ready.items():
        mise = sum(b["mise"] for b, _ in items)
        retour = round(sum(r["retour"] for _, r in items), 2)
        payes = sum(r["statut"] == "gagne" for _, r in items)
        b0 = items[0][0]
        emoji = "✅" if retour > mise else ("↩️" if retour == mise else "❌")
        for i, (b, r) in enumerate(items):
            last = i == len(items) - 1
            title = (f"{emoji} {b0['course']} {b0['hippodrome']} : {payes}/{len(items)} gagnés · "
                     f"{retour:.2f} € pour {mise:.0f} € ({retour - mise:+.2f} €)") if last else f"{b['cheval']} : {r['statut']}"
            publish("result", title, {**r, **({} if last else {"silent": True})}, priority=4 if last else 1)
            b["statut"] = r["statut"]
            log.append(f"resultat {b['id']} : {r['statut']}")
    return log


PROMPT_QUINTE = """Voici le Quinté+ du jour, qui part dans environ {mins} minutes (données PMU en direct, {heure}).
{model}
Partants : numéro, nom, cote, musique, jockey/driver, entraîneur, gains de carrière, nb courses / victoires / places.
{data}

Donne TON pronostic final de 5 chevaux (ordre de préférence). Français simple, tutoiement, honnête sur l'incertitude.
Propose aussi un pari 2 sur 4 (2 chevaux qui doivent finir tous les deux dans les 4 premiers, ordre indifférent) : les 2 chevaux les plus sûrs d'être dans les 4.
Réponds UNIQUEMENT avec : {{"selection": [n1,n2,n3,n4,n5], "base": <n>, "outsider": <n>, "deux_sur_quatre": [a,b], "pourquoi_2sur4": "<1 phrase>", "pourquoi": "<3 à 5 phrases>", "confiance": "<faible|moyenne|bonne>"}}"""


def step_quinte(d, quinte, model):
    if quinte:
        return "quinte deja conseille"
    for reunion, course in races(d, *WINDOW):
        if not any(p.get("typePari") in ("QUINTE_PLUS", "E_QUINTE_PLUS") for p in course.get("paris", [])):
            continue
        r, c = reunion["numOfficiel"], course["numOrdre"]
        ps = partants(d, r, c)
        data = [{"num": p["numPmu"], "nom": p["nom"], "cote": p["dernierRapportDirect"]["rapport"],
                 "musique": p.get("musique"), "jockey_driver": p.get("driver"), "entraineur": p.get("entraineur"),
                 "gains": (p.get("gainsParticipant") or {}).get("gainsCarriere"), "courses": p.get("nombreCourses"),
                 "victoires": p.get("nombreVictoires"), "places": p.get("nombrePlaces")} for p in ps]
        mtxt = ("Analyse statistique du logiciel de l'utilisateur (calculée sur son Chromebook) : "
                + json.dumps(model.get("resume"), ensure_ascii=False)) if model else ""
        mins = int((course["heureDepart"] / 1000 - now().timestamp()) // 60)
        adv = ask(PROMPT_QUINTE.format(mins=mins, heure=now().strftime("%H:%M"), model=mtxt,
                                       data=json.dumps(data, ensure_ascii=False, separators=(",", ":"))))
        t = now()
        q = {"date": d.isoformat(), "nom": course.get("libelle"), "hippodrome": reunion["hippodrome"]["libelleCourt"],
             "course": f"R{r}C{c}", "depart": start_of(course).strftime("%H:%M"), "depart_ts": course["heureDepart"],
             "selection": adv.get("selection"), "base": adv.get("base"), "outsider": adv.get("outsider"),
             "pourquoi": adv.get("pourquoi"), "confiance": adv.get("confiance"),
             "deux_sur_quatre": adv.get("deux_sur_quatre"), "pourquoi_2sur4": adv.get("pourquoi_2sur4"),
             "modele": (model or {}).get("pronostics"), "maj_le": t.strftime("%H:%M"), "cree_ts": int(t.timestamp() * 1000)}
        sel = "-".join(str(x) for x in q["selection"] or [])
        if q["deux_sur_quatre"]:
            sel += " · 2/4 " + "-".join(str(x) for x in q["deux_sur_quatre"])
        publish("quinte", f"⏰ Quinté+ dans {mins} min · {sel} · {q['course']} {q['hippodrome']} {q['depart']}", {"quinte": q}, priority=5)
        return f"quinte publie : {sel}"
    return "pas de quinte dans la fenetre"


def norm(x):
    import unicodedata
    x = unicodedata.normalize("NFD", str(x).lower())
    return "".join(ch for ch in x if ch.isalnum() or ch == " ")


def programme_chat(d, question):
    """Toutes les courses (tous pays) des 5 prochaines heures, en compact,
    + le detail complet des courses citees (RxCy, ou hippodrome et/ou heure ; fautes de frappe tolerees)."""
    import difflib
    import re
    q = norm(question)
    mots = [w for w in q.split() if len(w) >= 4]
    rc = {(int(a), int(b)) for a, b in re.findall(r"r\s*(\d+)\s*c\s*(\d+)", q)}
    heures = {f"{int(h):02d}:{m}" for h, m in re.findall(r"(\d{1,2})\s*[h:]\s*(\d{2})", question.lower())}
    liste, scored = [], []
    for reunion, course in races(d, -30, 300, all_countries=True):
        r, c = reunion["numOfficiel"], course["numOrdre"]
        hippo = reunion["hippodrome"]["libelleCourt"]
        dep = start_of(course).strftime("%H:%M")
        liste.append(f"R{r}C{c} {hippo} ({reunion.get('pays', {}).get('code')}) {dep} {course.get('discipline', '')}")
        h_hit = any(difflib.get_close_matches(w, mots, n=1, cutoff=0.8) for w in norm(hippo).split() if len(w) >= 4)
        score = 3 * ((r, c) in rc) + 2 * (dep in heures) + h_hit
        if score >= 2 or (h_hit and not heures and not rc):
            scored.append((-score, course["heureDepart"], r, c, hippo, dep, reunion, course))
    detail = []
    for _, _, r, c, hippo, dep, reunion, course in sorted(scored, key=lambda x: x[:2])[:2]:
        ps = partants(d, r, c, all_=True)
        detail.append({
            "course": f"R{r}C{c}", "hippodrome": hippo, "pays": reunion.get("pays", {}).get("code"),
            "depart": dep, "nom": course.get("libelle"), "discipline": course.get("discipline"),
            "distance_m": course.get("distance"),
            "places_payees": nb_places(len([p for p in ps if p.get("statut") == "PARTANT"])),
            "chevaux": [{"num": p["numPmu"], "nom": p["nom"], "statut": p.get("statut"),
                         "cote": (p.get("dernierRapportDirect") or p.get("dernierRapportReference") or {}).get("rapport"),
                         "musique": p.get("musique"), "jockey": p.get("driver"),
                         "entraineur": p.get("entraineur")} for p in ps],
        })
    return liste, detail


GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = ("gemini-3.8-flash", "gemini-3.5-flash", "gemini-flash-latest", "gemini-flash-lite-latest")


def day_lines(day, with_arrival=False):
    """Programme compact d'un autre jour (tous pays)."""
    prog = (get(f"{PMU}/{fmt(day)}") or {}).get("programme", {})
    out = []
    for reunion in prog.get("reunions", []):
        for course in reunion.get("courses", []):
            quinte = any("QUINTE" in p.get("typePari", "") for p in course.get("paris", []))
            arr = "-".join(str(x[0]) for x in (course.get("ordreArrivee") or [])[:5]) if with_arrival else ""
            out.append(f"R{reunion['numOfficiel']}C{course['numOrdre']} {reunion['hippodrome']['libelleCourt']} "
                       f"({reunion.get('pays', {}).get('code')}) {start_of(course).strftime('%H:%M')} {course.get('discipline', '')}"
                       f" {course.get('nombreDeclaresPartants', '')}p" + (" QUINTE+" if quinte else "") + (f" arrivee {arr}" if arr else ""))
    return out


def other_days(d, question):
    q = norm(question)
    days = {}
    if "apres demain" in q or "apresdemain" in q:
        days["apres_demain"] = (d + dt.timedelta(days=2), False)
    elif "demain" in q:
        days["demain"] = (d + dt.timedelta(days=1), False)
    if "hier" in q:
        days["hier"] = (d - dt.timedelta(days=1), True)
    return {k: day_lines(v[0], v[1]) for k, v in days.items()}


def gemini_chat(system, prompt):
    if not GEMINI_KEY:
        raise RuntimeError("pas de cle Gemini")
    body = {"system_instruction": {"parts": [{"text": system}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 1500, "temperature": 0.4}}
    err = ""
    for model in GEMINI_MODELS:
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=90)
            if r.status_code == 200:
                parts = r.json()["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                if text:
                    return text
            err = f"{model} {r.status_code}"
        except Exception as e:
            err = f"{model} {e}"
    raise RuntimeError(err)


def chat_topic(box):
    return f"{TOPIC}-c-{box}"


def step_chats(d, bets, quinte, chat, boxes):
    """Chaque compte a son canal de chat prive ; l'ancien chat commun reste gere pour les vieilles versions."""
    log = [step_chat(d, bets, quinte, chat)]
    for box in sorted(boxes):
        topic = chat_topic(box)
        msgs = [{**m["body"], "time": m["time"]} for m in read_channel(topic)
                if m["body"].get("kind") in ("chat_q", "chat_a")]
        log.append(f"{box[:4]}…: {step_chat(d, bets, quinte, msgs, topic)}")
    return " | ".join(log)


def step_chat(d, bets, quinte, chat, topic=None):
    answered = {m.get("reply_to") for m in chat if m.get("kind") == "chat_a"}
    pending = [m for m in chat if m.get("kind") == "chat_q" and m.get("id") not in answered]
    if not pending:
        return "aucun message"
    last = pending[-1]
    ai = last.get("ai") or "claude"
    who = lambda m: "Utilisateur" if m["kind"] == "chat_q" else ("Gemini" if m.get("ai") == "gemini" else "Claude")
    # « Effacer le chat » dans l'appli : on oublie tout ce qui precede (since = ms)
    since = max(now().timestamp() - 12 * 3600, (last.get("since") or 0) / 1000)
    drop = set(last.get("drop") or [])  # messages supprimes un par un dans l'appli
    gone = lambda m: (m.get("id") if m.get("kind") == "chat_q" else "a:" + str(m.get("reply_to"))) in drop
    history = [m for m in chat if m.get("time", 0) > since and not gone(m)][-24:]
    lines = [f"{who(m)} : {m.get('text', '')}" for m in history]
    # ntfy ne garde que 12 h : l'appli joint les derniers messages qu'elle a en memoire
    earlier = [f"{'Utilisateur' if h.get('u') else h.get('ai', 'Claude').capitalize()} : {h.get('t', '')}"
               for h in (last.get("hist") or [])]
    if len(history) <= len(pending) and earlier:
        lines = earlier + lines
    convo = "\n".join(lines)
    question = last.get("text", "")
    liste, detail = programme_chat(d, question)
    ctx = {
        "date": d.isoformat(), "heure": now().strftime("%H:%M"),
        "programme_5h_tous_pays": liste,
        "courses_citees_detail": detail,
        "paris_conseilles_aujourdhui": [{k: b.get(k) for k in ("course", "hippodrome", "depart", "num", "cheval", "type_label",
                                                                 "probabilite", "statut", "pourquoi")} for b in bets.values()],
        "quinte": quinte,
        "favoris_solides_fr_3h": candidates(d, 5, 180, max_races=6),
        **{f"programme_{k}": v for k, v in other_days(d, question).items()},
    }
    me = "Gemini" if ai == "gemini" else "Claude"
    prompt = (f"Contexte (données PMU en direct) :\n{json.dumps(ctx, ensure_ascii=False, separators=(',', ':'))}\n\n"
              f"Conversation (l'utilisateur alterne entre Claude et Gemini : c'est UNE seule conversation, "
              f"reprends-la naturellement, même les réponses de l'autre IA) :\n{convo}\n\n"
              f"Tu es {me}. Réponds au dernier message de l'utilisateur. Si tu conseilles un pari, "
              "indique toujours le type de jeu, la course (RxCy, hippodrome, heure) et le cheval (numéro + nom).")
    system = SYSTEM_CHAT.replace("Tu es Claude", f"Tu es {me}")
    text = None
    if ai == "gemini":
        try:
            text = gemini_chat(system, prompt)
        except Exception as e:
            print(f"gemini: {e}")
            ai = "claude"
            prompt = prompt.replace("Tu es Gemini.", "Tu es Claude (Gemini est indisponible, dis-le en une courte phrase).")
    if text is None:
        try:
            text = ask(prompt, system=SYSTEM_CHAT + WEB_CHAT, as_json=False, tools="WebSearch,WebFetch", turns=16)
        except Exception as e:  # sans reponse, la question serait reposee a chaque passage
            print(f"chat: {e}")
            text = "Désolé, je n'ai pas pu répondre cette fois (erreur du serveur). Repose ta question dans une minute."
    publish("chat_a", f"💬 {'Gemini' if ai == 'gemini' else 'Claude'} : " + text[:80],
            {"reply_to": last["id"], "text": text[:3500], "ai": ai, "ts": int(now().timestamp() * 1000)}, priority=4, topic=topic)
    return f"reponse envoyee ({ai})"


def main(mode):
    if not TOPIC:
        sys.exit("NTFY_TOPIC manquant")
    d = now().date()
    if mode == "candidates":
        print(json.dumps(candidates(d, 5, 360), ensure_ascii=False, indent=1))
        return
    bets, quinte, chat, model, boxes, plan = state()
    log = []
    for name, fn in (("resultats", lambda: step_results(d, bets)),
                     ("plan", lambda: step_plan(d, plan, bets) if mode == "tick" else "-"),
                     ("pari", lambda: step_bet(d, bets, plan) if mode == "tick" else "-")):  # Quinte+ supprime (19/12)
        try:
            log.append(f"{name}: {fn()}")
        except Exception as e:  # une etape en echec ne bloque pas les autres
            log.append(f"{name}: ERREUR {e}")
    print("\n".join(log))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "tick")
