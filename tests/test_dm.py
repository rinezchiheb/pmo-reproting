"""Client de l'agent delivery manager (outils/dm.py) face à un faux serveur : connexion, écriture en deux temps, refus."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "outils"))
import dm


class Outil(BaseHTTPRequestHandler):
    etat: dict = {}

    def log_message(self, *a):
        pass

    def _json(self, code, d, **h):
        raw = json.dumps(d).encode()
        self.send_response(code)
        for k, v in h.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

    def _session(self):
        ok = f"pmo_session={self.etat['jeton']}" in (self.headers.get("Cookie") or "")
        if not ok:
            self._json(401, {"error": "Session absente"})
        return ok

    def do_GET(self):
        e = self.etat
        if not self._session():
            return
        if self.path == "/api/settings":
            self._json(200, {"data": e["data"], "meta": {"version": e["version"]}, "editable": True, "reason": None})
        elif self.path == "/api/people":
            self._json(200, {"people": [{"name": "Alice MARTIN"}, {"name": "Bob DURAND"}, {"name": "Bob AUTRE"}]})
        else:
            self._json(404, {"detail": "inconnu"})

    def do_POST(self):
        e, b = self.etat, self._body()
        assert self.headers["Origin"] == f"http://{self.headers['Host']}"  # protection CSRF de l'outil
        e["connexions"] += 1
        if b["password"] != "bon":
            return self._json(401, {"error": "Identifiant ou mot de passe incorrect."})
        self._json(200, {}, Set_Cookie=f"pmo_session={e['jeton']}; HttpOnly; Path=/")

    def do_PUT(self):
        e, b = self.etat, self._body()
        if not self._session():
            return
        if self.headers.get("X-Admin-Code") != "admin":
            return self._json(403, {"detail": "Code administrateur incorrect."})
        e.update(data=b["data"], version=e["version"] + 1, par=b["by"])
        self._json(200, {"changes": []})


@pytest.fixture
def outil(monkeypatch, tmp_path):
    srv = HTTPServer(("127.0.0.1", 0), Outil)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    Outil.etat = {"jeton": "j1", "connexions": 0, "version": 1, "data": {
        "sprint": {"name": "S1", "date_debut": "2026-01-05", "freeze_code": "2026-01-16", "fin_test": "2026-01-21"},
        "chantiers": [{"name": "Alpha", "match": "A"}, {"name": "Beta", "match": "B"}],
        "tempo": {"affectations": {"Alice MARTIN": {"Alpha": 100}}}}}
    monkeypatch.setattr(dm, "HOME", tmp_path)
    for k, v in {"URL": f"http://127.0.0.1:{srv.server_port}", "USERNAME": "pmo", "PASSWORD": "bon", "ADMIN_CODE": "admin"}.items():
        monkeypatch.setenv(f"PMO_{k}", v)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield Outil.etat
    srv.shutdown()


def lancer(capsys, *args):
    code = dm.main(list(args))
    out = capsys.readouterr()
    return code, out.out + out.err


def code_de(txt):
    return txt.split("--confirmer ")[1].split()[0]


def test_sans_confirmation_rien_n_est_ecrit(outil, capsys):
    ok, txt = lancer(capsys, "affecter", "alice", "alpha=40", "beta=60")
    assert ok == 0 and "rien n'est écrit" in txt and outil["version"] == 1


def test_ecriture_apres_confirmation(outil, capsys):
    cmd = ("affecter", "alice", "alpha=40", "beta=60")
    assert lancer(capsys, *cmd, "--confirmer", code_de(lancer(capsys, *cmd)[1]))[0] == 0
    assert outil["data"]["tempo"]["affectations"] == {"Alice MARTIN": {"Alpha": 40, "Beta": 60}}
    assert outil["par"] == dm.AUTHOR and outil["connexions"] == 1  # session réutilisée


def test_code_refuse_si_autre_modification_ou_outil_modifie(outil, capsys):
    code = code_de(lancer(capsys, "conge", "alice", "2026-01-08")[1])
    assert lancer(capsys, "conge", "alice", "2026-01-09", "--confirmer", code)[0] == 1
    outil["version"] = 2
    ko, txt = lancer(capsys, "conge", "alice", "2026-01-08", "--confirmer", code)
    assert ko == 1 and "refusé" in txt and "conges" not in outil["data"]["tempo"]


@pytest.mark.parametrize("cmd", [("affecter", "alice", "alpha=60", "beta=60"), ("affecter", "alice", "gamma=10"), ("affecter", "bob", "alpha=10"),
                                 ("jalon", "--fin-test", "2026-01-10"), ("affecter", "alice", "alpha")])
def test_demandes_incoherentes_refusees(outil, capsys, cmd):
    ko, txt = lancer(capsys, *cmd)
    assert ko == 1 and "--confirmer" not in txt


def test_session_expiree_reconnexion(outil, capsys):
    lancer(capsys, "parametres")
    outil["jeton"] = "j2"
    assert lancer(capsys, "parametres")[0] == 0 and outil["connexions"] == 2


def test_mot_de_passe_faux_un_seul_essai_et_jamais_affiche(outil, capsys, monkeypatch):
    monkeypatch.setenv("PMO_PASSWORD", "secret-faux")
    ko, txt = lancer(capsys, "parametres")
    assert ko == 1 and "incorrect" in txt and "secret-faux" not in txt and outil["connexions"] == 1


@pytest.mark.parametrize("chemin", ["https://ailleurs.test/api/x", "//ailleurs.test/api/x", "/login", "/api/../login", "/api/%2e%2e/login"])
def test_api_reste_dans_l_outil(outil, capsys, chemin):
    assert lancer(capsys, "api", chemin)[0] == 1


def test_http_refuse_hors_local(outil, capsys, monkeypatch):
    monkeypatch.setenv("PMO_URL", "http://outil.test")
    assert "https obligatoire" in lancer(capsys, "parametres")[1]
