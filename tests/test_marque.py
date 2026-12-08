"""Marque Ripost : API, en-têtes, variables d'environnement, fichiers posés."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ripost_cli import __version__, api, cli, consignes, project  # noqa: E402


class _Response:
    def __init__(self, body: bytes = b"{}"):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_requete_porte_la_marque_ripost(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        return _Response()

    monkeypatch.setattr(api.urllib.request, "urlopen", fake_urlopen)
    api.Api("https://api.ripost.io", "jeton").get("/sites")
    assert seen["headers"]["x-brand"] == "ripost"
    assert seen["headers"]["user-agent"] == f"ripost-cli/{__version__}"
    assert seen["url"].startswith("https://api.ripost.io/api/v1/developer/")


def test_api_par_defaut(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("RIPOST_API_URL", raising=False)
    monkeypatch.delenv("RIPOST_TOKEN", raising=False)
    assert api.load_credentials()["api_url"] == "https://api.ripost.io"


def test_variables_ripost_sans_repli(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("RIPOST_API_URL", raising=False)
    monkeypatch.delenv("RIPOST_TOKEN", raising=False)
    assert "token" not in api.load_credentials()
    monkeypatch.setenv("RIPOST_API_URL", "http://localhost:8010")
    monkeypatch.setenv("RIPOST_TOKEN", "jeton")
    credentials = api.load_credentials()
    assert credentials == {"api_url": "http://localhost:8010", "token": "jeton"}


def test_identifiants_dans_le_dossier_ripost(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert api.credentials_path() == str(tmp_path / "ripost" / "credentials.json")


def test_dossier_et_references_du_projet():
    assert project.CONFIG_DIR == ".ripost"
    assert project.BASE_REF == "refs/ripost/base"
    assert project.ORIGIN_REF == "refs/ripost/origine"
    assert project.INDEX_NAME == "ripost-index"


def test_aide_et_version(capsys):
    parser = cli.build_parser()
    assert parser.prog == "ripost"
    try:
        parser.parse_args(["--version"])
    except SystemExit:
        pass
    assert capsys.readouterr().out.strip() == f"ripost {__version__}"


def test_consignes_et_fichiers_poses():
    text = consignes.render("Boutique", "https://boutique.fr")
    assert "`ripost push`" in text and "Ripost" in text
    assert consignes.CURSOR_RULE_PATH.endswith(os.path.join("rules", "ripost.mdc"))
    assert consignes.BLOCK_BEGIN.startswith("<!-- ripost : début")
    assert set(consignes.full_skills()) == {"ripost-check", "ripost-debug", "ripost-review"}
    settings = consignes.merge_full_settings({})
    assert "Bash(ripost push:*)" in settings["permissions"]["allow"]
    assert "Bash(ripost deploy:*)" in settings["permissions"]["ask"]
    tasks = json.dumps(consignes.vscode_tasks(), ensure_ascii=False)
    assert "Ripost : " in tasks and "ripost watch" in tasks
