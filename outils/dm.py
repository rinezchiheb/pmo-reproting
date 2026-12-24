"""Pilote PMO Reporting en ligne de commande, pour l'agent « delivery-manager » (.claude/agents/delivery-manager.md).

Passe par l'API de l'outil, avec le compte de connexion de l'équipe : mêmes chiffres qu'à l'écran, rien n'est recalculé
(sauf le mot de la météo, même règle que app/attention.py). Aucune dépendance : Python 3.10 ou plus récent suffit.

    python outils/dm.py configurer            une fois, dans un terminal : adresse, identifiant, mot de passe, code admin
    python outils/dm.py statut                le point du jour
    python outils/dm.py --help                toutes les commandes

Écritures (affectations, congés, présences, jours off, jalons, sprint, macro-chiffrage) : en deux temps, toujours.
Sans --confirmer, la commande n'écrit rien : elle affiche l'avant / après et un code. Le code dépend de la modification
et de l'état en base : si l'un des deux a changé entre-temps, il est refusé.

Accès : variables PMO_URL, PMO_USERNAME, PMO_PASSWORD, PMO_ADMIN_CODE, sinon ~/.pmo-agent/config.json. Jamais dans le dépôt.
"""
from __future__ import annotations

import argparse
import copy
import getpass
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

DEFAULT_URL = "https://pmo-reporting.ivs-mon-hp.az2.be-ys.net"
HOME = Path(os.getenv("PMO_AGENT_HOME") or Path.home() / ".pmo-agent")
AUTHOR = "Agent delivery manager"
COOKIE = "pmo_session"
SIDES = (("dev", "DEV"), ("qa", "QA"))
RAPPORTS = {"daily": "daily-new-feat.pptx", "artsync": "artsync.pptx", "bugs": "bugs-anomalies.pptx",
            "recap": "sprint-recap.pptx", "cadrage": "cadrage.pptx", "excel": "reporting-tasks.xlsx"}


class Erreur(Exception):
    """Message destiné à la personne ; la commande s'arrête avec le code 1."""


# ---------------------------------------------------------------- accès
def config() -> dict[str, str]:
    path = HOME / "config.json"
    c = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for k in ("url", "username", "password", "admin_code"):
        c[k] = os.getenv(f"PMO_{k.upper()}") or c.get(k) or ""
    c["url"] = (c["url"] or DEFAULT_URL).rstrip("/")
    u = urlsplit(c["url"])
    if u.scheme != "https" and u.hostname not in ("localhost", "127.0.0.1"):
        raise Erreur("Adresse refusée : https obligatoire, sauf en local (le mot de passe y est envoyé).")
    return c


def _private(path: Path, text: str) -> None:
    """Fichier lisible par son seul propriétaire (sous Windows : droits du dossier personnel)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)


class _SansRedirection(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Client:
    def __init__(self) -> None:
        self.c = config()
        self.opener = urllib.request.build_opener(_SansRedirection)
        self.session = HOME / "session.json"
        try:
            s = json.loads(self.session.read_text(encoding="utf-8"))
            self.token = s["token"] if s.get("url") == self.c["url"] and s.get("user") == self.c["username"] else ""
        except (OSError, ValueError, KeyError):
            self.token = ""

    def _send(self, method: str, path: str, body: Any = None, headers: dict | None = None):
        h = {"Accept": "application/json", "Origin": self.c["url"], **(headers or {})}
        if self.token:
            h["Cookie"] = f"{COOKIE}={self.token}"
        data = None
        if body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(self.c["url"] + path, data=data, method=method, headers=h)
        try:
            with self.opener.open(req, timeout=180) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()
        except OSError as e:
            raise Erreur(f"Outil injoignable ({self.c['url']}) : {getattr(e, 'reason', e)}. Vérifier le VPN ou le réseau.") from e

    def login(self) -> None:
        if not self.c["username"] or not self.c["password"]:
            raise Erreur("Compte non configuré. La personne lance elle-même, dans un terminal : python outils/dm.py configurer")
        self.token = ""
        st, h, raw = self._send("POST", "/api/auth/login",
                                {"username": self.c["username"], "password": self.c["password"], "remember": False})
        if st != 200:
            raise Erreur(f"Connexion refusée : {_message(st, raw)}")
        m = next((m for v in h.get_all("Set-Cookie") or [] if (m := re.match(rf"{COOKIE}=([^;]+)", v))), None)
        if not m:
            raise Erreur("Connexion sans session : réponse inattendue du serveur.")
        self.token = m.group(1)
        _private(self.session, json.dumps({"url": self.c["url"], "user": self.c["username"], "token": self.token}))

    def call(self, method: str, path: str, body: Any = None, headers: dict | None = None):
        """Réponse (en-têtes, octets) ; se reconnecte une fois si la session a expiré."""
        if not self.token:
            self.login()
        st, h, raw = self._send(method, path, body, headers)
        if st in (401, 303):
            self.login()
            st, h, raw = self._send(method, path, body, headers)
        if st != 200:
            raise Erreur(_message(st, raw))
        return h, raw

    def get(self, path: str, **params: Any) -> Any:
        q = urlencode({k: v for k, v in params.items() if v})
        return json.loads(self.call("GET", path + (f"?{q}" if q else ""))[1])

    def write(self, method: str, path: str, body: Any, headers: dict | None = None) -> Any:
        return json.loads(self.call(method, path, body, headers)[1])


def _message(status: int, raw: bytes) -> str:
    try:
        d = json.loads(raw)
        txt = str(d.get("error") or d.get("detail") or "")
        txt += "".join(f"\n- {e.get('path')} : {e.get('msg')}" for e in d.get("errors") or [])
    except (ValueError, AttributeError):
        txt = ""
    return txt or f"erreur {status}"


# ---------------------------------------------------------------- mise en forme
def n(x: Any, d: int = 1) -> str:
    if x is None:
        return "?"
    s = f"{float(x):.{d}f}".rstrip("0").rstrip(".") if d else f"{float(x):.0f}"
    return ("0" if s in ("-0", "") else s).replace(".", ",")


def j(iso: str | None) -> str:
    return f"{iso[8:10]}/{iso[5:7]}" if iso else "?"


def ouvres(a: str, b: str) -> int:
    """Jours ouvrés (lundi à vendredi) dans ]a, b] ; négatif si b est passé."""
    x, y = date.fromisoformat(a).toordinal(), date.fromisoformat(b).toordinal()
    k = sum(date.fromordinal(d).weekday() < 5 for d in range(min(x, y) + 1, max(x, y) + 1))
    return k if y >= x else -k


def meteo(raf: float, capa: float | None, late: int, jalon: str | None, today: str, ouvertes: int, th: dict) -> str:
    """Mot de la météo d'un côté : même règle que app/attention.py (weather, side_stats)."""
    if jalon and today > jalon:
        return "soldé" if raf < 0.005 and not ouvertes else "reste non soldé"
    late = late if th.get("late", True) else 0
    if raf < 0.005 and not late:
        return "maîtrisé"
    if capa is None and not late:
        return "capacité inconnue"
    pct = None if capa is None else 100 * raf / capa if capa > 0.005 else float("inf")
    if pct is not None and pct > th.get("over", 100):
        return "hors capacité"
    return "sous tension" if late or (pct is not None and pct >= th.get("tension", 80)) else "maîtrisé"


def cote(r: dict) -> str | None:
    """Côté DEV / QA d'une tâche ; relevés anciens, sans « side » : déduit du type de charge (comme app/history.py)."""
    return r["side"] if "side" in r else {"DEV": "dev", "ANO": "dev", "QA": "qa"}.get(r.get("type_charge") or "")


def codes(r: dict) -> set[str]:
    return {a.get("code") for a in r.get("alerts") or []}


def entete(m: dict) -> str:
    t = m["today"]
    jal = lambda iso: f"{j(iso)} ({ouvres(t, iso):+d} j ouvrés)" if iso else "non défini"
    return (f"{m['sprint']} au {j(t)} | Freeze Code {jal(m.get('freeze_code'))} | fin de test {jal(m.get('fin_test'))}"
            f"\nDonnées lues le {(m.get('generated_at') or '?').replace('T', ' à ')}" + (" (image d'un jour passé)" if m.get("as_of") else ""))


# ---------------------------------------------------------------- lectures
def ctx(a) -> dict[str, Any]:
    return {"day": a.jour, "sprint": a.sprint}


def garde(a, xs: list[dict], key: str = "chantier") -> list[dict]:
    if not a.chantier:
        return xs
    return [x for x in xs if x.get(key) == a.chantier]


def essaye(fn, *args, **kw):
    """(données, None) ou (None, message) : une source en panne ne cache pas les autres."""
    try:
        return fn(*args, **kw), None
    except Erreur as e:
        return None, str(e)


def verifie_chantier(a, noms: set[str]) -> None:
    if a.chantier and a.chantier not in noms:
        a.chantier = choisir(a.chantier, noms, "chantier")


def cmd_etat(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/health")
    lignes = [f"Outil {cl.c['url']} : {d['status']}, " + (f"tâches lues le {d['generated_at'].replace('T', ' à ')}" if d.get("generated_at") else "tâches pas encore lues depuis son démarrage")]
    for k, v in (d.get("sources") or {}).items():
        mot = {True: "répond", False: f"EN ÉCHEC depuis {v.get('since')}, dernière lecture réussie {v.get('last_ok') or 'aucune'}"}
        lignes.append(f"- {k} : {mot.get(v.get('ok'), 'pas encore appelé')}")
    return d, "\n".join(lignes)


def cmd_statut(cl: Client, a) -> tuple[Any, str]:
    t = cl.get("/api/reporting-tasks", **ctx(a))
    m, rows = t["meta"], t["rows"]
    noms = {r["chantier"] for r in rows}
    verifie_chantier(a, noms)
    tp, e1 = essaye(cl.get, "/api/tempo", **ctx(a))
    att, e2 = essaye(cl.get, "/api/attention", **ctx(a))
    lv, e3 = essaye(cl.get, "/api/livraisons", **ctx(a))
    out, txt = {"meta": m, "chantiers": {}, "manques": [e for e in (e1, e2, e3) if e]}, [entete(m)]
    for nom, e in (("Tempo (capacité)", e1), ("points d'attention", e2), ("livraisons", e3)):
        if e:
            txt.append(f"ATTENTION, {nom} indisponible : {e}")
    for ch in sorted([a.chantier] if a.chantier else noms, key=lambda c: (c.startswith("("), c.lower())):
        rs = [r for r in rows if r["chantier"] == ch]
        c = next((x for x in (tp or {}).get("chantiers", []) if x["chantier"] == ch), {})
        o: dict[str, Any] = {}
        txt.append(f"\n## {ch} : {sum(r['done'] for r in rs)}/{len(rs)} tâches finies")
        for sd, lab in SIDES:
            mine = [r for r in rs if cote(r) == sd]
            if not mine:
                continue
            open_ = [r for r in mine if not r["done"]]
            raf = sum(r.get(f"raf_{sd}") or 0 for r in mine)
            capa = (c.get(f"capa_real_{sd}") or 0.0) if tp else None
            late = sum(bool(codes(r) & {"RETARD", "BLOQUEE"}) for r in open_)
            ms = (m.get("exceptions") or {}).get(ch, {}).get("freeze_code" if sd == "dev" else "fin_test") or m.get("freeze_code" if sd == "dev" else "fin_test")
            mot = meteo(raf, capa, late, ms, m["today"], len(open_), m.get("meteo") or {})
            o[sd] = {"meteo": mot, "raf": round(raf, 2), "capacite_restante": capa, "ecart": None if capa is None else round(capa - raf, 2),
                     "ouvertes": len(open_), "retard_ou_bloquees": late, "jalon": ms}
            txt.append(f"- {lab} : {mot.upper()} | reste à faire {n(raf)} JH | capacité restante {n(capa)} JH | écart "
                       f"{n(o[sd]['ecart'])} JH | {len(open_)} ouvertes, {late} en retard ou bloquées | jalon {j(ms)}")
        fs = [f for f in (lv or {}).get("feats", []) if f["chantier"] == ch]
        if fs:
            par: dict[str, int] = {}
            for f in fs:
                par[f["prevision"]["label"]] = par.get(f["prevision"]["label"], 0) + 1
            txt.append("- FEAT : " + ", ".join(f"{v} {k.lower()}" for k, v in par.items()))
        pts = (att or {}).get("chantiers", {}).get(ch, [])
        txt += _points(pts, (att or {}).get("groupes") or {})
        out["chantiers"][ch] = {**o, "feats": fs, "attention": pts}
    if att and att.get("prev_day"):
        txt.append(f"\n[NOUVEAU] = apparu ou aggravé depuis le relevé du {j(att['prev_day'])}")
    return out, "\n".join(txt)


def _points(pts: list[dict], groupes: dict) -> list[str]:
    out, cur = [], object()
    for p in pts:
        if p.get("groupe") != cur:
            cur = p.get("groupe")
            out.append(f"  {groupes.get(cur, 'Rien à signaler')} :")
        out.append(f"  - {'[NOUVEAU] ' if p.get('nouveau') else ''}{'(critique) ' if p['lvl'] == 'red' else ''}{p['titre']}{p['texte']}")
    return out


def cmd_livraisons(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/livraisons", **ctx(a))
    verifie_chantier(a, {f["chantier"] for f in d["feats"]})
    d["feats"] = garde(a, d["feats"])
    txt = [entete(d["meta"])] + ([] if d["conges"] else ["ATTENTION : Tempo illisible, dates calculées sans les congés."])
    for f in d["feats"]:
        p = f["prevision"]
        fin = f"terminée le {j(f['reelle'])}" if f["reelle"] else f"prévue {'au-delà du ' if f['far'] else 'le '}{j(f['prevue'])}" if f["prevue"] else "sans date prévue"
        marge = f", marge ±{f['marge']} j" if f.get("marge") else ""
        txt.append(f"- {f['key']} {f['name']} [{f['chantier']}] : {p['label'].upper()} ({p['detail']}) | {fin}, planifiée le {j(f['planned'])}"
                   f"{marge} | RAF DEV {n(f['dev']['raf'])} QA {n(f['qa']['raf'])} JH"
                   f"{' | à replanifier : ' + f['planif']['detail'] if f['replanifier'] else ''}{' | ' + ' ; '.join(f['notes']) if f['notes'] else ''}")
    return d, "\n".join(txt)


def cmd_capacite(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/tempo", **ctx(a))
    verifie_chantier(a, {c["chantier"] for c in d["chantiers"]})
    ps = [p for p in d["people"] if not a.chantier or a.chantier in (p.get("affectation") or {}) or a.chantier in (p.get("sujets") or {})]
    txt = [entete(d["meta"]), "DEV et QA ne s'additionnent pas. Capacité restante jusqu'au jalon du profil, en JH."]
    for p in sorted(ps, key=lambda p: (p.get("profile") or "", p["name"])):
        prof = p.get("profile")
        raf = p.get(f"raf_{prof}") if prof in ("dev", "qa") else None
        capa, autre = p.get("capa_real"), p.get("raf_qa" if prof == "dev" else "raf_dev") or 0
        aff = ", ".join(f"{c} {n(v, 0)} %" for c, v in (p.get("affectation") or {}).items()) or "aucune"
        etat = "" if raf is None or capa is None else (" | SURCHARGE" + (f" {n(100 * raf / capa, 0)} %" if capa > 0.05 else ", aucune capacité restante")) if raf > capa + 0.005 else " | sans charge" if raf < 0.005 and capa > 0.05 else ""
        txt.append(f"- {p['name']} ({p.get('label')}) : charge {n(raf, 2)} JH pour {n(capa, 2)} JH restants{etat} | affectation {aff} ({p.get('affectation_src', 'hors équipe')})"
                   + (f" | {n(p['missing_h'])} h non saisies" if (p.get("missing_h") or 0) > 0.01 else "")
                   + (f" | absences à venir {n(p['absence_future_jh'])} JH" if p.get("absence_future_jh") else "")
                   + (f" | hors profil {n(autre)} JH" if autre > 0.005 and prof in ("dev", "qa") else ""))
    for x in d.get("affectations_inconnues") or []:
        txt.append(f"ATTENTION : {x['personne']} est affecté(e) à {x['part']} % sur « {x['chantier']} », chantier inconnu de l'outil.")
    return d, "\n".join(txt)


def cmd_taches(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/reporting-tasks", **ctx(a))
    verifie_chantier(a, {r["chantier"] for r in d["rows"]})
    rs = [r for r in garde(a, d["rows"]) if a.toutes or not r["done"]]
    if a.personne:
        who = choisir(a.personne, {r["assignee"] for r in d["rows"] if r["assignee"]}, "personne")
        rs = [r for r in rs if r["assignee"] == who]
    if a.feat:
        rs = [r for r in rs if a.feat.lower() in (r["feat_key"].lower(), r["feat"].lower()) or a.feat.lower() in r["feat"].lower()]
    if a.alerte:
        rs = [r for r in rs if codes(r) & {x.upper() for x in a.alerte}]
    rs.sort(key=lambda r: (r["due"] or "9999", r["key"]))
    txt = [entete(d["meta"]), f"{len(rs)} tâche(s){'' if a.toutes else ' ouverte(s)'}"]
    for r in rs[:a.max]:
        al = ", ".join(x["label"] for x in r["alerts"])
        txt.append(f"- {r['key']} {r['type']} « {r['summary']} » | {r['status']} | {r['assignee'] or 'non assignée'} | échéance {j(r['due'])}"
                   f" | RAF {n(r['raf_hj'], 2)} JH, consommé {n(r['spent_hj'], 2)}, estimé {n(r['estim_hj'], 2)} | {r['feat']}{' | ' + al if al else ''}")
    if len(rs) > a.max:
        txt.append(f"… {len(rs) - a.max} de plus (--max).")
    return {"meta": d["meta"], "rows": rs}, "\n".join(txt)


def cmd_anomalies(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/anomalies", **ctx(a))
    verifie_chantier(a, {x["chantier"] for x in d["items"]} | set(d["ref"]))
    xs = garde(a, d["items"])
    op = [x for x in xs if not x["done"]]
    dev = sum(v["dev_spent"] for c, v in d["ref"].items() if not a.chantier or c == a.chantier)
    cout = sum(x["spent_hj"] or 0 for x in xs)
    txt = [entete(d["meta"]), f"{len(xs)} anomalies ({sum(x['type_charge'] == 'BUG' for x in xs)} bogues), {len(op)} ouvertes, "
           f"{n(cout)} JH consommés" + (f", soit {n(100 * cout / dev, 0)} % du temps de développement" if dev > 0.05 else "")]
    for x in sorted(op, key=lambda x: x.get("created") or "9999"):
        age = f"ouverte depuis {ouvres(x['created'], d['today'])} j ouvrés" if x.get("created") else "date de création inconnue"
        txt.append(f"- {x['key']} [{x['chantier']}] « {x['summary']} » | {x['status']} | priorité {x['priority'] or '?'} | {x['assignee'] or 'non assignée'}"
                   f" | {age} | RAF {n(x['raf_hj'], 2)} JH")
    return {**d, "items": xs}, "\n".join(txt)


def cmd_recette(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/recette", **ctx(a))
    if not d.get("available"):
        return d, f"Recette indisponible : {d.get('reason')}"
    verifie_chantier(a, {c["chantier"] for c in d["by_chantier"]})
    txt = [entete(d["meta"])] + (["Jour reconstitué depuis les exécutions AIO (pas de relevé)."] if d.get("reconstructed") else [])
    lab = {s["key"]: s["label"] for s in d["statuses"]}
    for c in garde(a, d["by_chantier"]):
        txt.append(f"- {c['chantier']} : {c['cases']} cas, {n(c['exec_pct'], 0)} % déroulés, {n(c['pass_pct'], 0)} % de réussite | "
                   + ", ".join(f"{v} {lab[k].lower()}" for k, v in c["by_status"].items() if v)
                   + (f" | {c['stories_without']} US sans cas de test" if c["stories_without"] else ""))
    return d, "\n".join(txt)


def cmd_scrum(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/scrum-events", **ctx(a))
    tot: dict[int, list[float]] = {}
    for _, i, cat, _, h in d["facts"]:
        if cat != "absence":
            t = tot.setdefault(i, [0.0, 0.0])
            t[0] += h if cat == "scrum" else 0
            t[1] += h
    s, w = sum(t[0] for t in tot.values()), sum(t[1] for t in tot.values())
    txt = [entete(d["meta"]), f"Scrum events DEV et QA : {n(100 * s / w) if w else '?'} % du temps travaillé, objectif {n(d['target'])} %"]
    for i, (x, y) in sorted(tot.items(), key=lambda kv: -kv[1][0] / (kv[1][1] or 1)):
        txt.append(f"- {d['people'][i]['name']} : {n(100 * x / y) if y else '?'} % ({n(x)} h sur {n(y)} h)")
    return d, "\n".join(txt)


def cmd_cadrage(cl: Client, a) -> tuple[Any, str]:
    q = urlencode({k: v for k, v in {**ctx(a), "chantier": a.chantier}.items() if v})
    d = cl.write("POST", "/api/cadrage" + (f"?{q}" if q else ""), {})  # calcul seulement : rien n'est enregistré
    txt = [entete(d["meta"])]
    for k, lab in (("ready", "Préalable"), ("macro", "Macro-chiffrage"), ("test", "Test et développement"), ("load", "Charge et capacité")):
        txt += [f"- {lab} : {x}" for x in d["messages"].get(k, [])]
    for f in d["feats"]:
        txt.append(f"  {f['key']} {f['name']} [{f['chantier']}] : macro {n(f['macro'])} JH, actualisé {n(f['updated'])} JH ({f['macro_state']['word']})"
                   f" | test/dev {n(f['test_ratio'], 0)} % ({f['test_state']['word']})")
    return d, "\n".join(txt)


def cmd_historique(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/history", **ctx(a), chantier=a.chantier)
    txt = [d["sprint"]]
    for x in d["days"]:
        txt.append(f"- {j(x['day'])} : RAF DEV {n(x['raf_dev'])} QA {n(x['raf_qa'])} JH | {x['done']}/{x['total']} finies | {x['late']} en retard")
    return d, "\n".join(txt)


def cmd_sprints(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/sprints")
    txt = []
    for s in d["sprints"]:
        txt.append(f"- {s['sprint']} (--sprint {s['sprint_start']}, relevés du {j(s['first_day'])} au {j(s['last_day'])}){' EN COURS' if s['current'] else ''} : "
                   f"{s['done']}/{s['tasks']} tâches, {s['us_done']}/{s['us']} US | reste DEV {n(s['raf_dev'])} QA {n(s['raf_qa'])} JH | dérive DEV {n(s['drift_dev'], 0)} %"
                   f" QA {n(s['drift_qa'], 0)} % | {s['anos']} anomalies, {s['anos_open']} ouvertes | correction {n(s['fix_pct'], 0)} % du DEV")
    return d, "\n".join(txt)


def cmd_jours(cl: Client, a) -> tuple[Any, str]:
    d = cl.get("/api/days", sprint=a.sprint)
    return d, f"{d['sprint']} : " + (", ".join(x["day"] for x in d["days"]) or "aucun relevé")


def cmd_parametres(cl: Client, a) -> tuple[Any, str]:
    if a.modifications:
        h = cl.get("/api/settings/history", limit=a.max)["history"]
        return h, "\n".join(f"- {x['at'].replace('T', ' ')} par {x['by']} : " + " ; ".join(
            f"{c['path']} : {_v(c.get('before'))} → {_v(c.get('after'))}" for c in x["changes"]) for x in h)
    p = cl.get("/api/settings")
    s, t = p["data"].get("sprint") or {}, p["data"].get("tempo") or {}
    vue = {"version": p["meta"].get("version"), "modifiable": p["editable"], "sprint": s,
           "chantiers": [c.get("name") for c in p["data"].get("chantiers") or []],
           **{k: t.get(k) for k in ("affectations", "presences", "conges", "alternants", "jours_off")}, "meteo": p["data"].get("meteo")}
    return vue, json.dumps(vue, ensure_ascii=False, indent=1)


def cmd_api(cl: Client, a) -> tuple[Any, str]:
    parts = urlsplit(a.chemin)
    if parts.scheme or parts.netloc or not parts.path.startswith("/api/") or ".." in unquote(parts.path):
        raise Erreur("Chemin attendu : /api/… (lecture seule).")
    raw = cl.call("GET", a.chemin)[1]
    try:
        d = json.loads(raw)
    except ValueError:
        raise Erreur("Réponse qui n'est pas du JSON : pour un rapport, utiliser la commande rapport.")
    return d, json.dumps(d, ensure_ascii=False, indent=1)


def cmd_rapport(cl: Client, a) -> tuple[Any, str]:
    if a.chantier and a.type not in ("cadrage", "excel"):
        raise Erreur(f"Le rapport {a.type} couvre tous les chantiers : --chantier ne vaut que pour cadrage et excel.")
    if a.chantier:
        verifie_chantier(a, {r["chantier"] for r in cl.get("/api/reporting-tasks", **ctx(a))["rows"]})
    q = urlencode({k: v for k, v in {**ctx(a), "chantier": a.chantier}.items() if v})
    path = f"/api/{RAPPORTS[a.type]}" + (f"?{q}" if q else "")
    h, raw = cl.call("POST", path, {}) if a.type == "cadrage" else cl.call("GET", path)
    if raw[:2] != b"PK":
        raise Erreur("Le fichier reçu n'est pas un document Office : rien n'a été enregistré.")
    cd = h.get("Content-Disposition") or ""
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="([^"]+)"', cd)
    nom = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", unquote(m.group(1)) if m else RAPPORTS[a.type])
    dest = Path(a.dossier).resolve() / nom
    dest.parent.mkdir(parents=True, exist_ok=True)
    k = 2
    while dest.exists():  # un rapport déjà produit n'est jamais écrasé (il a pu être retouché)
        dest = dest.with_name(f"{Path(nom).stem} ({k}){Path(nom).suffix}")
        k += 1
    dest.write_bytes(raw)
    return {"fichier": str(dest)}, f"Rapport enregistré : {dest} ({len(raw) // 1024} Ko)"


# ---------------------------------------------------------------- écritures (deux temps)
def choisir(txt: str, noms: set[str], quoi: str) -> str:
    """Nom exact de l'outil : tel quel, sinon le seul qui contient le texte ; ambigu ou inconnu : refusé."""
    if txt in noms:
        return txt
    hits = sorted(x for x in noms if txt.strip().lower() in x.lower())
    if len(hits) == 1:
        return hits[0]
    raise Erreur(f"Nom de {quoi} {'ambigu' if hits else 'inconnu'} : « {txt} ». Possibles : {', '.join(hits or sorted(noms))}")


def jour(v: str) -> str:
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("date attendue : AAAA-MM-JJ")


def _v(x: Any) -> str:
    return "(vide)" if x in (None, "", [], {}) else json.dumps(x, ensure_ascii=False)


def _plat(v: Any, p: str = "") -> dict[str, Any]:
    if isinstance(v, dict) and v and not re.search(r"\.(affectations|presences)\.", p):
        return {k2: x2 for k, x in v.items() for k2, x2 in _plat(x, f"{p}.{k}" if p else k).items()}
    return {p: v}


def _ecarts(a: dict, b: dict) -> list[tuple[str, Any, Any]]:
    x, y = _plat(a), _plat(b)
    return [(k, x.get(k), y.get(k)) for k in sorted(set(x) | set(y)) if x.get(k) != y.get(k) and (x.get(k) or y.get(k))]


def _ligne(k: str, x: Any, y: Any) -> list[str]:
    """Une modification en clair ; dans une liste (congés, jours off, échéances propres), seulement ce qui bouge."""
    if isinstance(x or y, list):
        x, y = x or [], y or []
        return [f"- {k}, retiré : {_v(i)}" for i in x if i not in y] + [f"- {k}, ajouté : {_v(i)}" for i in y if i not in x]
    return [f"- {k} : {_v(x)} → {_v(y)}"]


def _deux_temps(cl: Client, a, etat: Any, avant: dict, apres: dict, envoyer, alerte: str = "") -> tuple[Any, str]:
    ch = _ecarts(avant, apres)
    if not ch:
        return {"changements": []}, "Rien à changer : l'outil a déjà ces valeurs."
    lignes = [z for c in ch for z in _ligne(*c)]
    code = hashlib.sha256(json.dumps([cl.c["url"], etat, ch], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]
    data = {"cible": cl.c["url"], "changements": [{"chemin": k, "avant": x, "apres": y} for k, x, y in ch], "code": code}
    if a.confirmer is None:
        return {**data, "ecrit": False}, "\n".join([f"PROPOSITION, rien n'est écrit. Cible : {cl.c['url']}", *lignes, *([alerte] if alerte else []),
                                                     f"Après accord de la personne : même commande avec --confirmer {code}"])
    if a.confirmer != code:
        raise Erreur("Code de confirmation refusé : la modification ou les données de l'outil ne sont plus celles qui ont été montrées. "
                     "Rien n'est écrit. Relancer sans --confirmer et redemander l'accord.")
    envoyer()
    return {**data, "ecrit": True}, "\n".join(["ENREGISTRÉ, effet immédiat pour toute l'équipe :", *lignes])


def _parametres(cl: Client, a, modifier, alerte: str = "") -> tuple[Any, str]:
    p = cl.get("/api/settings")
    if not p["editable"]:
        raise Erreur(f"Paramètres en lecture seule : {p['reason']}")
    apres = copy.deepcopy(p["data"])
    modifier(apres)

    def envoyer() -> None:
        if not cl.c["admin_code"]:
            raise Erreur("Code administrateur absent : la personne relance elle-même « python outils/dm.py configurer », ou fait la modification dans la page Paramètres.")
        cl.write("PUT", "/api/settings", {"data": apres, "by": AUTHOR}, {"X-Admin-Code": cl.c["admin_code"]})
    return _deux_temps(cl, a, p["meta"].get("version"), p["data"], apres, envoyer, alerte)


def _personne(cl: Client, txt: str) -> str:
    return choisir(txt, {p["name"] for p in cl.get("/api/people")["people"]}, "personne")


def _chantier(d: dict, txt: str) -> str:
    return choisir(txt, {str(c.get("name")).strip() for c in d.get("chantiers") or []}, "chantier")


def _sous(d: dict, *cles: str) -> dict:
    for k in cles:
        if not isinstance(d.get(k), dict):
            d[k] = {}
        d = d[k]
    return d


def _paires(xs: list[str]) -> dict[str, float]:
    out = {}
    for x in xs:
        k, sep, v = x.rpartition("=")
        try:
            out[k.strip()] = float(v.replace(",", ".").rstrip("% "))
        except ValueError:
            sep = ""
        if not sep or not k.strip():
            raise Erreur(f"Attendu nom=valeur : « {x} »")
    return out


def cmd_affecter(cl: Client, a) -> tuple[Any, str]:
    who, parts = _personne(cl, a.qui), _paires(a.parts)

    def f(d):
        vals = {_chantier(d, c): (int(v) if v == int(v) else v) for c, v in parts.items()}
        if any(v < 0 for v in vals.values()) or sum(vals.values()) > 100:
            raise Erreur(f"Affectation totale de {n(sum(vals.values()))} % : entre 0 et 100 % attendu.")
        _sous(d, "tempo", "affectations")[who] = {c: v for c, v in vals.items() if v}
    return _parametres(cl, a, f, "Remplace toute l'affectation de la personne : les chantiers non cités passent à 0 %.")


def cmd_presence(cl: Client, a) -> tuple[Any, str]:
    if not a.debut and not a.fin:
        raise Erreur("Au moins --debut ou --fin.")
    who = _personne(cl, a.qui)

    def f(d):
        pr = _sous(d, "tempo", "presences")
        pr[who] = {**(pr.get(who) or {}), **({"debut": a.debut} if a.debut else {}), **({"fin": a.fin} if a.fin else {})}
    return _parametres(cl, a, f)


def _liste(d: dict, k: str) -> list:
    t = _sous(d, "tempo")
    t[k] = list(t.get(k) or [])
    return t[k]


def cmd_conge(cl: Client, a) -> tuple[Any, str]:
    who, fin = _personne(cl, a.qui), a.fin or a.debut

    def f(d):
        xs = _liste(d, "conges")
        same = lambda c: c.get("p") == who and str(c.get("debut")) == a.debut and str(c.get("fin") or c.get("debut")) == fin
        if a.retirer:
            if not any(same(c) for c in xs):
                raise Erreur(f"Aucun congé de {who} du {a.debut} au {fin}.")
            xs[:] = [c for c in xs if not same(c)]
        elif not any(same(c) for c in xs):
            xs.append({"p": who, "debut": a.debut, "fin": fin, "motif": a.motif or ""})
    return _parametres(cl, a, f)


def cmd_jour_off(cl: Client, a) -> tuple[Any, str]:
    def f(d):
        xs = _liste(d, "jours_off")
        reste = [x for x in xs if str(x.get("date")) != a.date]
        if a.retirer and len(reste) == len(xs):
            raise Erreur(f"Aucun jour off le {a.date}.")
        xs[:] = reste if a.retirer else reste + [{"date": a.date, "duree": "demi" if a.demi else "journee", "motif": a.motif or ""}]
    return _parametres(cl, a, f, "Vaut pour toute l'équipe.")


def _ordre(*dates: str | None) -> None:
    ds = [d for d in dates if d]
    if ds != sorted(ds):
        raise Erreur("Dates dans le désordre : début, puis Freeze Code, puis fin de test.")


def cmd_jalon(cl: Client, a) -> tuple[Any, str]:
    if not a.freeze and not a.fin_test:
        raise Erreur("Au moins --freeze ou --fin-test.")
    _ordre(a.freeze, a.fin_test)
    val = {**({"freeze_code": a.freeze} if a.freeze else {}), **({"fin_test": a.fin_test} if a.fin_test else {})}

    def f(d):
        sp = _sous(d, "sprint")
        if not a.chantier:
            sp.update(val)
            _ordre(*(str(sp.get(k) or "") for k in ("date_debut", "freeze_code", "fin_test")))
            return
        ch = _chantier(d, a.chantier)
        ex = sp["exceptions"] = list(sp.get("exceptions") or [])
        k = next((i for i, x in enumerate(ex) if str(x.get("chantier")).strip() == ch), None)
        if k is None:
            ex.append({"chantier": ch, **val})
        else:
            ex[k] = {**ex[k], **val}
    return _parametres(cl, a, f, "Change la capacité restante, la météo et les alertes" + (" de ce chantier." if a.chantier else " de tous les chantiers."))


def cmd_nouveau_sprint(cl: Client, a) -> tuple[Any, str]:
    _ordre(a.debut, a.freeze, a.fin_test)

    def f(d):
        sp = _sous(d, "sprint")
        sp.update(name=a.nom, date_debut=a.debut, freeze_code=a.freeze, fin_test=a.fin_test)
    return _parametres(cl, a, f, "Ouvre un nouveau sprint : le précédent passe dans l'Historique. Les filtres Jira, échéances propres, affectations "
                                 "et présences ne sont pas touchés : à revoir dans la page Paramètres.")


def cmd_macro(cl: Client, a) -> tuple[Any, str]:
    cur = cl.get("/api/cadrage/saisie")
    vals = _paires(a.valeurs)
    connues = {f["key"] for f in cl.write("POST", "/api/cadrage", {})["feats"]}
    inconnues = sorted(set(vals) - connues - set(cur["macro"]))
    if inconnues:
        raise Erreur(f"FEAT absente(s) du sprint : {', '.join(inconnues)}. Présentes : {', '.join(sorted(connues))}")
    avant = {"macro": cur["macro"], "test_pct": cur["test_pct"]}
    apres = {"macro": {**cur["macro"], **vals}, "test_pct": a.test_pct if a.test_pct is not None else cur["test_pct"]}
    return _deux_temps(cl, a, [cur["sprint_start"], cur["updated_at"]], avant, apres,
                       lambda: cl.write("PUT", "/api/cadrage/saisie", {**apres, "by": AUTHOR}))


# ---------------------------------------------------------------- configuration
def configurer() -> None:
    if not sys.stdin.isatty():
        raise Erreur("À lancer par la personne elle-même, dans un terminal : le mot de passe se saisit au clavier, masqué.")
    print("Accès de l'agent à PMO Reporting. Le mot de passe ne doit jamais être écrit dans une conversation.")
    c = {"url": input(f"Adresse [{DEFAULT_URL}] : ").strip() or DEFAULT_URL, "username": input("Identifiant : ").strip(),
         "password": getpass.getpass("Mot de passe : "),
         "admin_code": getpass.getpass("Code administrateur (vide : l'agent ne pourra pas modifier les paramètres) : ")}
    _private(HOME / "config.json", json.dumps(c))
    (HOME / "session.json").unlink(missing_ok=True)
    try:
        Client().login()
    except Erreur:
        (HOME / "config.json").unlink(missing_ok=True)
        raise
    print(f"Connexion réussie. Accès enregistré dans {HOME / 'config.json'} (en clair, dans ton dossier personnel).")


# ---------------------------------------------------------------- ligne de commande
def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dm.py", description="PMO Reporting pour l'agent delivery manager.")
    sub = p.add_subparsers(dest="cmd", required=True)
    lire = argparse.ArgumentParser(add_help=False)
    lire.add_argument("--jour", type=jour, help="image d'un jour relevé, AAAA-MM-JJ")
    lire.add_argument("--sprint", type=jour, help="sprint passé, par sa date de début")
    lire.add_argument("--chantier")
    lire.add_argument("--json", action="store_true", help="données complètes")
    ecrire = argparse.ArgumentParser(add_help=False)
    ecrire.add_argument("--confirmer", metavar="CODE", help="code affiché par la proposition, après accord de la personne")
    ecrire.add_argument("--json", action="store_true")

    def add(nom, fn, parent, aide):
        s = sub.add_parser(nom, parents=[parent], help=aide)
        s.set_defaults(fn=fn)
        return s
    sub.add_parser("configurer", help="enregistrer l'accès (par la personne, dans un terminal)")
    add("etat", cmd_etat, lire, "l'outil et ses sources répondent-ils ?")
    add("statut", cmd_statut, lire, "météo, FEAT et points d'attention par chantier")
    add("livraisons", cmd_livraisons, lire, "date prévue de chaque FEAT face aux jalons")
    add("capacite", cmd_capacite, lire, "charge et capacité restante par personne")
    s = add("taches", cmd_taches, lire, "tâches, filtrées")
    s.add_argument("--personne")
    s.add_argument("--feat")
    s.add_argument("--alerte", action="append", help="RETARD, BLOQUEE, SANS_ECHEANCE, SANS_ESTIMATION, RAF_A_ESTIMER, SANS_ASSIGNE, APRES_FREEZE, APRES_FIN_TEST, RAF_FINI, FEAT_DEDUITE")
    s.add_argument("--toutes", action="store_true", help="avec les tâches finies")
    s.add_argument("--max", type=int, default=60)
    add("anomalies", cmd_anomalies, lire, "bogues et anomalies de test")
    add("recette", cmd_recette, lire, "cas de test AIO")
    add("scrum", cmd_scrum, lire, "part des scrum events")
    add("cadrage", cmd_cadrage, lire, "analyse de début de sprint")
    add("historique", cmd_historique, lire, "reste à faire jour par jour")
    add("sprints", cmd_sprints, lire, "bilan des sprints relevés")
    add("jours", cmd_jours, lire, "jours relevés")
    s = add("parametres", cmd_parametres, lire, "sprint, chantiers, affectations, présences, congés")
    s.add_argument("--modifications", action="store_true", help="qui a changé quoi")
    s.add_argument("--max", type=int, default=15)
    s = add("api", cmd_api, lire, "autre lecture : /api/…")
    s.add_argument("chemin")
    s = add("rapport", cmd_rapport, lire, "télécharger un rapport PowerPoint ou l'export Excel")
    s.add_argument("type", choices=sorted(RAPPORTS))
    s.add_argument("--dossier", default="exports")

    s = add("affecter", cmd_affecter, ecrire, "affectation d'une personne : \"Chantier=60\" …")
    s.add_argument("qui")
    s.add_argument("parts", nargs="+")
    s = add("presence", cmd_presence, ecrire, "arrivée ou départ en cours de sprint")
    s.add_argument("qui")
    s.add_argument("--debut", type=jour)
    s.add_argument("--fin", type=jour)
    s = add("conge", cmd_conge, ecrire, "congé prévu d'une personne")
    s.add_argument("qui")
    s.add_argument("debut", type=jour)
    s.add_argument("fin", type=jour, nargs="?")
    s.add_argument("--motif")
    s.add_argument("--retirer", action="store_true")
    s = add("jour-off", cmd_jour_off, ecrire, "jour off de toute l'équipe")
    s.add_argument("date", type=jour)
    s.add_argument("--demi", action="store_true")
    s.add_argument("--motif")
    s.add_argument("--retirer", action="store_true")
    s = add("jalon", cmd_jalon, ecrire, "déplacer le Freeze Code ou la fin de test (sprint, ou un chantier)")
    s.add_argument("--chantier")
    s.add_argument("--freeze", type=jour)
    s.add_argument("--fin-test", type=jour)
    s = add("nouveau-sprint", cmd_nouveau_sprint, ecrire, "ouvrir le sprint suivant")
    s.add_argument("nom")
    for k in ("--debut", "--freeze", "--fin-test"):
        s.add_argument(k, type=jour, required=True)
    s = add("macro", cmd_macro, ecrire, "macro-chiffrage du sprint : FEAT=JH …")
    s.add_argument("valeurs", nargs="*")
    s.add_argument("--test-pct", type=float)
    return p


def main(argv: list[str] | None = None) -> int:
    for f in (sys.stdout, sys.stderr):  # console Windows : accents et « → »
        if hasattr(f, "reconfigure"):
            f.reconfigure(encoding="utf-8", errors="replace")
    a = parser().parse_args(argv)
    try:
        if a.cmd == "configurer":
            configurer()
            return 0
        data, txt = a.fn(Client(), a)
        print(json.dumps(data, ensure_ascii=False, indent=1) if a.json else txt)
        return 0
    except Erreur as e:
        print(f"ERREUR : {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
