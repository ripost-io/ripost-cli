"""`ripost storage` et `ripost backup` : le bucket du client, vu de la commande."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from ripost_cli import cli  # noqa: E402

SITES = [{"id": 10, "name": "Boutique", "url": "https://www.boutique.fr",
          "platform": "prestashop"}]
BUCKET = {"host": "s3.gra.io.cloud.ovh.net", "region": "gra",
          "bucket": "agence-copies", "prefix": "boutique"}


class Api:
    api_url = "https://api.test"

    def __init__(self, storage=None, backups=None):
        self.storage, self.backups, self.calls = storage, list(backups or []), []

    def get(self, path, **params):
        self.calls.append(("GET", path, params))
        if path == "/sites":
            return {"sites": SITES}
        if path.endswith("/storage"):
            return self.storage
        return self.backups.pop(0)

    def post(self, path, body=None, timeout=120):
        self.calls.append(("POST", path, body))
        return self.backups.pop(0)


@pytest.fixture
def run(monkeypatch, capsys):
    def _run(api, *argv):
        monkeypatch.setattr(cli, "connect", lambda require_token=True: api)
        monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
        code = cli.main(list(argv))
        captured = capsys.readouterr()
        return code, captured.out + captured.err
    return _run


def test_storage_sans_bucket(run):
    api = Api(storage={"configured": False, "reachable": True, "backup": {"last": {}}})
    code, out = run(api, "storage", "boutique")
    assert code == 0
    assert "aucun bucket réglé" in out and "Votre stockage" in out
    assert "n'a pas répondu" not in out


def test_storage_module_muet(run):
    api = Api(storage={"configured": False, "reachable": False})
    _, out = run(api, "storage", "10")
    assert "n'a pas répondu" in out


def test_storage_avec_bucket_et_essai(run):
    api = Api(storage={"configured": True, "reachable": True, "storage": BUCKET,
                       "test": {"ok": True, "message": "ok"},
                       "backup": {"last": {"db": "2026-11-30T18:04:11+00:00"}}})
    code, out = run(api, "storage", "10", "--test")
    assert code == 0
    assert "agence-copies (s3.gra.io.cloud.ovh.net), dossier boutique" in out
    assert "Essai réussi" in out and "2026-11-30 18:04" in out
    assert ("GET", "/sites/10/storage", {"test": "true"}) in api.calls


def test_storage_essai_en_echec(run):
    api = Api(storage={"configured": True, "reachable": True, "storage": BUCKET,
                       "test": {"ok": False, "message": "écriture refusée (HTTP 403, AccessDenied)."}})
    code, out = run(api, "storage", "10", "--test")
    assert code == 1 and "AccessDenied" in out


def test_backup_suivi_jusquau_bout(run):
    api = Api(backups=[
        {"started": ["own_code", "own_db"], "state": "running", "final": False,
         "message": "Sauvegarde en cours (code : en cours, base : en cours)."},
        {"state": "running", "final": False,
         "message": "Sauvegarde en cours (code : terminé, base : 40 %)."},
        {"state": "complete", "final": True, "retention_count": 7,
         "message": "La sauvegarde est dans votre bucket agence-copies.",
         "folders": ["41-own_code", "42-own_db"]},
    ])
    code, out = run(api, "backup", "10")
    assert code == 0
    assert "base : 40 %" in out and "ripost/42-own_db/" in out
    assert "base d'origine" in out
    assert api.calls[1] == ("POST", "/sites/10/backup", None)


def test_backup_dossier_donne_par_la_plateforme(run):
    api = Api(backups=[{"started": ["own_db"], "state": "complete", "final": True,
                        "message": "La sauvegarde est dans votre bucket.",
                        "folders": ["7-own_db"], "prefix": "autre/"}])
    code, out = run(api, "backup", "10")
    assert code == 0 and "  autre/7-own_db/" in out and "ripost/7-own_db" not in out


def test_backup_en_echec(run):
    api = Api(backups=[{"started": [], "state": "failed", "final": True,
                        "message": "La sauvegarde a échoué : bucket refusé"}])
    code, out = run(api, "backup", "10")
    assert code == 1 and "bucket refusé" in out


def test_backup_status_ne_lance_rien(run):
    api = Api(backups=[{"state": "none", "final": True,
                        "message": "Aucune sauvegarde dans votre bucket pour ce site."}])
    code, out = run(api, "backup", "10", "--status")
    assert code == 0 and "Aucune sauvegarde" in out
    assert [c[0] for c in api.calls] == ["GET", "GET"]
