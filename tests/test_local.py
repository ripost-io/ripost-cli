"""Préproduction locale (`ripost pull --local`) : environnement Docker écrit
dans .ripost/local/, base locale, exclusions, déploiement depuis le poste.

Docker n'est jamais lancé ici : ce que la commande lui demande est capturé.
"""
import base64
import gzip
import hashlib
import io
import json
import os
import sys
import zipfile
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from ripost_cli import cli, consignes, local, project  # noqa: E402

SITE = {"id": 10, "name": "Boutique", "url": "https://www.boutique.fr",
        "platform": "prestashop"}
PARAMETERS = """<?php return array (
  'parameters' =>
  array (
    'database_host' => 'sql.hebergeur.net',
    'database_port' => '',
    'database_name' => 'prod_db',
    'database_user' => 'prod_user',
    'database_password' => 'm0t\\'de"passe',
    'database_prefix' => 'ps_',
    'cookie_key' => 'CLE-DU-SITE',
  ),
);
"""
SETUP = {"host": "localhost:8080", "table_prefix": "ps_", "php_version": "8.1.27",
         "prestashop_version": "8.2.3", "site_url": SITE["url"],
         "statements": ["UPDATE `ps_shop_url` SET domain = 'localhost:8080'",
                        "UPDATE `ps_configuration` SET value = '3' WHERE name = 'PS_MAIL_METHOD';"],
         "admin": {"email": "admin@exemple.invalid", "password": "s3cret-local"}}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def write(root, rel, content="x"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def code_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("index.php", "<?php // accueil")
        archive.writestr("themes/classic/header.tpl", "<header>v1</header>")
        archive.writestr("admin123abc/themes/default/index.php", "<?php")
        archive.writestr("app/config/parameters.php", PARAMETERS)
        archive.writestr("robots.txt", "User-agent: *")
    return buffer.getvalue()


def db_dump() -> bytes:
    # Deux membres gzip concaténés, comme les parts du module
    return (gzip.compress(b"DROP TABLE IF EXISTS `ps_customer`;\n")
            + gzip.compress(b"INSERT INTO `ps_customer` VALUES ('1');\n"))


class CopyApi:
    """API de copie : en cours au premier appel, prête ensuite"""
    api_url = "https://api.test"

    def __init__(self, state="ready", message="La copie du site est prête."):
        self.calls, self.final_state, self.message = [], state, message

    def post(self, path, body=None, timeout=120):
        self.calls.append(("POST", path, body))
        return {"state": "exporting", "final": False,
                "message": "Copie du site en cours (code : 10 %)."}

    def get(self, path, **params):
        self.calls.append(("GET", path, params))
        view = {"state": self.final_state, "final": True, "message": self.message}
        if self.final_state == "ready":
            view["code"] = {"snapshot_id": 41, "snapshot_at": "2026-11-30T10:00:00",
                            "parts": [{"number": 1, "url": "https://s3.test/code-1"}]}
            view["db"] = {"snapshot_id": 42,
                          "parts": [{"number": 1, "url": "https://s3.test/db-1"}]}
            if params.get("host"):
                view["local"] = dict(SETUP, host=params["host"])
        return view


@pytest.fixture
def pulled(tmp_path, monkeypatch):
    """Dossier tel que le laisse `ripost pull --local` sur un poste sans Docker"""
    def download(url, dest, task=None):
        with open(dest, "wb") as fh:
            fh.write(code_zip() if "code" in url else db_dump())

    client = CopyApi()
    monkeypatch.setattr(cli, "_download", download)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(local, "docker_available", lambda: False)
    target = tmp_path / "site-10"
    cli._checkout_local(client, SITE, str(target), 8080, fresh=False)
    return SimpleNamespace(root=target, client=client,
                           config=project.load_config(str(target)))


# ---------------------------------------------------------------------------
# pull --local
# ---------------------------------------------------------------------------
def test_copie_demandee_suivie_puis_montee_pour_ladresse_locale(pulled):
    calls = pulled.client.calls
    assert calls[0] == ("POST", "/sites/10/copy", {"fresh": False})
    assert calls[-1] == ("GET", "/sites/10/copy", {"host": "localhost:8080"})
    local_settings = pulled.config["local"]
    assert (local_settings["port"], local_settings["php"], local_settings["imported"]) == (
        8080, "8.1", False)
    assert pulled.config["snapshot_id"] == 41 and pulled.config["platform"] == "prestashop"


def test_environnement_ecrit_hors_du_code(pulled):
    directory = pulled.root / ".ripost" / "local"
    compose = (directory / "compose.yaml").read_text()
    assert '"127.0.0.1:8080:80"' in compose and "name: ripost-site-10" in compose
    assert "../..:/var/www/html" in compose
    assert pulled.config["local"]["db"]["password"] in compose
    assert "FROM php:8.1-apache" in (directory / "Dockerfile").read_text()
    apache = (directory / "apache.conf").read_text()
    assert '"https://www.boutique.fr/$1"' in apache and "%{DOCUMENT_ROOT}%{REQUEST_URI}" in apache
    assert "InheritDown" in apache
    admin = json.loads((directory / "admin.json").read_text())
    assert admin["password"] == "s3cret-local"
    if os.name != "nt":
        assert (directory / "admin.json").stat().st_mode & 0o077 == 0
    assert (directory / "db" / "part-0001.sql.gz").exists()
    assert local.load_statements(str(pulled.root)) == SETUP["statements"]


def test_identifiants_de_base_reecrits_vers_le_poste_cles_gardees(pulled):
    parameters = (pulled.root / "app/config/parameters.php").read_text()
    db = pulled.config["local"]["db"]
    assert "'database_host' => 'db'" in parameters
    assert f"'database_password' => '{db['password']}'" in parameters
    assert "'database_name' => 'prestashop'" in parameters
    assert "sql.hebergeur.net" not in parameters and "prod_user" not in parameters
    assert "m0t" not in parameters
    assert "'cookie_key' => 'CLE-DU-SITE'" in parameters and "'database_prefix' => 'ps_'" in parameters


def test_rien_a_deployer_apres_la_copie(pulled):
    manifest, skipped, _ = project.build_manifest(str(pulled.root))
    assert manifest == [] and skipped == []
    # Ni l'outillage ni les identifiants ne sont suivis par git
    status = project.git(str(pulled.root), "status", "--porcelain")
    assert "parameters.php" not in status and ".ripost" not in status


def test_ce_que_prestashop_ecrit_en_tournant_ne_part_pas(pulled):
    for rel in ("img/tmp/product_mini_1.jpg", "img/p/1/2/12-home_default.jpg",
                "var/cache/dev/appParameters.php", "config/xml/themes/classic.xml",
                "themes/classic/assets/cache/theme-abc.css", "themes/classic/cache/x.php",
                "modules/ps_banner/config_fr.xml", "upload/fichier.pdf",
                "download/abc", "translations/cldr/main--fr-FR.json",
                "app/config/parameters.php"):
        write(pulled.root, rel, "généré")
    write(pulled.root, "themes/classic/assets/css/theme.css", "body{}")
    write(pulled.root, "modules/ps_banner/ps_banner.php", "<?php // modifié")
    manifest, _, _ = project.build_manifest(str(pulled.root))
    assert sorted(m["path"] for m in manifest) == [
        "modules/ps_banner/ps_banner.php", "themes/classic/assets/css/theme.css"]


def test_dossier_ordinaire_garde_ses_exclusions(tmp_path):
    write(tmp_path, "index.php", "<?php")
    project.save_config(tmp_path, {"site_id": 10, "site_url": "https://b.fr", "site_name": "B"})
    project.init_repository(str(tmp_path), "Référence")
    write(tmp_path, "img/logo.jpg", "image")
    manifest, _, _ = project.build_manifest(str(tmp_path))
    assert [m["path"] for m in manifest] == ["img/logo.jpg"]


def test_consignes_de_la_preproduction_locale(pulled):
    text = (pulled.root / "CLAUDE.md").read_text()
    assert "préproduction locale" in text and "ripost up" in text
    assert "`ripost push` et `ripost watch`\n  ne servent pas ici" in text
    settings = json.loads((pulled.root / ".claude/settings.json").read_text())
    assert "Bash(ripost up:*)" in settings["permissions"]["allow"]
    assert "Bash(ripost deploy:*)" in settings["permissions"]["ask"]
    # `ripost setup` garde la variante locale
    assert "ripost up" in consignes.render("B", "https://b.fr", local=True)
    consignes.install(str(pulled.root), "Boutique", SITE["url"], "codex")
    assert "préproduction locale" in (pulled.root / "AGENTS.md").read_text()


def test_copie_en_echec_rien_nest_cree(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    client = CopyApi(state="failed", message="La copie du site a échoué : module_error")
    with pytest.raises(cli.CliError, match="module_error"):
        cli._checkout_local(client, SITE, str(tmp_path / "site-10"), 8080, fresh=True)
    assert client.calls[0] == ("POST", "/sites/10/copy", {"fresh": True})
    assert not (tmp_path / "site-10").exists()


def test_wordpress_et_site_en_construction_refuses(tmp_path):
    with pytest.raises(cli.CliError, match="WordPress"):
        cli._checkout_local(CopyApi(), dict(SITE, platform="wordpress"),
                            str(tmp_path / "a"), 8080, False)
    with pytest.raises(cli.CliError, match="construction"):
        cli._checkout_local(CopyApi(), dict(SITE, stage="building"),
                            str(tmp_path / "b"), 8080, False)


# ---------------------------------------------------------------------------
# Environnement
# ---------------------------------------------------------------------------
def test_serie_php():
    assert local.php_series("8.1.27") == "8.1"
    assert local.php_series("7.4.33") == "7.4"
    assert local.php_series("7.1.3") == "7.4"      # image trop ancienne : la plus proche
    assert local.php_series("9.0.0") == local.SUPPORTED_PHP[-1]
    assert local.php_series("") == local.DEFAULT_PHP


def test_prestashop_1_6_settings_inc(tmp_path):
    write(tmp_path, "config/settings.inc.php",
          "<?php\ndefine('_DB_SERVER_', 'sql.hebergeur.net');\ndefine('_DB_NAME_', 'prod');\n"
          "define('_DB_USER_', 'prod_user');\ndefine('_DB_PASSWD_', 'secret');\n"
          "define('_COOKIE_KEY_', 'CLE');\n")
    db = {"host": "db", "port": "3306", "name": "prestashop", "user": "prestashop",
          "password": "local"}
    assert local.point_to_local_database(str(tmp_path), db, "ps_") == "config/settings.inc.php"
    content = (tmp_path / "config/settings.inc.php").read_text()
    assert "define('_DB_SERVER_', 'db')" in content and "define('_DB_PASSWD_', 'local')" in content
    assert "hebergeur" not in content and "define('_COOKIE_KEY_', 'CLE')" in content


def test_parameters_absent_de_la_copie(tmp_path):
    db = {"host": "db", "port": "3306", "name": "prestashop", "user": "prestashop",
          "password": "local"}
    assert local.point_to_local_database(str(tmp_path), db, "px_") == "app/config/parameters.php"
    content = (tmp_path / "app/config/parameters.php").read_text()
    assert "'database_host' => 'db'" in content and "'database_prefix' => 'px_'" in content
    assert "'new_cookie_key' => 'def00000" in content


def test_flux_sql_dump_puis_adaptation(pulled):
    parts = local.dump_parts(str(pulled.root))
    sql = b"".join(local.sql_stream(parts, SETUP["statements"])).decode()
    assert sql.index("DROP TABLE") < sql.index("INSERT INTO") < sql.index("UPDATE `ps_shop_url`")
    # Une instruction par ligne, un seul point-virgule final
    assert sql.rstrip().endswith("WHERE name = 'PS_MAIL_METHOD';")
    assert ";;" not in sql


def test_dossier_du_back_office(pulled):
    assert local.admin_dir(str(pulled.root)) == "admin123abc"


def test_cache_vide_dans_le_dossier(pulled):
    write(pulled.root, "var/cache/prod/container.php", "x")
    write(pulled.root, "var/cache/dev/a/b.php", "x")
    assert local.clear_cache(str(pulled.root)) == 2
    assert os.listdir(pulled.root / "var/cache") == []


# ---------------------------------------------------------------------------
# up / down
# ---------------------------------------------------------------------------
def test_up_charge_la_base_une_seule_fois(pulled, monkeypatch, capsys):
    asked, imported = [], []
    monkeypatch.setattr(local, "compose", lambda root, *args, **kw: asked.append(args))
    monkeypatch.setattr(local, "wait_for_database", lambda root, db: None)
    monkeypatch.setattr(local, "import_database",
                        lambda root, db, statements: imported.append(statements))
    cli._up(str(pulled.root), pulled.config)
    assert asked == [("up", "-d", "--build")] and imported == [SETUP["statements"]]
    assert project.load_config(str(pulled.root))["local"]["imported"] is True
    out = capsys.readouterr().out
    assert "http://localhost:8080" in out and "s3cret-local" in out
    # Redémarrage : la base est déjà là
    cli._up(str(pulled.root), project.load_config(str(pulled.root)))
    assert len(imported) == 1


def test_docker_absent_message_clair(pulled, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("docker")
    monkeypatch.setattr(local.subprocess, "run", missing)
    with pytest.raises(local.DockerMissing, match="ripost up"):
        local.compose(str(pulled.root), "up", "-d")


def test_commandes_locales_refusees_dans_un_dossier_ordinaire(tmp_path, monkeypatch):
    project.save_config(tmp_path, {"site_id": 10, "site_url": "https://b.fr", "site_name": "B"})
    monkeypatch.chdir(tmp_path)
    assert cli.main(["up"]) == 1 and cli.main(["down"]) == 1


def test_push_et_watch_sans_objet_en_local(pulled, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_project",
                        lambda: (str(pulled.root), pulled.config, None))
    cli.cmd_push(SimpleNamespace(clear_cache=False))
    cli.cmd_watch(SimpleNamespace())
    assert capsys.readouterr().out.count("Rien à envoyer") == 2


def test_open_local(pulled, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_project",
                        lambda: (str(pulled.root), pulled.config, None))
    cli.cmd_open(SimpleNamespace(admin=False, print=True))
    assert capsys.readouterr().out.strip() == "http://localhost:8080"
    cli.cmd_open(SimpleNamespace(admin=True, print=True))
    out = capsys.readouterr().out
    assert "http://localhost:8080/admin123abc/" in out and "s3cret-local" in out


# ---------------------------------------------------------------------------
# Déploiement depuis le poste
# ---------------------------------------------------------------------------
class DeployApi:
    def __init__(self, errors=None):
        self.pushes, self.posts, self.errors = [], [], errors or []

    def post(self, path, body=None, timeout=120):
        self.posts.append(path)
        if path.endswith("/push"):
            self.pushes.append(body)
            return {"written": list(body["files"]), "deleted": [], "reverted": [],
                    "errors": self.errors, "need": []}
        if path.endswith("/deploy"):
            return {"deployment": {"id": 7, "status": "applied", "title": body["message"],
                                   "error": None}}
        return {}

    def get(self, path, **params):
        raise AssertionError(path)


def edit(pulled):
    write(pulled.root, "themes/classic/header.tpl", "<header>v2</header>")
    write(pulled.root, "modules/a/a.php", "<?php // nouveau")
    os.remove(pulled.root / "robots.txt")


def test_deploiement_local_envoie_contenus_et_originaux(pulled, monkeypatch, capsys):
    edit(pulled)
    client = DeployApi()
    monkeypatch.setattr(cli, "open_project",
                        lambda: (str(pulled.root), pulled.config, client))
    cli.cmd_deploy(SimpleNamespace(message="Nouveau bandeau", yes=True))
    (body,) = client.pushes
    assert body["local"] is True and body["partial"] is False
    assert {m["path"]: m["sha256"] for m in body["manifest"]} == {
        "themes/classic/header.tpl": sha("<header>v2</header>"),
        "modules/a/a.php": sha("<?php // nouveau"), "robots.txt": None}
    assert body["files"] == {"themes/classic/header.tpl": b64("<header>v2</header>"),
                             "modules/a/a.php": b64("<?php // nouveau")}
    # L'original vient de la référence git : l'état du site à la copie
    assert body["originals"] == {"themes/classic/header.tpl": b64("<header>v1</header>"),
                                 "modules/a/a.php": None,
                                 "robots.txt": b64("User-agent: *")}
    assert client.posts == ["/sites/10/push", "/sites/10/deploy"]
    out = capsys.readouterr().out
    assert "replace  themes/classic/header.tpl" in out and "create   modules/a/a.php" in out
    assert "delete   robots.txt" in out
    # Le site porte maintenant cet état : plus rien à déployer
    assert project.build_manifest(str(pulled.root))[0] == []


def test_deploiement_local_decoupe_en_lots(pulled, monkeypatch):
    edit(pulled)
    monkeypatch.setattr(cli, "BATCH_B64_CHARS", 40)
    client = DeployApi()
    monkeypatch.setattr(cli, "open_project",
                        lambda: (str(pulled.root), pulled.config, client))
    cli.cmd_deploy(SimpleNamespace(message="", yes=True))
    assert len(client.pushes) == 3
    assert [p["partial"] for p in client.pushes] == [True, True, False]
    assert len(client.pushes[-1]["manifest"]) == 3 and len(client.pushes[0]["manifest"]) == 1
    for push in client.pushes:
        assert set(push["originals"]) >= set(push["files"])


def test_fichier_refuse_par_le_serveur_rien_nest_deploye(pulled, monkeypatch):
    edit(pulled)
    client = DeployApi(errors=[{"path": "modules/a/a.php", "error": "dossier exclu"}])
    monkeypatch.setattr(cli, "open_project",
                        lambda: (str(pulled.root), pulled.config, client))
    with pytest.raises(cli.CliError, match="dossier exclu"):
        cli.cmd_deploy(SimpleNamespace(message="", yes=True))
    assert client.posts == ["/sites/10/push", "/sites/10/abandon"]
    assert len(project.build_manifest(str(pulled.root))[0]) == 3


def test_rien_a_deployer_et_confirmation_exigee(pulled, monkeypatch):
    client = DeployApi()
    monkeypatch.setattr(cli, "open_project",
                        lambda: (str(pulled.root), pulled.config, client))
    with pytest.raises(cli.CliError, match="Rien à déployer"):
        cli.cmd_deploy(SimpleNamespace(message="", yes=True))
    edit(pulled)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(cli.CliError, match="--yes"):
        cli.cmd_deploy(SimpleNamespace(message="x", yes=False))
    # Sans accord, rien n'est parti au serveur
    assert client.posts == []
