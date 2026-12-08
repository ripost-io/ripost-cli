"""Dossier de travail (git) et boucle d'envoi de la commande ripost."""
import base64
import hashlib
import os
import re
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from ripost_cli import cli, project  # noqa: E402


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def write(root, rel, content="x"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)


@pytest.fixture
def site(tmp_path):
    """Boutique extraite puis initialisée, comme après `ripost pull`"""
    write(tmp_path, "index.php", "<?php // accueil")
    write(tmp_path, "themes/classic/header.tpl", "<header>v1</header>")
    write(tmp_path, "modules/demo/demo.php", "<?php // demo")
    # Une boutique livrée avec son propre .gitignore : il ne doit rien masquer
    write(tmp_path, ".gitignore", "/modules/\n")
    write(tmp_path, "var/cache/prod/a.php", "cache")
    write(tmp_path, "CLAUDE.md", "consignes")
    project.save_config(tmp_path, {"site_id": 10, "site_url": "https://boutique.fr",
                                   "site_name": "Boutique"})
    project.init_repository(str(tmp_path), "Référence")
    return tmp_path


def manifest_of(root):
    manifest, skipped, _ = project.build_manifest(str(root))
    return {m["path"]: m["sha256"] for m in manifest}, dict(skipped)


def test_rien_a_envoyer_apres_le_telechargement(site):
    assert manifest_of(site) == ({}, {})


def test_modification_creation_suppression(site):
    write(site, "themes/classic/header.tpl", "<header>v2</header>")
    write(site, "modules/demo/nouveau.php", "<?php // nouveau")
    os.remove(site / "index.php")
    manifest, skipped = manifest_of(site)
    assert manifest == {
        "themes/classic/header.tpl": sha("<header>v2</header>"),
        # modules/ est ignoré par le .gitignore de la boutique : envoyé quand même
        "modules/demo/nouveau.php": sha("<?php // nouveau"),
        "index.php": None,
    }
    assert skipped == {}


def test_les_commits_du_developpeur_ne_changent_pas_lecart(site):
    write(site, "index.php", "<?php // v2")
    project.git(str(site), "add", "-A", "-f", "index.php")
    project.git(str(site), "commit", "-q", "-m", "travail",
                env=project._GIT_IDENTITY)
    assert manifest_of(site)[0] == {"index.php": sha("<?php // v2")}
    # Revenu à l'identique du site : plus rien à envoyer, commit ou pas
    write(site, "index.php", "<?php // accueil")
    assert manifest_of(site)[0] == {}


def test_exclusions(site):
    write(site, "var/cache/prod/b.php")
    write(site, "cache/smarty/x.php")
    write(site, "app/config/parameters.php", "<?php // secrets")
    write(site, ".env", "SECRET=1")
    write(site, "themes/classic/node_modules/lib/index.js")
    write(site, ".ripost/etat.json", "{}")
    write(site, "CLAUDE.md", "consignes modifiées")
    write(site, "themes/classic/.DS_Store")
    write(site, ".playwright-cli/console.log")
    assert manifest_of(site) == ({}, {})
    status = project.git(str(site), "status", "--porcelain")
    assert "parameters.php" not in status and ".ripost" not in status


def test_exclusion_ajoutee_apres_un_premier_envoi(site, monkeypatch):
    # Indexé par une version qui ne l'excluait pas encore : sort de l'envoi
    monkeypatch.setattr(project, "EXCLUDED_TOP", ())
    write(site, ".playwright-cli/console.log")
    assert ".playwright-cli/console.log" in manifest_of(site)[0]
    monkeypatch.undo()
    assert manifest_of(site) == ({}, {})


def test_autre_depot_git_dans_le_dossier(site):
    # Un autre site téléchargé à l'intérieur de celui-ci : pas un sous-module
    other = site / "site-6"
    write(other, "index.php", "<?php // autre boutique")
    project.git(str(other), "init", "-q")
    project.git(str(other), "add", "-A")
    project.git(str(other), "commit", "-q", "-m", "x", env=project._GIT_IDENTITY)
    write(site, "index.php", "<?php // v2")
    assert manifest_of(site) == ({"index.php": sha("<?php // v2")}, {})


def test_fichiers_qui_ne_peuvent_pas_partir(site, monkeypatch):
    monkeypatch.setattr(project, "MAX_FILE_BYTES", 10)
    write(site, "img/photo produit.jpg", b"\xff\xd8")
    write(site, "gros.js", "x" * 50)
    os.symlink("index.php", site / "lien.php")
    manifest, skipped = manifest_of(site)
    assert manifest == {}
    assert set(skipped) == {"img/photo produit.jpg", "gros.js", "lien.php"}


def test_nouvelle_reference_apres_deploiement(site):
    write(site, "index.php", "<?php // v2")
    _, _, tree = project.build_manifest(str(site))
    project.set_base(str(site), tree, "Déploiement 1")
    assert manifest_of(site)[0] == {}
    write(site, "index.php", "<?php // v3")
    assert manifest_of(site)[0] == {"index.php": sha("<?php // v3")}


def test_extraction_sure(tmp_path):
    archive = tmp_path / "part.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("index.php", "<?php")
        z.writestr("app/config/parameters.php", "secrets")
        z.writestr("modules/demo/.git/config", "[core]")
        z.writestr("themes/a.tpl", "x")
    dest = tmp_path / "site"
    dest.mkdir()
    assert project.safe_extract(str(archive), str(dest)) == 2
    assert (dest / "index.php").exists() and (dest / "themes/a.tpl").exists()
    assert not (dest / "app").exists() and not (dest / "modules").exists()

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../dehors.php", "<?php")
    with pytest.raises(project.ProjectError):
        project.safe_extract(str(evil), str(dest))
    assert not (tmp_path / "dehors.php").exists()


class FakeApi:
    """Serveur minimal : refuse un chemin, réclame les contenus manquants"""

    def __init__(self, refused=()):
        self.refused = set(refused)
        self.pushed = {}
        self.calls = []

    def post(self, path, body=None, timeout=120):
        self.calls.append((path.rsplit("/", 1)[-1], body))
        errors = [{"path": m["path"], "error": "refusé"}
                  for m in body["manifest"] if m["path"] in self.refused]
        if path.endswith("/plan"):
            return {"errors": errors, "session": None, "deleted": [], "reverted": [],
                    "need": [m["path"] for m in body["manifest"]
                             if m["sha256"] and m["path"] not in self.pushed
                             and m["path"] not in self.refused]}
        missing = [m["path"] for m in body["manifest"]
                   if m["sha256"] and m["path"] not in self.pushed
                   and m["path"] not in body["files"]]
        if errors or missing:
            return {"aborted": True, "errors": errors, "need": missing}
        self.pushed.update(body["files"])
        return {"aborted": False, "written": sorted(body["files"]), "deleted": [],
                "reverted": [], "errors": [], "need": [], "conflicts": [],
                "cache_cleared": None, "preprod": {"url": "https://pp"}}


def test_envoi_en_un_lot(site):
    write(site, "index.php", "<?php // v2")
    client = FakeApi()
    report, skipped, _ = cli.sync(str(site), {"site_id": 10}, client)
    assert report["written"] == ["index.php"] and skipped == []
    assert client.pushed["index.php"] == base64.b64encode(b"<?php // v2").decode()
    assert [c[0] for c in client.calls] == ["plan", "push"]
    assert client.calls[1][1]["partial"] is False


def test_envoi_decoupe_en_lots(site, monkeypatch):
    monkeypatch.setattr(cli, "BATCH_B64_CHARS", 100)
    for name in ("a.php", "b.php", "c.php"):
        write(site, name, name * 20)
    client = FakeApi()
    report, _, _ = cli.sync(str(site), {"site_id": 10}, client)
    pushes = [body for kind, body in client.calls if kind == "push"]
    assert [p["partial"] for p in pushes] == [True, True, False]
    # Les lots intermédiaires ne décrivent que leurs fichiers ; le dernier, tout
    assert [len(p["manifest"]) for p in pushes] == [1, 1, 3]
    assert sorted(report["written"]) == ["a.php", "b.php", "c.php"]


def test_fichier_refuse_par_le_serveur_les_autres_partent(site):
    write(site, "index.php", "<?php // v2")
    write(site, "interdit.php", "<?php")
    client = FakeApi(refused={"interdit.php"})
    report, skipped, _ = cli.sync(str(site), {"site_id": 10}, client)
    assert report["written"] == ["index.php"]
    assert skipped == [("interdit.php", "refusé")]


def test_confirmation_exigee_sans_terminal(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(cli.CliError):
        cli.confirm("Déployer ?", assume_yes=False)
    cli.confirm("Déployer ?", assume_yes=True)


def test_commande_hors_dun_dossier_de_travail(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RIPOST_TOKEN", "bzd_test")
    assert cli.main(["push"]) == 1
    assert "ripost pull" in capsys.readouterr().err


class DeviceApi:
    """API de connexion : en attente deux fois, puis autorisée"""
    api_url = "http://test"

    def __init__(self):
        self.polls = 0

    def post(self, path, body=None, timeout=120):
        if path == "/device":
            return {"device_code": "secret", "user_code": "BCDF-GHJK", "interval": 0,
                    "expires_in": 60, "verification_url": "https://app/dashboard/commande?code=BCDF-GHJK"}
        assert path == "/device/token" and body == {"device_code": "secret"}
        self.polls += 1
        if self.polls < 3:
            return {"status": "pending"}
        return {"status": "approved", "token": "bzd_x", "email": "dev@exemple.fr",
                "expires_at": "2027-02-23T00:00:00"}


def test_connexion_par_le_navigateur(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("RIPOST_TOKEN", raising=False)
    monkeypatch.delenv("RIPOST_API_URL", raising=False)
    client = DeviceApi()
    monkeypatch.setattr(cli, "Api", lambda api_url, token=None: client)
    assert cli.main(["login"]) == 0
    out = capsys.readouterr().out
    # Le code et le lien sont affichés ; le secret du poste, jamais
    assert "BCDF-GHJK" in out and "https://app/dashboard/commande" in out
    assert "secret" not in out and client.polls == 3
    path = tmp_path / "ripost" / "credentials.json"
    assert '"token": "bzd_x"' in path.read_text()
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_list_et_ls_listent_les_boutiques():
    parser = cli.build_parser()
    for name in ("sites", "list", "ls"):
        assert parser.parse_args([name]).handler is cli.cmd_sites


def test_help_liste_les_commandes_ou_en_detaille_une(capsys):
    assert cli.main(["help"]) == 0
    listing = capsys.readouterr().out
    assert all(name in listing for name in ("pull", "push", "watch", "deploy"))
    assert cli.main(["help", "push"]) == 0
    assert "--clear-cache" in capsys.readouterr().out
    assert cli.main(["help", "inconnue"]) == 1


# ---------------------------------------------------------------------------
# watch et push en même temps
# ---------------------------------------------------------------------------
def test_deux_commandes_en_meme_temps_attendent_leur_tour(site):
    """Constat du 2026-11-25 : un push lancé pendant un watch échouait sur
    le verrou .git/ripost-index.lock"""
    import threading
    for n in range(30):
        write(site, f"modules/demo/f{n}.php", "<?php // " + str(n))
    results, errors = [], []

    def run():
        try:
            for _ in range(8):
                results.append(project.snapshot_tree(str(site)))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and len(set(results)) == 1


def test_verrou_laisse_par_une_commande_tuee(site, monkeypatch):
    lock = site / ".git" / (project.INDEX_NAME + ".lock")
    lock.write_text("")
    # Verrou récent : on attend, puis on explique
    monkeypatch.setattr(project, "INDEX_LOCK_WAIT_SECONDS", 0.5)
    with pytest.raises(project.ProjectError, match="ripost-index.lock"):
        project.snapshot_tree(str(site))
    # Verrou ancien : retiré sans intervention
    old = lock.stat().st_mtime - 3600
    os.utime(lock, (old, old))
    assert project.snapshot_tree(str(site))
    assert not lock.exists()


def test_push_attend_la_fin_dun_envoi_concurrent(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    calls = []

    class Busy:
        def post(self, path, body=None, timeout=120):
            calls.append(path)
            if len(calls) < 3:
                raise cli.ApiError(409, "Un envoi est déjà en cours sur ce site.")
            return {"ok": True}

    assert cli._post_push(Busy(), 10, {}) == {"ok": True} and len(calls) == 3

    class Blocked:
        def post(self, path, body=None, timeout=120):
            raise cli.ApiError(409, "Un correctif est prêt et attend votre validation")

    # Un autre 409 (site occupé par une intervention) n'est pas réessayé
    with pytest.raises(cli.ApiError):
        cli._post_push(Blocked(), 10, {})


def test_un_seul_watch_par_dossier(site):
    assert cli.watch_running(str(site)) is False
    lock = cli.acquire_watch_lock(str(site))
    assert lock is not None
    # Tant que le premier tient le verrou, aucun autre ne peut le prendre
    assert cli.acquire_watch_lock(str(site)) is None
    assert cli.watch_running(str(site)) is True
    # Verrou relâché à la fin du processus (ici : à la fermeture du fichier),
    # sans rien à nettoyer — même si le watch est tué
    lock.close()
    assert cli.watch_running(str(site)) is False


def test_verrou_de_watch_tenu_par_un_autre_processus(site):
    import subprocess
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys, time; sys.path.insert(0, sys.argv[2]); from ripost_cli import cli;"
         "lock = cli.acquire_watch_lock(sys.argv[1]); print('pris', flush=True); time.sleep(30)",
         str(site), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "pris"
        assert cli.watch_running(str(site)) is True
        holder.kill()  # tué sans ménagement, comme une fenêtre qu'on ferme
        holder.wait()
        assert cli.watch_running(str(site)) is False
    finally:
        holder.kill()


# ---------------------------------------------------------------------------
# open --admin et ripost claude
# ---------------------------------------------------------------------------
def test_open_admin_affiche_le_compte_de_la_preprod(site, monkeypatch, capsys):
    class Client:
        def post(self, path, body=None, timeout=120):
            assert path == "/sites/10/open" and body == {"admin": True}
            return {"url": "https://pp/__gate?t=x&next=/admin1/",
                    "admin": {"url": "https://pp/admin1/", "email": "ripost@preprod.local",
                              "password": "motdepasse"}}

    monkeypatch.setattr(cli, "open_project", lambda: (str(site), {"site_id": 10}, Client()))
    parser = cli.build_parser()
    cli.cmd_open(parser.parse_args(["open", "--admin", "--print"]))
    out = capsys.readouterr().out
    assert "ripost@preprod.local" in out and "Mot de passe : motdepasse" in out
    assert "https://pp/__gate?t=x&next=/admin1/" in out


def test_setup_claude_pose_les_consignes_et_les_autorisations(site):
    from ripost_cli import consignes
    import json
    # Dossier d'une version précédente : CLAUDE.md sans bloc, réglages existants
    (site / "CLAUDE.md").write_text("# Boutique — boutique PrestaShop suivie par Ripost\nancien\n")
    (site / ".claude").mkdir()
    (site / ".claude/settings.json").write_text(json.dumps({
        "model": "opus",
        "permissions": {"allow": ["Bash(npm run build:*)", "Bash(ripost deploy:*)"]}}))
    consignes.install(str(site), "Boutique", "https://boutique.fr")

    text = (site / "CLAUDE.md").read_text()
    assert "ancien" not in text and "ripost open --admin" in text
    assert text.count(consignes.BLOCK_BEGIN) == 1
    settings = json.loads((site / ".claude/settings.json").read_text())
    allow, ask = settings["permissions"]["allow"], settings["permissions"]["ask"]
    assert settings["model"] == "opus" and "Bash(npm run build:*)" in allow
    assert "Bash(ripost push:*)" in allow and "Bash(ripost status:*)" in allow
    # Le déploiement demande toujours l'accord, même s'il avait été autorisé
    assert ask == ["Bash(ripost deploy:*)", "Bash(ripost abandon:*)"]
    assert "Bash(ripost deploy:*)" not in allow

    # Relancée : rien en double, et les notes du développeur sont gardées
    (site / "CLAUDE.md").write_text(text + "\n## Mes notes\nLe thème est dans themes/enfant.\n")
    consignes.install(str(site), "Boutique", "https://boutique.fr")
    again = (site / "CLAUDE.md").read_text()
    assert again.count(consignes.BLOCK_BEGIN) == 1 and "themes/enfant" in again
    assert json.loads((site / ".claude/settings.json").read_text()) == settings
    # Ni les consignes ni les réglages ne partent vers la préproduction
    assert manifest_of(site)[0] == {}


def test_setup_garde_un_fichier_ecrit_par_le_developpeur(site):
    from ripost_cli import consignes
    (site / "CLAUDE.md").write_text("# Mon projet\nMes règles.\n")
    consignes.install(str(site), "Boutique", "https://boutique.fr")
    text = (site / "CLAUDE.md").read_text()
    assert text.startswith("# Mon projet\nMes règles.") and consignes.BLOCK_BEGIN in text


def test_bloc_ecrit_par_une_version_precedente_remplace():
    from ripost_cli import consignes
    old = ("# Notes\n\n<!-- ripost : début (bloc géré par `ripost claude`, ne pas modifier) -->\n"
           "anciennes consignes\n<!-- ripost : fin -->\n\nSuite.\n")
    merged = consignes.merge_block(old, "nouvelles \\1 consignes")
    assert "anciennes" not in merged and "nouvelles \\1 consignes" in merged
    assert merged.startswith("# Notes") and merged.endswith("Suite.\n")
    assert merged.count("ripost : début") == 1


def test_setup_codex_et_cursor(site, monkeypatch, capsys):
    monkeypatch.chdir(site)
    assert cli.main(["setup", "codex", "cursor"]) == 0
    agents = (site / "AGENTS.md").read_text()
    rule = (site / ".cursor/rules/ripost.mdc").read_text()
    assert "ripost deploy" in agents and "Boutique" in agents
    assert rule.startswith("---\n") and "alwaysApply: true" in rule and "ripost deploy" in rule
    # Claude Code n'est configuré que si on le demande
    assert not (site / ".claude").exists()
    # Rien de tout cela ne part vers la préproduction ni n'encombre git
    assert manifest_of(site)[0] == {}
    status = project.git(str(site), "status", "--porcelain")
    assert "AGENTS.md" not in status and ".cursor" not in status
    # Relancée : un seul bloc
    assert cli.main(["setup", "codex"]) == 0
    assert (site / "AGENTS.md").read_text().count("ripost : début") == 1


def test_setup_sans_argument_liste_les_assistants(capsys):
    assert cli.main(["setup"]) == 0
    out = capsys.readouterr().out
    assert all(name in out for name in ("claude", "codex", "cursor", "vscode"))


def test_setup_assistant_inconnu(site, monkeypatch, capsys):
    monkeypatch.chdir(site)
    assert cli.main(["setup", "copilot"]) == 1
    assert "Disponibles" in capsys.readouterr().err


def test_setup_vscode_pose_les_taches(site, monkeypatch):
    import json
    from ripost_cli import consignes
    monkeypatch.chdir(site)
    (site / ".vscode").mkdir()
    (site / ".vscode/tasks.json").write_text(json.dumps({
        "version": "2.0.0",
        "tasks": [{"label": "Compiler le thème", "type": "shell", "command": "npm run build"},
                  {"label": "Ripost : ancienne tâche", "type": "shell", "command": "ripost x"}]}))
    assert cli.main(["setup", "vscode"]) == 0
    tasks = json.loads((site / ".vscode/tasks.json").read_text())["tasks"]
    by_label = {t["label"]: t for t in tasks}
    # Les tâches du développeur restent, les nôtres sont remplacées
    assert "Compiler le thème" in by_label and "Ripost : ancienne tâche" not in by_label
    watch = by_label["Ripost : surveiller et envoyer (watch)"]
    assert watch["command"] == "ripost watch" and watch["isBackground"] is True
    assert watch["runOptions"] == {"runOn": "folderOpen"}
    # Le déploiement passe par la commande, qui demande confirmation : pas de --yes
    deploy = by_label["Ripost : déployer sur le site réel"]
    assert deploy["command"] == "ripost deploy" and "--yes" not in deploy["command"]
    assert all("--yes" not in t["command"] for t in tasks)
    # Relancée : rien en double ; jamais envoyé ni vu par git
    assert cli.main(["setup", "vscode"]) == 0
    again = json.loads((site / ".vscode/tasks.json").read_text())["tasks"]
    assert len(again) == len(tasks) == 1 + len(consignes.vscode_tasks())
    assert manifest_of(site)[0] == {}
    assert ".vscode" not in project.git(str(site), "status", "--porcelain")


def test_setup_vscode_ne_reecrit_pas_un_fichier_commente(site, monkeypatch, capsys):
    monkeypatch.chdir(site)
    (site / ".vscode").mkdir()
    original = '{\n  // mes tâches\n  "version": "2.0.0", "tasks": []\n}\n'
    (site / ".vscode/tasks.json").write_text(original)
    assert cli.main(["setup", "vscode"]) == 1
    assert (site / ".vscode/tasks.json").read_text() == original
    assert "commentaires" in capsys.readouterr().err


def test_setup_claude_full_pose_skills_hook_et_autorisations(site, monkeypatch, capsys):
    import json
    from ripost_cli import consignes
    monkeypatch.chdir(site)
    # Sans l'option : les consignes seules
    assert cli.main(["setup", "claude"]) == 0
    assert not (site / ".claude/skills").exists()
    (site / ".claude/settings.json").write_text(json.dumps({
        "hooks": {"PostToolUse": [{"matcher": "Write", "hooks": [
            {"type": "command", "command": "npm run lint"}]}]}}))

    assert cli.main(["setup", "claude", "--full"]) == 0
    for name in ("ripost-check", "ripost-debug", "ripost-review"):
        skill = (site / ".claude/skills" / name / "SKILL.md").read_text()
        assert skill.startswith(f"---\nname: {name}\ndescription: ")
    review = (site / ".claude/skills/ripost-review/SKILL.md").read_text()
    assert "git diff refs/ripost/base" in review and "pSQL()" in review
    settings = json.loads((site / ".claude/settings.json").read_text())
    permissions = settings["permissions"]
    assert "Bash(playwright-cli:*)" in permissions["allow"]
    assert "Bash(ripost push:*)" in permissions["allow"]
    assert permissions["ask"] == ["Bash(ripost deploy:*)", "Bash(ripost abandon:*)"]
    assert "Read(./config/settings.inc.php)" in permissions["deny"]
    assert "Read(./.ripost/**)" in permissions["deny"]
    # Le hook du développeur reste, le nôtre s'ajoute
    commands = [h["command"] for entry in settings["hooks"]["PostToolUse"]
                for h in entry["hooks"]]
    assert commands == ["npm run lint", consignes.PHP_LINT_HOOK]

    # Relancée : rien en double ; jamais envoyé ni vu par git
    assert cli.main(["setup", "claude", "--full"]) == 0
    assert json.loads((site / ".claude/settings.json").read_text()) == settings
    assert manifest_of(site)[0] == {}
    assert ".claude" not in project.git(str(site), "status", "--porcelain")


def test_setup_full_nest_pas_mis_en_avant(capsys):
    parser = cli.build_parser()
    for argv in (["--help"], ["setup", "--help"]):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)
        out = capsys.readouterr().out
        assert "--full" not in out and "hook" not in out and "SUPPRESS" not in out


def test_setup_full_ne_change_rien_pour_les_autres_outils(site, monkeypatch):
    monkeypatch.chdir(site)
    assert cli.main(["setup", "codex", "--full"]) == 0
    assert (site / "AGENTS.md").exists() and not (site / ".claude").exists()


def test_setup_full_dune_boutique_en_construction(building):
    from ripost_cli import consignes
    skills = consignes.full_skills(building=True)
    # Pas de déploiement à préparer, et la référence est l'installation d'origine
    assert sorted(skills) == ["ripost-check", "ripost-debug"]
    assert "refs/ripost/origine" in skills["ripost-debug"]
    assert "refs/ripost/base" not in skills["ripost-debug"]


def test_setup_full_en_local_sans_envoi():
    from ripost_cli import consignes
    skills = consignes.full_skills(local=True)
    assert all("ripost push" not in text for text in skills.values())
    assert "boutique locale" in skills["ripost-check"]


def test_hook_php_lint_signale_une_erreur_de_syntaxe(site, monkeypatch, capsys):
    import io
    import json
    import shutil
    from ripost_cli import consignes
    if not shutil.which("php"):
        pytest.skip("PHP absent de ce poste")
    write(site, "modules/demo/demo.php", "<?php echo 'ok';")
    write(site, "modules/demo/casse.php", "<?php function ( {")
    payload = lambda path: {"tool_name": "Write", "tool_input": {"file_path": str(site / path)}}
    assert consignes.php_lint(payload("modules/demo/demo.php")) is None
    # Ni un gabarit ni un fichier supprimé entre-temps ne sont contrôlés
    assert consignes.php_lint(payload("themes/classic/header.tpl")) is None
    assert consignes.php_lint(payload("modules/demo/absent.php")) is None
    assert consignes.php_lint({}) is None

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload("modules/demo/casse.php"))))
    with pytest.raises(SystemExit) as stopped:
        cli.main(["hook", "php-lint"])
    # Code 2 : Claude Code renvoie le message à l'assistant
    assert stopped.value.code == 2
    assert "casse.php" in capsys.readouterr().err
    # Entrée illisible : le hook ne gêne jamais le travail
    monkeypatch.setattr(sys, "stdin", io.StringIO("pas du json"))
    assert cli.main(["hook", "php-lint"]) == 0


def test_second_watch_ne_fait_rien_et_ne_signale_pas_derreur(site, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_project", lambda: (str(site), {"site_id": 10}, None))
    first = cli.acquire_watch_lock(str(site))
    assert cli.main(["watch"]) == 0
    assert "déjà active" in capsys.readouterr().out
    # Le premier garde la main
    assert cli.watch_running(str(site)) is True
    first.close()


def test_open_admin_connexion_automatique(site, monkeypatch, capsys):
    class Client:
        def post(self, path, body=None, timeout=120):
            return {"url": "https://pp/__gate?t=x",
                    "admin": {"url": "https://pp/admin1/", "email": "staff1@preprod.invalid",
                              "password": "motdepasse", "auto_login": True}}

    monkeypatch.setattr(cli, "open_project", lambda: (str(site), {"site_id": 10}, Client()))
    cli.cmd_open(cli.build_parser().parse_args(["open", "--admin", "--print"]))
    out = capsys.readouterr().out
    assert "Connexion automatique avec le compte staff1@preprod.invalid" in out
    assert "motdepasse" in out and "https://pp/__gate?t=x" in out


def test_open_admin_connexion_automatique_indisponible(site, monkeypatch, capsys):
    class Client:
        def post(self, path, body=None, timeout=120):
            return {"url": "https://pp/__gate?t=x&next=/admin1/",
                    "admin": {"url": "https://pp/admin1/", "email": "staff1@preprod.invalid",
                              "password": "motdepasse", "auto_login": False,
                              "auto_login_error": "connexion refusée par PrestaShop"}}

    monkeypatch.setattr(cli, "open_project", lambda: (str(site), {"site_id": 10}, Client()))
    cli.cmd_open(cli.build_parser().parse_args(["open", "--admin", "--print"]))
    out = capsys.readouterr().out
    assert "indisponible (connexion refusée par PrestaShop)" in out
    assert "E-mail : staff1@preprod.invalid" in out and "Mot de passe : motdepasse" in out


# ---------------------------------------------------------------------------
# Boutique en construction (`ripost init`)
# ---------------------------------------------------------------------------
def test_forme_de_la_version_demandee():
    assert cli.parse_release("PrestaShop:9.1.5") == ("prestashop", "9.1.5")
    for spec in ("9.1.5", "prestashop:", ":9.1.5"):
        with pytest.raises(cli.CliError):
            cli.parse_release(spec)


@pytest.fixture
def building(site):
    """Dossier d'une boutique en construction, comme après `ripost init`"""
    config = project.load_config(str(site))
    project.save_config(str(site), {**config, "stage": "building"})
    project.mark_origin(str(site))
    return site


def test_apres_un_envoi_complet_la_reference_avance(building):
    write(building, "index.php", "<?php // v2")
    config = project.load_config(str(building))
    origin = project.git(str(building), "rev-parse", project.ORIGIN_REF).strip()
    report, skipped, tree = cli.sync(str(building), config, FakeApi())
    assert report["written"] == ["index.php"] and skipped == []
    # Tout est sur la préproduction : plus rien à envoyer
    assert manifest_of(building) == ({}, {})
    assert project.base_tree(str(building)) == tree
    # L'état d'origine, lui, ne bouge pas
    assert project.git(str(building), "rev-parse", project.ORIGIN_REF).strip() == origin
    changed = project.git(str(building), "diff", "--name-only", project.ORIGIN_REF, tree)
    assert changed.split() == ["index.php"]


def test_fichier_refuse_la_reference_navance_pas(building):
    write(building, "index.php", "<?php // v2")
    write(building, "refuse.php", "<?php")
    before = project.base_tree(str(building))
    config = project.load_config(str(building))
    report, skipped, _ = cli.sync(str(building), config, FakeApi(refused=["refuse.php"]))
    assert report["written"] == ["index.php"] and dict(skipped) == {"refuse.php": "refusé"}
    assert project.base_tree(str(building)) == before


def test_site_en_ligne_la_reference_reste_celle_du_site(site):
    write(site, "index.php", "<?php // v2")
    before = project.base_tree(str(site))
    cli.sync(str(site), project.load_config(str(site)), FakeApi())
    assert project.base_tree(str(site)) == before


def test_deploy_et_abandon_refuses_en_construction(building, monkeypatch, capsys):
    monkeypatch.chdir(building)
    monkeypatch.setattr(cli, "connect", lambda require_token=True: FakeApi())
    for command in (["deploy", "--yes"], ["abandon", "--yes"]):
        assert cli.main(command) == 1
        assert "ripost golive" in capsys.readouterr().err


def test_consignes_dune_boutique_en_construction(building):
    from ripost_cli import consignes
    lines = consignes.install(str(building), "ma-boutique",
                              "https://ma-boutique-7.preprod.exemple.fr", building=True)
    assert lines
    text = (building / "CLAUDE.md").read_text()
    assert "en construction" in text and "refs/ripost/origine" in text
    assert "ripost deploy -m" not in text


def test_init_cree_la_boutique_puis_telecharge(tmp_path, monkeypatch, capsys):
    archive = tmp_path / "part.zip"
    with zipfile.ZipFile(archive, "w") as zip_file:
        zip_file.writestr("index.php", "<?php")
        zip_file.writestr("themes/classic/index.tpl", "tpl")
    posted = []

    class InitApi:
        api_url = "https://api.test"

        def post(self, path, body=None, timeout=120):
            posted.append((path, body))
            if path == "/sites/init":
                return {"created": True, "site": {
                    "id": 7, "name": "ma-boutique", "stage": "building",
                    "url": "https://ma-boutique-7.preprod.exemple.fr"}}
            return {"state": "running", "final": True, "message": "La préproduction est prête.",
                    "preprod": {"url": "https://ma-boutique-7.preprod.exemple.fr"}}

        def get(self, path, timeout=120):
            return {"snapshot_id": 3, "snapshot_at": "2026-11-27T10:00:00",
                    "parts": [{"number": 1, "url": archive.as_uri()}]}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "connect", lambda require_token=True: InitApi())
    assert cli.main(["init", "prestashop:9.1.5", "ma-boutique", "--demo"]) == 0
    assert posted[0] == ("/sites/init", {"platform": "prestashop", "version": "9.1.5",
                                         "name": "ma-boutique", "demo": True})
    target = tmp_path / "ma-boutique"
    config = project.load_config(str(target))
    assert config["stage"] == "building" and config["site_id"] == 7
    assert (target / "index.php").is_file()
    assert project.git(str(target), "rev-parse", project.ORIGIN_REF).strip()
    assert "en construction" in (target / "CLAUDE.md").read_text()
    assert "pas encore en ligne" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Sites WordPress
# ---------------------------------------------------------------------------
@pytest.fixture
def wp_site(tmp_path):
    """Site WordPress extrait puis initialisé, comme après `ripost pull`"""
    write(tmp_path, "index.php", "<?php // WordPress")
    write(tmp_path, "wp-includes/version.php", "<?php $wp_version = '6.8.3';")
    write(tmp_path, "wp-content/themes/astra-child/style.css", "/* v1 */")
    write(tmp_path, "wp-content/plugins/demo/demo.php", "<?php // demo")
    write(tmp_path, "wp-content/uploads/2026/11/photo.jpg", b"\xff\xd8")
    project.save_config(tmp_path, {"site_id": 20, "site_url": "https://blog.fr",
                                   "site_name": "Blog", "platform": "wordpress"})
    project.init_repository(str(tmp_path), "Référence")
    return tmp_path


def _sans_vocabulaire_prestashop(text):
    lowered = text.lower()
    assert "prestashop" not in lowered and "back-office" not in lowered
    # « module » est le mot de PrestaShop ; node_modules/ n'en est pas un
    assert "smarty" not in lowered and not re.search(r"(?<![\w_])modules?\b", lowered)


def test_plateforme_par_defaut_des_anciens_dossiers(site, tmp_path_factory):
    # Dossier d'une version précédente : pas de plateforme enregistrée
    assert project.platform_of(str(site)) == "prestashop"
    assert project.platform_of(str(tmp_path_factory.mktemp("vide"))) == "prestashop"
    assert cli._platform({}) == "prestashop" and cli._platform({"platform": "WordPress"}) == "wordpress"


def test_wordpress_exclusions(wp_site):
    assert project.platform_of(str(wp_site)) == "wordpress"
    assert manifest_of(wp_site) == ({}, {})
    write(wp_site, "wp-config.php", "<?php define('DB_PASSWORD', 'x');")
    write(wp_site, "wp-content/uploads/2026/11/autre.jpg", b"\xff\xd8")
    write(wp_site, "wp-content/uploads/extension/sauvegarde.zip", b"PK")
    write(wp_site, "wp-content/cache/page.html", "<html>")
    write(wp_site, "wp-content/upgrade/tmp.php", "<?php")
    write(wp_site, ".env", "SECRET=1")
    write(wp_site, "CLAUDE.md", "consignes")
    write(wp_site, "wp-content/plugins/demo/demo.php", "<?php // v2")
    # var/ n'est un dossier de cache que pour PrestaShop
    write(wp_site, "var/note.txt", "fichier du site")
    manifest, skipped = manifest_of(wp_site)
    assert manifest == {"wp-content/plugins/demo/demo.php": sha("<?php // v2"),
                        "var/note.txt": sha("fichier du site")}
    assert skipped == {}
    status = project.git(str(wp_site), "status", "--porcelain")
    assert "wp-config.php" not in status and "uploads" not in status


def test_wordpress_extraction_sans_wp_config(tmp_path):
    archive = tmp_path / "part.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("index.php", "<?php")
        z.writestr("wp-config.php", "secrets")
        z.writestr("wp-content/themes/astra/style.css", "x")
    dest = tmp_path / "site"
    dest.mkdir()
    assert project.safe_extract(str(archive), str(dest), "wordpress") == 2
    assert not (dest / "wp-config.php").exists()


def test_consignes_wordpress(wp_site):
    from ripost_cli import consignes
    consignes.install(str(wp_site), "Blog", "https://blog.fr")
    text = (wp_site / "CLAUDE.md").read_text()
    _sans_vocabulaire_prestashop(text)
    assert text.startswith(consignes.BLOCK_BEGIN)
    for expected in ("site WordPress suivi par Ripost", "wp-content/plugins/",
                     "wp-content/themes/", "wp-content/mu-plugins/", "thème enfant",
                     "add_action", "wp-includes/", "wp-admin/", "wp-config.php",
                     "WP-CLI", "ripost cache", "ripost deploy -m", "administration"):
        assert expected in text, expected


def test_consignes_wordpress_en_construction():
    from ripost_cli import consignes
    text = consignes.render("mon-site", "https://mon-site-8.preprod.exemple.fr",
                            building=True, platform="wordpress")
    _sans_vocabulaire_prestashop(text)
    assert "site WordPress en construction" in text and "WordPress d'origine" in text
    assert "ripost deploy -m" not in text and "thème enfant" in text


def test_ancien_claude_md_prestashop_remplace_par_les_consignes_wordpress(wp_site):
    from ripost_cli import consignes
    (wp_site / "CLAUDE.md").write_text(
        "# Blog — boutique PrestaShop suivie par Ripost\nancien\n")
    consignes.install(str(wp_site), "Blog", "https://blog.fr")
    text = (wp_site / "CLAUDE.md").read_text()
    assert "ancien" not in text and text.count(consignes.BLOCK_BEGIN) == 1
    _sans_vocabulaire_prestashop(text)


def test_setup_full_wordpress(wp_site, monkeypatch):
    import json
    monkeypatch.chdir(wp_site)
    assert cli.main(["setup", "claude", "--full"]) == 0
    for name in ("ripost-check", "ripost-debug", "ripost-review"):
        _sans_vocabulaire_prestashop(
            (wp_site / ".claude/skills" / name / "SKILL.md").read_text())
    review = (wp_site / ".claude/skills/ripost-review/SKILL.md").read_text()
    assert "$wpdb->prepare()" in review and "wp_verify_nonce()" in review
    settings = json.loads((wp_site / ".claude/settings.json").read_text())
    assert "Read(./wp-config.php)" in settings["permissions"]["deny"]
    assert manifest_of(wp_site)[0] == {}


def test_setup_wordpress_codex_cursor_vscode(wp_site, monkeypatch):
    import json
    monkeypatch.chdir(wp_site)
    assert cli.main(["setup", "codex", "cursor", "vscode"]) == 0
    _sans_vocabulaire_prestashop((wp_site / "AGENTS.md").read_text())
    rule = (wp_site / ".cursor/rules/ripost.mdc").read_text()
    _sans_vocabulaire_prestashop(rule)
    assert "ce site WordPress" in rule
    tasks = (wp_site / ".vscode/tasks.json").read_text()
    _sans_vocabulaire_prestashop(tasks)
    labels = [t["label"] for t in json.loads(tasks)["tasks"]]
    assert "Ripost : ouvrir l'administration de la préproduction" in labels
    assert manifest_of(wp_site)[0] == {}


def test_forme_de_la_version_wordpress():
    assert cli.parse_release("WordPress:6.8.3") == ("wordpress", "6.8.3")
    with pytest.raises(cli.CliError, match="Plateforme inconnue"):
        cli.parse_release("joomla:5.2")


def _init_api(archive, posted, platform_in_response=True):
    class InitApi:
        api_url = "https://api.test"

        def post(self, path, body=None, timeout=120):
            posted.append((path, body))
            if path == "/sites/init":
                site = {"id": 8, "name": "mon-site", "stage": "building",
                        "url": "https://mon-site-8.preprod.exemple.fr"}
                if platform_in_response:
                    site["platform"] = "wordpress"
                return {"created": True, "site": site}
            return {"state": "running", "final": True, "message": "La préproduction est prête.",
                    "preprod": {"url": "https://mon-site-8.preprod.exemple.fr"}}

        def get(self, path, timeout=120):
            return {"snapshot_id": 4, "snapshot_at": "2026-11-29T10:00:00",
                    "parts": [{"number": 1, "url": archive.as_uri()}]}

    return InitApi()


@pytest.mark.parametrize("platform_in_response", [True, False])
def test_init_wordpress(tmp_path, monkeypatch, capsys, platform_in_response):
    archive = tmp_path / "part.zip"
    with zipfile.ZipFile(archive, "w") as zip_file:
        zip_file.writestr("index.php", "<?php")
        zip_file.writestr("wp-config.php", "secrets")
        zip_file.writestr("wp-content/themes/twentytwentyfive/style.css", "css")
    posted = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "connect", lambda require_token=True:
                        _init_api(archive, posted, platform_in_response))
    assert cli.main(["init", "wordpress:6.8.3", "mon-site"]) == 0
    assert posted[0] == ("/sites/init", {"platform": "wordpress", "version": "6.8.3",
                                         "name": "mon-site", "demo": False})
    target = tmp_path / "mon-site"
    config = project.load_config(str(target))
    assert config["platform"] == "wordpress" and config["stage"] == "building"
    assert not (target / "wp-config.php").exists()
    text = (target / "CLAUDE.md").read_text()
    assert "site WordPress en construction" in text
    _sans_vocabulaire_prestashop(text)
    out = capsys.readouterr().out
    assert "Site « mon-site » créé : WordPress 6.8.3" in out
    assert "ouvre l'administration" in out
    _sans_vocabulaire_prestashop(out)


def test_init_wordpress_refuse_demo(monkeypatch, capsys):
    monkeypatch.setattr(cli, "connect", lambda require_token=True: FakeApi())
    assert cli.main(["init", "wordpress:6.8.3", "mon-site", "--demo"]) == 1
    assert "--demo" in capsys.readouterr().err


def test_pull_enregistre_la_plateforme(tmp_path, monkeypatch):
    archive = tmp_path / "part.zip"
    with zipfile.ZipFile(archive, "w") as zip_file:
        zip_file.writestr("index.php", "<?php")

    class PullApi:
        api_url = "https://api.test"

        def __init__(self, site):
            self.site = site

        def post(self, path, body=None, timeout=120):
            return {"state": "running", "final": True, "message": "Prête.",
                    "preprod": {"url": "https://pp"}}

        def get(self, path, timeout=120):
            if path == "/sites":
                return {"sites": [self.site]}
            return {"snapshot_id": 1, "snapshot_at": "2026-11-29T10:00:00",
                    "parts": [{"number": 1, "url": archive.as_uri()}]}

    monkeypatch.chdir(tmp_path)
    wp = {"id": 21, "name": "Blog", "url": "https://blog.fr", "platform": "wordpress"}
    monkeypatch.setattr(cli, "connect", lambda require_token=True: PullApi(wp))
    assert cli.main(["pull", "21"]) == 0
    assert project.load_config(str(tmp_path / "blog"))["platform"] == "wordpress"
    assert "WordPress" in (tmp_path / "blog" / "CLAUDE.md").read_text()
    # Serveur plus ancien, sans la clé : PrestaShop
    ps = {"id": 22, "name": "Boutique", "url": "https://boutique.fr"}
    monkeypatch.setattr(cli, "connect", lambda require_token=True: PullApi(ps))
    assert cli.main(["pull", "22"]) == 0
    assert project.load_config(str(tmp_path / "boutique"))["platform"] == "prestashop"
    assert "boutique PrestaShop" in (tmp_path / "boutique" / "CLAUDE.md").read_text()


def test_sites_signale_wordpress(monkeypatch, capsys):
    class Client:
        def get(self, path):
            return {"sites": [{"id": 1, "name": "Boutique", "url": "https://b.fr"},
                              {"id": 2, "name": "Blog", "url": "https://blog.fr",
                               "platform": "wordpress"}]}

    monkeypatch.setattr(cli, "connect", lambda require_token=True: Client())
    assert cli.main(["sites"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "WordPress" not in lines[0] and "(WordPress)" in lines[1]


def test_open_admin_wordpress(wp_site, monkeypatch, capsys):
    class Client:
        def post(self, path, body=None, timeout=120):
            return {"url": "https://pp/__gate?t=x&next=/wp-admin/",
                    "admin": {"url": "https://pp/wp-admin/", "email": "ripost@preprod.invalid",
                              "password": "motdepasse", "auto_login": False}}

    config = project.load_config(str(wp_site))
    monkeypatch.setattr(cli, "open_project", lambda: (str(wp_site), config, Client()))
    cli.cmd_open(cli.build_parser().parse_args(["open", "--admin", "--print"]))
    out = capsys.readouterr().out
    assert "Administration : https://pp/wp-admin/" in out
    assert "Identifiant (e-mail) : ripost@preprod.invalid" in out
    assert "Mot de passe : motdepasse" in out
    _sans_vocabulaire_prestashop(out)


def test_status_apprend_la_plateforme_de_lapi(site, monkeypatch, capsys):
    class Client:
        def get(self, path, **params):
            return {"site": {"name": "Blog", "url": "https://blog.fr",
                             "platform": "wordpress", "module_on_site": False,
                             "module_host": None},
                    "preprod": None, "session": None, "last_deployment": None}

        def post(self, path, body=None, timeout=120):
            return {"need": [], "deleted": [], "reverted": [], "errors": []}

    config = project.load_config(str(site))
    assert "platform" not in config
    monkeypatch.setattr(cli, "open_project", lambda: (str(site), config, Client()))
    cli.cmd_status(cli.build_parser().parse_args(["status"]))
    assert project.load_config(str(site))["platform"] == "wordpress"
    err = capsys.readouterr().err
    assert "ripost setup claude" in err and "l'extension joint" in err


def test_deploy_refuse_site_wordpress_en_construction(wp_site, monkeypatch, capsys):
    config = project.load_config(str(wp_site))
    project.save_config(str(wp_site), {**config, "stage": "building"})
    monkeypatch.chdir(wp_site)
    monkeypatch.setattr(cli, "connect", lambda require_token=True: FakeApi())
    assert cli.main(["deploy", "--yes"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("Ce site est en construction") and "ripost golive" in err


def test_aide_de_init_mentionne_wordpress(capsys):
    assert cli.main(["help", "init"]) == 0
    assert "wordpress:6.8.3" in capsys.readouterr().out


def test_dossier_par_defaut_au_nom_du_site():
    assert cli.site_dirname({"id": 8, "name": "Fête En Folie"}) == "fete-en-folie"
    assert cli.site_dirname({"id": 1, "name": "La Boutique du Traceur"}) == "la-boutique-du-traceur"
    assert cli.site_dirname({"id": 3, "name": "  L'Atelier & Co. "}) == "l-atelier-co"
    assert cli.site_dirname({"id": 4, "name": "日本"}) == "site-4"


def test_avancement_sans_terminal_ecrit_une_ligne_par_etape(capsys):
    from ripost_cli import progress
    with progress.spinner("Préparation") as task:
        task.update("Préparation")
        task.update("Installation")
    with progress.bar("Téléchargement du code", total=3) as task:
        for _ in range(3):
            task.start_part(10)
            task.advance(10)
            task.step()
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\r" not in out
    assert out.splitlines()[:3] == ["Préparation", "Installation",
                                    "Téléchargement du code (3 parties)…"]
    assert "Téléchargement du code : 3 parties, 30 o" in out


def test_tailles_et_durees_en_francais():
    from ripost_cli import progress
    assert progress.format_bytes(1536) == "1,5 Ko"
    assert progress.format_bytes(5 * 1024 * 1024) == "5,0 Mo"
    assert progress.format_duration(75) == "1 min 15 s"
