"""
Commande `ripost` : travailler en local sur le code d'un site (boutique
PrestaShop ou site WordPress), l'essayer sur sa préproduction, puis le
déployer sur le site réel.

    ripost login                      (autorisation depuis le navigateur)
    ripost pull <site> [dossier] [--local]
    ripost up | down                  (préproduction locale, Docker)
    ripost init prestashop:<version>|wordpress:<version> <nom> [dossier]
    ripost push | watch | status | open [--admin] | logs | cache
    ripost setup claude|codex|cursor|vscode   (assistant de code, tâches de l'éditeur)
    ripost deploy -m "message"
"""
import argparse
import base64
import getpass
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import webbrowser

from ripost_cli import __version__, api as api_module, consignes, local, progress, project
from ripost_cli.api import Api, ApiError
from ripost_cli.project import ProjectError

# Volume de contenu par requête d'envoi (l'entrée de l'API accepte 8 Mo)
BATCH_B64_CHARS = 3 * 1024 * 1024
WATCH_INTERVAL_SECONDS = 1.0
PREPROD_POLL_SECONDS = 10
DEPLOY_POLL_SECONDS = 3
DEPLOY_WAIT_SECONDS = 600
TERMINAL_DEPLOY_STATUSES = ("applied", "failed", "rejected")
# Le serveur n'accepte qu'un envoi à la fois par site : un push lancé pendant
# que watch envoie attend son tour
PUSH_BUSY_RETRIES = 15
WATCH_LOCK_FILE = os.path.join(project.CONFIG_DIR, "watch.lock")


class CliError(Exception):
    """Erreur à afficher telle quelle, code de sortie 1"""


def say(message: str = "") -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def connect(require_token: bool = True) -> Api:
    credentials = api_module.load_credentials()
    if require_token and not credentials.get("token"):
        raise CliError("Non connecté. Lancez `ripost login`.")
    return Api(credentials["api_url"], credentials.get("token"))


def open_project():
    """(racine, configuration, api) du dossier de travail courant"""
    root = project.find_root()
    return root, project.load_config(root), connect()


def confirm(question: str, assume_yes: bool) -> None:
    """
    Accord explicite avant une action sur le site réel. Sans terminal
    interactif (commande lancée par un agent), --yes est obligatoire.
    """
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise CliError(
            "Confirmation requise : relancez avec --yes, uniquement si le "
            "développeur l'a demandé explicitement.")
    if input(f"{question} [oui/N] ").strip().lower() not in ("oui", "o", "yes", "y"):
        raise CliError("Annulé.")


# ---------------------------------------------------------------------------
# Plateforme du site : le vocabulaire suit (contrat WordPress, « Plateforme »)
# ---------------------------------------------------------------------------
PLATFORM_LABELS = {project.PRESTASHOP: "PrestaShop", project.WORDPRESS: "WordPress"}


def _platform(source: dict) -> str:
    """Plateforme d'un site de l'API ou d'une configuration ; absente : PrestaShop"""
    return project.normalize_platform((source or {}).get("platform"))


def _wordpress(source: dict) -> bool:
    return _platform(source) == project.WORDPRESS


def _admin_label(source: dict) -> str:
    """« l'administration » (WordPress) ou « le back-office » (PrestaShop)"""
    return "l'administration" if _wordpress(source) else "le back-office"


def _site_noun(source: dict) -> str:
    """« ce site » (WordPress) ou « cette boutique » (PrestaShop)"""
    return "ce site" if _wordpress(source) else "cette boutique"


# ---------------------------------------------------------------------------
# Connexion
# ---------------------------------------------------------------------------
def _login_with_browser(client: Api, name: str) -> dict:
    """
    Connexion par le navigateur : le développeur autorise ce poste depuis sa
    session de l'espace client. Aucun mot de passe ne passe par le terminal.
    """
    started = client.post("/device", {"name": name})
    url = started["verification_url"]
    say(f"Code de ce poste : {started['user_code']}")
    if sys.stdout.isatty() and webbrowser.open(url):
        say("Votre navigateur s'ouvre : vérifiez que le même code s'y affiche, "
            "puis autorisez.")
    say(f"Lien à ouvrir si rien ne s'affiche : {url}")
    deadline = time.monotonic() + started["expires_in"]
    with progress.spinner("En attente de votre autorisation dans le navigateur") as task:
        while time.monotonic() < deadline:
            time.sleep(started["interval"])
            response = client.post("/device/token",
                                   {"device_code": started["device_code"]})
            if response.get("status") != "pending":
                task.done("Poste autorisé")
                return response
        task.fail("Délai dépassé")
    raise CliError("Délai dépassé sans autorisation. Relancez `ripost login`.")


def _login_with_password(client: Api, name: str, email: str = None) -> dict:
    """Secours sans navigateur : mot de passe, puis code reçu par email"""
    email = email or input("Email : ").strip()
    password = getpass.getpass("Mot de passe : ")
    response = client.post("/login", {"email": email, "password": password,
                                      "name": name})
    if response.get("step") == "code":
        say(response.get("message") or "Un code vous a été envoyé par email.")
        code = input("Code reçu par email : ").strip()
        response = client.post("/login/verify", {
            "challenge_token": response["challenge_token"], "code": code,
            "name": name})
    return response


def cmd_login(args) -> None:
    credentials = api_module.load_credentials()
    api_url = (args.api or credentials["api_url"]).rstrip("/")
    client = Api(api_url)
    name = f"ripost sur {socket.gethostname()}"[:100]
    if args.password:
        response = _login_with_password(client, name, args.email)
    else:
        response = _login_with_browser(client, name)
    api_module.save_credentials({"api_url": api_url, "token": response["token"],
                                 "email": response.get("email")})
    say(f"Connecté : {response.get('email')} "
        f"(jeton valable jusqu'au {str(response.get('expires_at'))[:10]}).")


def cmd_logout(args) -> None:
    try:
        connect().post("/logout")
    except (ApiError, CliError):
        pass  # jeton déjà invalide : il reste à l'oublier localement
    api_module.clear_credentials()
    say("Déconnecté.")


def cmd_whoami(args) -> None:
    me = connect().get("/me")
    say(f"{me['email']} ({me['role']})")


# ---------------------------------------------------------------------------
# Sites, préproduction, téléchargement
# ---------------------------------------------------------------------------
def cmd_sites(args) -> None:
    sites = connect().get("/sites")["sites"]
    if not sites:
        say("Aucun site accessible avec ce compte.")
    for site in sites:
        say(f"{site['id']:>5}  {site['name']}  {site['url']}"
            + ("  (WordPress)" if _wordpress(site) else "")
            + ("  (en construction)" if site.get("stage") == "building" else ""))


def resolve_site(client: Api, wanted: str) -> dict:
    sites = client.get("/sites")["sites"]
    if wanted.isdigit():
        matches = [s for s in sites if s["id"] == int(wanted)]
    else:
        needle = wanted.lower()
        matches = [s for s in sites
                   if needle in s["name"].lower() or needle in s["url"].lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CliError(f"Aucun site ne correspond à « {wanted} ». "
                       "Voir `ripost sites`.")
    listed = "\n".join(f"  {s['id']}  {s['name']}  {s['url']}" for s in matches)
    raise CliError(f"Plusieurs sites correspondent à « {wanted} » :\n"
                   f"{listed}\nPrécisez avec le numéro.")


def wait_for_preprod(client: Api, site_id: int) -> dict:
    """Attend que la préproduction soit prête (création à la demande)"""
    ensured = client.post(f"/sites/{site_id}/preprod")
    if ensured["state"] == "running":
        say(ensured["message"])
        return ensured["preprod"]
    # Chaque étape annoncée par le serveur est cochée quand la suivante arrive
    with progress.spinner(ensured["message"]) as task:
        while not ensured["final"] and ensured["state"] != "running":
            time.sleep(PREPROD_POLL_SECONDS)
            ensured = client.post(f"/sites/{site_id}/preprod")
            task.update(ensured["message"])
        if ensured["state"] == "running":
            return ensured["preprod"]
        task.fail(ensured["message"])
    if ensured["state"] == "install_failed":
        # Le message dit comment reprendre : il est déjà affiché
        raise CliError("L'installation n'a pas abouti.")
    raise CliError("La préproduction n'a pas pu être préparée.")


def cmd_preprod(args) -> None:
    _, config, client = open_project()
    if local.is_local(config):
        say("La préproduction de ce dossier tourne sur votre poste : `ripost up`.")
        return
    preprod = wait_for_preprod(client, config["site_id"])
    say(f"{preprod['url']}{_expiry(preprod, ' — ')}")


def _expiry(preprod: dict, prefix: str = "") -> str:
    """« expire le … », ou rien pour une préproduction durable"""
    if not preprod.get("expires_at"):
        return ""
    return f"{prefix}expire le {str(preprod['expires_at'])[:16]}"


def _building(config: dict) -> bool:
    return config.get("stage") == "building"


def building_refusal(config: dict) -> str:
    return (f"{_site_noun(config).capitalize()} est en construction : il n'y a pas "
            "encore de site en ligne. La mise en ligne se fera avec `ripost golive`.")


def _download(url: str, dest: str, task=None) -> None:
    """Télécharge vers dest ; task (barre d'avancement) suit les octets reçus"""
    with urllib.request.urlopen(url, timeout=300) as response, \
            open(dest, "wb") as out:
        if task:
            task.start_part(int(response.headers.get("Content-Length") or 0) or None)
        while True:
            block = response.read(256 * 1024)
            if not block:
                break
            out.write(block)
            if task:
                task.advance(len(block))


def _download_parts(label: str, parts: list, destination, extract=None) -> int:
    """
    Télécharge les archives une à une derrière une seule barre d'avancement.
    extract(chemin) traite chaque archive reçue et retourne un nombre de
    fichiers ; la somme est retournée.
    """
    files = 0
    with progress.bar(label, len(parts)) as task:
        for part in parts:
            path = destination(part)
            try:
                _download(part["url"], path, task)
            except OSError as e:
                raise CliError(f"Téléchargement interrompu : {e}")
            if extract:
                files += extract(path)
            task.step()
    return files


def cmd_pull(args) -> None:
    client = connect()
    site = resolve_site(client, args.site)
    target = _target_dir(args.directory, site)
    if args.local:
        _checkout_local(client, site, target, args.port, args.fresh)
    else:
        _checkout(client, site, target)


def site_dirname(site: dict) -> str:
    """
    Dossier par défaut d'un site : son nom sans accents, en minuscules, mots
    séparés par des tirets (« Fête En Folie » -> fete-en-folie). Nom sans
    lettre ni chiffre : site-<numéro>.
    """
    name = unicodedata.normalize("NFKD", str(site.get("name") or ""))
    name = name.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", name).strip("-")[:60].rstrip("-")
    return slug or f"site-{site['id']}"


def _target_dir(directory, site: dict) -> str:
    target = os.path.abspath(directory or site_dirname(site))
    if os.path.exists(target) and os.listdir(target):
        raise CliError(
            f"{target} existe déjà et n'est pas vide. La mise à jour d'un "
            "dossier existant n'est pas encore prise en charge : indiquez "
            "un nouveau dossier en dernier argument (par exemple "
            f"{os.path.basename(target)}-2).")
    return target


def _checkout(client: Api, site: dict, target: str) -> None:
    """Attend la préproduction, télécharge le code, pose le dépôt git"""
    building = site.get("stage") == "building"
    platform = _platform(site)
    wait_for_preprod(client, site["id"])
    code = client.get(f"/sites/{site['id']}/code")
    os.makedirs(target, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        def extract(archive: str) -> int:
            count = project.safe_extract(archive, target, platform)
            os.remove(archive)
            return count

        files = _download_parts(
            "Téléchargement du code", code["parts"],
            lambda part: os.path.join(tmp, f"part-{part['number']}.zip"), extract)

    project.save_config(target, {
        "api_url": client.api_url, "site_id": site["id"],
        "site_name": site["name"], "site_url": site["url"],
        "snapshot_id": code["snapshot_id"], "platform": platform,
        **({"stage": "building"} if building else {}),
    })
    consignes.install(target, site["name"], site["url"], building=building,
                      platform=platform)
    with progress.spinner("Création du dépôt git local"):
        project.init_repository(
            target, f"Référence : {site['name']} au {code['snapshot_at'][:10]}")
    if building:
        project.mark_origin(target)
    say(f"{files} fichiers dans {target}\n"
        f"Ouvrez ce dossier dans VS Code, puis `ripost watch` pour envoyer "
        f"vos modifications sur la préproduction au fil de l'eau.\n"
        f"Le dossier est configuré pour Claude Code ; pour un autre "
        f"assistant : `ripost setup codex` ou `ripost setup cursor`.")


RELEASE_EXAMPLES = "prestashop:9.1.5 ou wordpress:6.8.3"


def parse_release(spec: str):
    """« prestashop:9.1.5 » -> ('prestashop', '9.1.5') ; idem wordpress:6.8.3"""
    platform, _, version = spec.partition(":")
    if not platform or not version:
        raise CliError("Version attendue sous la forme plateforme:version, "
                       f"par exemple {RELEASE_EXAMPLES}.")
    platform = platform.lower()
    if platform not in project.PLATFORMS:
        raise CliError(f"Plateforme inconnue : {platform}. Disponibles : "
                       f"{', '.join(project.PLATFORMS)} (par exemple {RELEASE_EXAMPLES}).")
    return platform, version


def cmd_init(args) -> None:
    client = connect()
    platform, version = parse_release(args.release)
    if args.demo and platform != project.PRESTASHOP:
        raise CliError("--demo (produits de démonstration) n'existe pas pour "
                       "un site WordPress.")
    created = client.post("/sites/init", {
        "platform": platform, "version": version, "name": args.name,
        "demo": args.demo})
    # Serveur plus ancien : la plateforme n'est pas renvoyée, c'est la demandée
    site = {"platform": platform, **created["site"]}
    target = _target_dir(args.directory, site)
    label = PLATFORM_LABELS[platform]
    if _wordpress(site):
        say(f"Site « {site['name']} » "
            + ("créé" if created.get("created") else "repris")
            + f" : {label} {version}, en construction.")
    else:
        say(f"Boutique « {site['name']} » "
            + ("créée" if created.get("created") else "reprise")
            + f" : {label} {version}, en construction.")
    _checkout(client, site, target)
    say(f"{_site_noun(site).capitalize()} n'est pas encore en ligne : sa "
        "préproduction fait référence et ne s'efface pas. `ripost open "
        f"--admin` ouvre {_admin_label(site)}.")


# ---------------------------------------------------------------------------
# Préproduction locale (ripost_cli/local.py)
# ---------------------------------------------------------------------------
COPY_POLL_SECONDS = 5
LOCAL_ONLY = ("Cette commande concerne une préproduction locale "
              "(dossier téléchargé avec `ripost pull --local`).")


def _checkout_local(client: Api, site: dict, target: str, port: int,
                    fresh: bool) -> None:
    """
    Copie du site pour le poste : code, base aux données personnelles déjà
    réécrites sur le serveur du site, environnement Docker, dépôt git.
    """
    if _wordpress(site):
        raise CliError("La préproduction locale n'existe pas encore pour un "
                       "site WordPress.")
    if site.get("stage") == "building":
        raise CliError("Ce site est en construction : sa préproduction est "
                       "hébergée (`ripost pull` sans --local).")
    site_id = site["id"]
    copy = client.post(f"/sites/{site_id}/copy", {"fresh": fresh})
    if not copy.get("final"):
        with progress.spinner(copy["message"]) as task:
            while not copy.get("final"):
                time.sleep(COPY_POLL_SECONDS)
                copy = client.get(f"/sites/{site_id}/copy")
                if not copy.get("final"):
                    task.update(copy["message"])
            if copy.get("state") != "ready":
                task.fail()
    if copy.get("state") != "ready":
        raise CliError(copy.get("message") or "La copie du site n'a pas abouti.")
    if copy.get("storage") == "own":
        say("La copie est dans votre bucket : elle ne passe pas par Ripost.")
    emptied = (copy.get("db") or {}).get("emptied_tables") or []
    if emptied:
        say(f"{len(emptied)} table(s) de modules tiers arrivent vides : elles "
            "contenaient des données de clients que la réécriture ne sait pas "
            f"lire ({', '.join(emptied[:5])}{'…' if len(emptied) > 5 else ''}).")
    copy = client.get(f"/sites/{site_id}/copy", host=local.host_of(port))
    setup = copy["local"]

    os.makedirs(target, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        def extract(archive: str) -> int:
            count = project.safe_extract(archive, target, project.PRESTASHOP,
                                         keep_protected=True)
            os.remove(archive)
            return count

        files = _download_parts(
            "Téléchargement du code", copy["code"]["parts"],
            lambda part: os.path.join(tmp, f"part-{part['number']}.zip"), extract)
    dump_dir = os.path.join(local.local_dir(target), local.DUMP_DIR)
    os.makedirs(dump_dir, exist_ok=True)
    _download_parts(
        "Téléchargement de la base", copy["db"]["parts"],
        lambda part: os.path.join(dump_dir, f"part-{int(part['number']):04d}.sql.gz"))

    settings = local.write_environment(target, site, setup, port)
    local.save_statements(target, setup["statements"])
    local.point_to_local_database(target, settings["db"], settings["table_prefix"])
    local.ensure_standard_dirs(target)
    config = {
        "api_url": client.api_url, "site_id": site_id,
        "site_name": site["name"], "site_url": site["url"],
        "snapshot_id": copy["code"]["snapshot_id"],
        "platform": project.PRESTASHOP, "local": settings,
    }
    project.save_config(target, config)
    consignes.install(target, site["name"], site["url"], platform=project.PRESTASHOP,
                      local=True)
    with progress.spinner("Création du dépôt git local"):
        project.init_repository(
            target, f"Référence : {site['name']} au {copy['code']['snapshot_at'][:10]}")
    say(f"{files} fichiers dans {target}")
    if setup.get("php_version") and not setup["php_version"].startswith(settings["php"]):
        warn(f"Le site tourne en PHP {setup['php_version']} ; la boutique "
             f"locale utilisera PHP {settings['php']}, la série la plus "
             "proche encore disponible.")
    if not local.docker_available():
        say("Docker n'est pas disponible sur ce poste : installez Docker "
            "Desktop (ou Docker Engine avec le plugin compose), démarrez-le, "
            f"puis lancez `ripost up` dans {target}.")
        return
    _up(target, config)


def _up(root: str, config: dict) -> None:
    """Démarre la boutique locale ; au premier démarrage, charge la base"""
    settings = local.settings(config)
    say("Démarrage de la boutique locale (la première fois, Docker "
        "construit l'image PHP : quelques minutes)…")
    local.compose(root, "up", "-d", "--build")
    if not settings.get("imported"):
        with progress.spinner("Démarrage de la base locale") as task:
            local.wait_for_database(root, settings["db"])
            task.update("Chargement de la base")
            local.import_database(root, settings["db"], local.load_statements(root))
            local.clear_cache(root)
        settings["imported"] = True
        config["local"] = settings
        project.save_config(root, config)
    admin = local.load_admin(root)
    say(f"Boutique locale : {local.base_url(config)}")
    if admin.get("email"):
        say(f"Back-office : `ripost open --admin` — {admin['email']} / "
            f"{admin.get('password')}")
    say("Les données personnelles de la base ont été réécrites sur le "
        "serveur du site avant la copie. `ripost deploy` applique vos "
        "fichiers modifiés au site réel.")


def _require_local(config: dict) -> None:
    if not local.is_local(config):
        raise CliError(LOCAL_ONLY)


# ---------------------------------------------------------------------------
# Stockage du client : son bucket, ses sauvegardes
# ---------------------------------------------------------------------------
# Dossier des sauvegardes dans le bucket du client, fixé par le module
# installé sur le site. La plateforme le renvoie avec la sauvegarde (champ
# `prefix`) ; à défaut, celui du module Ripost.
BUCKET_PREFIX = "ripost/"


def _backup_prefix(backup: dict) -> str:
    prefix = str(backup.get("prefix") or BUCKET_PREFIX).strip("/")
    return prefix + "/"

STORAGE_HOWTO = (
    "Pour y ranger les copies et les sauvegardes de ce site, renseignez votre "
    "bucket S3 dans le back-office de la boutique, sur la page du module de "
    "la plateforme, rubrique Votre stockage. Ses clés restent sur le serveur du site.")


def _site_target(args):
    """(api, numéro, nom) du site nommé, ou de celui du dossier courant"""
    if getattr(args, "site", None):
        client = connect()
        site = resolve_site(client, args.site)
        return client, site["id"], site["name"]
    _, config, client = open_project()
    return client, config["site_id"], config.get("site_name") or str(config["site_id"])


def _storage_line(storage: dict) -> str:
    where = f"{storage['bucket']} ({storage['host']})"
    return where + (f", dossier {storage['prefix']}" if storage.get("prefix") else "")


def cmd_storage(args) -> None:
    client, site_id, name = _site_target(args)
    state = client.get(f"/sites/{site_id}/storage",
                       test="true" if args.test else "false")
    if not state.get("configured"):
        say(f"{name} : aucun bucket réglé, les copies passent par Ripost "
            "(gardées 24 heures).")
        if not state.get("reachable"):
            warn("Le module du site n'a pas répondu, ou il est antérieur à la "
                 "version 1.3.0.")
        say(STORAGE_HOWTO)
        return
    say(f"{name} : copies et sauvegardes dans votre bucket "
        f"{_storage_line(state['storage'])}.")
    result = state.get("test")
    if result is not None:
        if not result.get("ok"):
            raise CliError(f"Essai du bucket en échec : {result.get('message')}")
        say("Essai réussi : écriture, lecture et suppression.")
    backup = state.get("backup") or {}
    last = (backup.get("last") or {}).get("db")
    say(f"Dernière sauvegarde : {str(last)[:16].replace('T', ' ')}" if last
        else "Aucune sauvegarde pour l'instant : `ripost backup`.")


def cmd_backup(args) -> None:
    client, site_id, name = _site_target(args)
    if args.status:
        say(client.get(f"/sites/{site_id}/backup")["message"])
        return
    backup = client.post(f"/sites/{site_id}/backup")
    if backup.get("started"):
        say(f"Sauvegarde de {name} (code et base) vers votre bucket…")
    if not backup.get("final"):
        with progress.spinner(backup["message"]) as task:
            while not backup.get("final"):
                time.sleep(COPY_POLL_SECONDS)
                backup = client.get(f"/sites/{site_id}/backup")
                if not backup.get("final"):
                    task.update(backup["message"])
            if backup.get("state") != "complete":
                task.fail()
    if backup.get("state") != "complete":
        raise CliError(backup.get("message") or "La sauvegarde n'a pas abouti.")
    say(backup["message"])
    for folder in backup.get("folders") or []:
        say(f"  {_backup_prefix(backup)}{folder}/")
    say(f"Les {backup.get('retention_count', 7)} dernières sont gardées. Elles "
        "contiennent la base d'origine : elles ne se téléchargent que depuis "
        "votre bucket, avec vos clés.")


def cmd_up(args) -> None:
    root = project.find_root()
    config = project.load_config(root)
    _require_local(config)
    _up(root, config)


def cmd_down(args) -> None:
    root = project.find_root()
    config = project.load_config(root)
    _require_local(config)
    local.compose(root, "down")
    say("Boutique locale arrêtée. La base est conservée : `ripost up` la "
        "redémarre.")


def _local_open(root: str, config: dict, args) -> None:
    url = local.base_url(config)
    interactive = sys.stdout.isatty() and not args.print
    if args.admin:
        admin = local.load_admin(root)
        directory = local.admin_dir(root)
        if directory:
            url = f"{url}/{directory}/"
        say(f"Back-office : {url}")
        say(f"E-mail : {admin.get('email') or 'inconnu'}")
        say(f"Mot de passe : {admin.get('password') or 'inconnu'}")
    if not interactive or not webbrowser.open(url):
        if not args.admin:
            say(url)
    elif not args.admin:
        say("Boutique locale ouverte dans le navigateur.")


def _local_status(root: str, config: dict, client: Api) -> None:
    say(f"Site : {config['site_name']} — {config['site_url']}")
    settings = local.settings(config)
    if not settings.get("imported"):
        say("Boutique locale : pas encore démarrée — `ripost up`")
    else:
        say(f"Boutique locale : {local.base_url(config)} (`ripost up` si elle "
            "ne répond pas)")
    manifest, skipped, _ = project.build_manifest(root)
    if manifest:
        say(f"Diffèrent du site réel (`ripost deploy` les appliquerait) : "
            f"{len(manifest)} fichier(s)")
        for entry in manifest:
            say(f"  {'supprimé' if entry['sha256'] is None else 'modifié ':<8} {entry['path']}")
    else:
        say("Aucun fichier ne diffère du site réel.")
    for path, reason in skipped:
        warn(f"Ne peut pas être déployé : {path} — {reason}")
    try:
        status = client.get(f"/sites/{config['site_id']}/status")
    except ApiError as e:
        warn(f"État du site indisponible : {e.message}")
        return
    if status["site"].get("module_on_site") is False:
        warn("Déploiement impossible : le module joint par la plateforme "
             f"est installé sur {status['site']['module_host'] or 'aucune adresse'}, "
             "pas sur ce site. Contactez le support Ripost.")
    last = status.get("last_deployment")
    if last:
        say(f"Dernier déploiement : {last['status']} — {last['title'] or ''}"
            + (f"\n  {last['error']}" if last["error"] else ""))


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _local_batches(root: str, manifest: list) -> list:
    """
    Lots d'envoi d'un déploiement local : pour chaque fichier, son contenu et
    celui de la référence (l'état du site à la copie), sous BATCH_B64_CHARS.
    """
    batches, current, size = [], {"paths": [], "files": {}, "originals": {}}, 0
    for entry in manifest:
        path = entry["path"]
        original = project.base_content(root, path)
        original_b64 = None if original is None else _b64(original)
        content_b64 = None if entry["sha256"] is None else _read_b64(root, path)
        weight = len(original_b64 or "") + len(content_b64 or "")
        if current["paths"] and size + weight > BATCH_B64_CHARS:
            batches.append(current)
            current, size = {"paths": [], "files": {}, "originals": {}}, 0
        current["paths"].append(path)
        current["originals"][path] = original_b64
        if content_b64 is not None:
            current["files"][path] = content_b64
        size += weight
    batches.append(current)
    return batches


def _local_sync(root: str, config: dict, client: Api, manifest: list) -> dict:
    """
    Prépare le déploiement côté serveur à partir du dossier : rien n'est écrit
    nulle part, le serveur construit la liste de ce qu'il appliquera.

    Raises:
        CliError: un fichier est refusé — rien n'est alors déployé
    """
    site_id = config["site_id"]
    batches = _local_batches(root, manifest)
    report = None
    for position, batch in enumerate(batches):
        last = position == len(batches) - 1
        report = _post_push(client, site_id, {
            "manifest": (manifest if last else
                         [m for m in manifest if m["path"] in batch["paths"]]),
            "files": batch["files"], "originals": batch["originals"],
            "partial": not last, "local": True})
        if report.get("errors"):
            break
    if report.get("errors") or report.get("need"):
        try:
            client.post(f"/sites/{site_id}/abandon")
        except ApiError:
            pass  # aucune session n'a été ouverte
        refused = "\n".join(f"  {e['path']} — {e['error']}" for e in report["errors"])
        raise CliError("Le serveur refuse ces fichiers, rien n'a été déployé :\n"
                       + (refused or "  contenus manquants"))
    return report


# ---------------------------------------------------------------------------
# Envoi
# ---------------------------------------------------------------------------
def _post_push(client: Api, site_id: int, body: dict) -> dict:
    """Envoi vers la préproduction, en attendant la fin d'un envoi concurrent"""
    for attempt in range(PUSH_BUSY_RETRIES):
        try:
            return client.post(f"/sites/{site_id}/push", body, timeout=600)
        except ApiError as e:
            busy = e.status == 409 and "envoi est déjà en cours" in e.message
            if not busy or attempt == PUSH_BUSY_RETRIES - 1:
                raise
            time.sleep(1)


def acquire_watch_lock(root: str):
    """
    Verrou « un seul watch par dossier ». Retourne le fichier verrouillé (à
    garder ouvert tant que la surveillance tourne), ou None si un autre
    processus le tient.

    Verrou du système, pas un numéro de processus dans un fichier : il se
    libère tout seul quand le processus disparaît, même tué (fenêtre VS Code
    fermée), et deux lancements simultanés ne peuvent pas le prendre tous
    les deux.
    """
    handle = open(os.path.join(root, WATCH_LOCK_FILE), "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def watch_running(root: str) -> bool:
    """Vrai si un `ripost watch` surveille déjà ce dossier"""
    handle = acquire_watch_lock(root)
    if handle is None:
        return True
    handle.close()  # relâche le verrou pris pour le test
    return False


def _read_b64(root: str, path: str) -> str:
    with open(os.path.join(root, path), "rb") as fh:
        return base64.b64encode(fh.read()).decode("ascii")


def _batches(root: str, paths: list) -> list:
    """Regroupe les contenus à envoyer en lots sous BATCH_B64_CHARS"""
    batches, current, size = [], {}, 0
    for path in paths:
        content = _read_b64(root, path)
        if current and size + len(content) > BATCH_B64_CHARS:
            batches.append(current)
            current, size = {}, 0
        current[path] = content
        size += len(content)
    batches.append(current)
    return batches


def sync(root: str, config: dict, client: Api, clear_cache: bool = False):
    """
    Amène la préproduction à l'état du dossier.

    Returns:
        (report, skipped, tree) — compte rendu cumulé de l'envoi
    """
    site_id = config["site_id"]
    manifest, skipped, tree = project.build_manifest(root)

    def drop_refused(errors: list) -> list:
        # Le serveur refuse ces chemins : l'envoi se fait sans eux
        refused = {e["path"]: e["error"] for e in errors}
        skipped.extend(refused.items())
        return [m for m in manifest if m["path"] not in refused]

    for _ in range(4):
        total = {"written": [], "deleted": [], "reverted": [], "errors": [],
                 "conflicts": [], "cache_cleared": None, "preprod": None}
        plan = client.post(f"/sites/{site_id}/plan", {"manifest": manifest})
        if plan["errors"]:
            manifest = drop_refused(plan["errors"])
            continue
        batches = _batches(root, plan["need"])
        report = None
        for position, batch in enumerate(batches):
            last = position == len(batches) - 1
            report = _post_push(client, site_id, {
                "manifest": (manifest if last else
                             [m for m in manifest if m["path"] in batch]),
                "files": batch, "partial": not last,
                "clear_cache": clear_cache and last})
            if report.get("aborted"):
                break
            _merge(total, report)
        if not report.get("aborted"):
            if _building(config) and not skipped and not total["errors"]:
                # Boutique en construction : la préproduction fait référence,
                # ce qui vient d'y arriver devient le nouveau point de départ
                if tree != project.base_tree(root):
                    project.set_base(root, tree, "Envoi sur la préproduction")
            return total, skipped, tree
        # Rien n'a été écrit par ce lot : sans les fichiers refusés, ou avec
        # les contenus que le serveur réclame, la passe suivante reprend tout
        manifest = drop_refused(report["errors"])
    raise CliError("L'envoi n'a pas abouti après plusieurs essais.")


def _merge(total: dict, report: dict) -> None:
    for key in ("written", "deleted", "reverted", "errors"):
        total[key] += report.get(key) or []
    total["conflicts"] = report.get("conflicts") or []
    total["cache_cleared"] = report.get("cache_cleared") or total["cache_cleared"]
    total["preprod"] = report.get("preprod") or total["preprod"]


def print_report(report: dict, skipped: list, quiet_if_empty: bool = False) -> bool:
    """Affiche le compte rendu d'un envoi. Retourne True si tout est passé."""
    changed = report["written"] + report["deleted"] + report["reverted"]
    if not changed and not skipped and not report["errors"] and quiet_if_empty:
        return True
    stamp = time.strftime("%H:%M:%S")
    for path in report["written"]:
        say(f"{stamp}  envoyé      {path}")
    for path in report["deleted"]:
        say(f"{stamp}  supprimé    {path}")
    for path in report["reverted"]:
        say(f"{stamp}  d'origine   {path}")
    if not changed:
        say(f"{stamp}  la préproduction est à jour")
    if report["cache_cleared"] == "smarty":
        say(f"{stamp}  cache des gabarits vidé")
    elif report["cache_cleared"] == "full":
        say(f"{stamp}  cache vidé")
    for path, reason in skipped:
        warn(f"{stamp}  NON ENVOYÉ  {path} — {reason}")
    for error in report["errors"]:
        warn(f"{stamp}  ERREUR      {error['path']} — {error['error']}")
    if report["conflicts"]:
        warn("Modifiés sur le site réel depuis votre téléchargement (le "
             "déploiement serait refusé) :\n  " + "\n  ".join(report["conflicts"]))
    return not report["errors"] and not skipped


LOCAL_NO_PUSH = ("Rien à envoyer : la boutique locale tourne depuis ce dossier, "
                 "un fichier enregistré est servi tout de suite. `ripost deploy` "
                 "applique vos modifications au site réel.")


def cmd_push(args) -> None:
    root, config, client = open_project()
    if local.is_local(config):
        say(LOCAL_NO_PUSH)
        return
    if watch_running(root):
        say("`ripost watch` tourne déjà sur ce dossier et envoie chaque "
            "fichier enregistré ; ce push confirme seulement l'état.")
    report, skipped, _ = sync(root, config, client, clear_cache=args.clear_cache)
    ok = print_report(report, skipped)
    if report["preprod"]:
        say(f"Préproduction : {report['preprod']['url']} (`ripost open`)")
    if not ok:
        raise CliError("Certains fichiers ne sont pas sur la préproduction.")


def cmd_watch(args) -> None:
    root, config, client = open_project()
    if local.is_local(config):
        say(LOCAL_NO_PUSH)
        return
    lock = acquire_watch_lock(root)
    if lock is None:
        # Pas une erreur : un seul watch suffit, celui-ci n'a rien à faire.
        # Cas courant : VS Code relance la tâche automatique au rechargement
        # de la fenêtre alors qu'il a gardé la précédente en vie.
        say("La surveillance est déjà active sur ce dossier : vos fichiers "
            "partent bien, rien d'autre à lancer.")
        return
    say("Surveillance du dossier — Ctrl+C pour arrêter.")
    last_tree = None
    try:
        while True:
            try:
                tree = project.snapshot_tree(root)
                if tree != last_tree:
                    report, skipped, _ = sync(root, config, client)
                    print_report(report, skipped, quiet_if_empty=last_tree is not None)
                    last_tree = tree
            except ApiError as e:
                # Erreur passagère : on réessaie au tour suivant ; sinon on
                # attend le prochain changement pour ne pas répéter l'erreur
                warn(f"{time.strftime('%H:%M:%S')}  envoi impossible : {e.message}")
                if e.status not in (0, 409, 502, 503):
                    last_tree = tree
            except (CliError, ProjectError) as e:
                # La surveillance ne s'arrête pas sur une erreur locale
                warn(f"{time.strftime('%H:%M:%S')}  {e}")
            time.sleep(WATCH_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        say("\nSurveillance arrêtée.")
    finally:
        lock.close()


def cmd_status(args) -> None:
    root, config, client = open_project()
    if local.is_local(config):
        _local_status(root, config, client)
        return
    site_id = config["site_id"]
    status = client.get(f"/sites/{site_id}/status")
    building = status["site"].get("stage") == "building"
    _remember_platform(root, config, status["site"])
    say(f"Site : {status['site']['name']} — {status['site']['url']}"
        + (" (en construction, pas encore en ligne)" if building else ""))
    if status["site"].get("module_on_site") is False:
        # Serveur plus ancien : la clé est absente, rien à signaler
        connector = "l'extension" if _wordpress(config) else "le module"
        warn(f"Déploiement impossible : {connector} joint par la plateforme "
             f"est installé sur {status['site']['module_host'] or 'aucune adresse'}, "
             "pas sur ce site. Contactez le support Ripost.")
    preprod = status["preprod"]
    if preprod and preprod["status"] == "running":
        say(f"Préproduction : {preprod['url']}"
            + (f" ({_expiry(preprod)})" if _expiry(preprod) else ""))
    else:
        say(f"Préproduction : {preprod['status'] if preprod else 'aucune'} "
            "— `ripost preprod` pour la préparer")
    session = status["session"]
    if session:
        say(f"Session ouverte par {session['user_email']} : "
            f"{len(session['files'])} fichier(s) sur la préproduction")
        for entry in session["files"]:
            say(f"  {entry['action']:<8} {entry['path']}")
        if session["conflicts"]:
            warn("Modifiés sur le site réel depuis votre téléchargement :\n  "
                 + "\n  ".join(session["conflicts"]))
    elif not building:
        say("Aucune session ouverte : rien n'est en attente sur la préproduction.")
    last = status["last_deployment"]
    if last:
        say(f"Dernier déploiement : {last['status']} — {last['title'] or ''}"
            + (f"\n  {last['error']}" if last["error"] else ""))

    manifest, skipped, _ = project.build_manifest(root)
    plan = client.post(f"/sites/{site_id}/plan", {"manifest": manifest})
    pending = plan["need"] + plan["deleted"] + plan["reverted"]
    if pending:
        say(f"En attente d'envoi (`ripost push`) : {len(pending)} fichier(s)")
        for path in pending:
            say(f"  {path}")
    for path, reason in skipped + [(e["path"], e["error"]) for e in plan["errors"]]:
        warn(f"Ne peut pas être envoyé : {path} — {reason}")


def _remember_platform(root: str, config: dict, site: dict) -> None:
    """
    Dossier téléchargé avant que la plateforme soit enregistrée : on la prend
    à l'API. Si elle change les consignes, `ripost setup` les rafraîchit.
    """
    if "platform" not in site:
        return  # serveur plus ancien : rien à apprendre
    platform = _platform(site)
    if _platform(config) == platform and "platform" in config:
        return
    changed = _platform(config) != platform
    config["platform"] = platform
    project.save_config(root, config)
    if changed:
        warn(f"Site {PLATFORM_LABELS.get(platform, platform)} : relancez "
             "`ripost setup claude` (et les autres outils configurés) pour "
             "mettre les consignes à jour.")


def copy_to_clipboard(text: str) -> bool:
    """Copie dans le presse-papiers (macOS, Linux, Windows) ; False si impossible"""
    for command in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["clip"]):
        try:
            subprocess.run(command, input=text.encode("utf-8"), check=True,
                           timeout=5, capture_output=True)
            return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def cmd_open(args) -> None:
    root, config, client = open_project()
    if local.is_local(config):
        _local_open(root, config, args)
        return
    opened = client.post(f"/sites/{config['site_id']}/open",
                         {"admin": True} if args.admin else None)
    url = opened["url"]
    interactive = sys.stdout.isatty() and not args.print
    if args.admin:
        admin = opened.get("admin")
        if not admin:
            raise CliError("Le serveur ne propose pas encore l'ouverture de "
                           f"{_admin_label(config)}.")
        # Compte dédié à cette préproduction, créé à sa mise en place : les
        # vrais comptes du site y sont anonymisés. WordPress : connexion
        # automatique par wp-login.php, identifiant = l'e-mail ou le login
        wordpress = _wordpress(config)
        say(f"{'Administration' if wordpress else 'Back-office'} : {admin['url']}")
        if admin.get("auto_login"):
            say(f"Connexion automatique avec le compte {admin['email']} : le "
                "lien ouvre directement le tableau de bord.")
            say(f"Si la page de connexion s'affiche quand même — mot de passe : "
                f"{admin['password']}")
        else:
            if admin.get("auto_login_error"):
                say(f"Connexion automatique indisponible ({admin['auto_login_error']}) : "
                    "connectez-vous avec ce compte.")
            say(f"{'Identifiant (e-mail)' if wordpress else 'E-mail'} : {admin['email']}")
            # Affiché en plus d'être copié : un presse-papiers écrasé entre-temps
            # donnerait un refus de connexion inexplicable
            copied = interactive and copy_to_clipboard(admin["password"] or "")
            say(f"Mot de passe : {admin['password']}"
                + (" (copié dans le presse-papiers)" if copied else ""))
    if not interactive or not webbrowser.open(url):
        say(url)
    elif not args.admin:
        say("Préproduction ouverte dans le navigateur.")


def cmd_logs(args) -> None:
    root, config, client = open_project()
    if local.is_local(config):
        try:
            local.compose(root, "logs", "--tail", str(args.lines),
                          *(["--follow"] if args.follow else []), "web", check=False)
        except KeyboardInterrupt:
            say()
        return
    path = f"/sites/{config['site_id']}/logs"
    after = None
    try:
        while True:
            lines = client.get(path, lines=args.lines, after=after)["lines"]
            for entry in lines:
                say(entry["line"])
            if lines:
                after = lines[-1]["ts"]
            if not args.follow:
                return
            time.sleep(2)
    except KeyboardInterrupt:
        say()


def cmd_cache(args) -> None:
    root, config, client = open_project()
    if local.is_local(config):
        local.clear_cache(root)
        say("Cache de la boutique locale vidé (la première page sera plus lente).")
        return
    client.post(f"/sites/{config['site_id']}/cache/clear")
    say("Cache de la préproduction vidé (la première page sera plus lente).")


def cmd_setup(args) -> None:
    if not args.assistants:
        say("Ce que `ripost setup` sait configurer pour ce dossier :")
        for key, (label, _) in consignes.ASSISTANTS.items():
            say(f"  ripost setup {key:<8} {label}")
        return
    root = project.find_root()
    config = project.load_config(root)
    for assistant in args.assistants:
        say(f"{consignes.ASSISTANTS.get(assistant, (assistant,))[0]} :")
        for line in consignes.install(root, config["site_name"],
                                      config["site_url"], assistant,
                                      building=_building(config),
                                      platform=_platform(config),
                                      local=local.is_local(config),
                                      full=args.full):
            say(f"  {line}")
    say("Ces fichiers sont lus à l'ouverture du dossier : rouvrez-le dans "
        "l'outil concerné s'il est déjà ouvert.")


def cmd_hook(args) -> None:
    """
    Appelée par Claude Code, pas à la main : les réglages posés par
    `ripost setup claude --full` la branchent après chaque fichier écrit.
    Le code de sortie 2 renvoie le message à l'assistant.
    """
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return
    error = consignes.php_lint(payload)
    if error:
        warn(f"Erreur de syntaxe PHP (`php -l`, PHP de ce poste) — corrige-la "
             f"avant de continuer :\n{error}")
        sys.exit(2)


# ---------------------------------------------------------------------------
# Déploiement
# ---------------------------------------------------------------------------
def cmd_deploy(args) -> None:
    root, config, client = open_project()
    if _building(config):
        raise CliError(building_refusal(config))
    site_id = config["site_id"]
    manifest, skipped, tree = project.build_manifest(root)
    if local.is_local(config):
        # Préproduction locale : le dossier EST ce qui a été essayé
        if skipped:
            raise CliError("Ces fichiers ne peuvent pas être déployés :\n"
                           + "\n".join(f"  {path} — {reason}" for path, reason in skipped)
                           + "\nRenommez-les ou retirez-les, puis relancez.")
        if not manifest:
            raise CliError("Rien à déployer : aucun fichier ne diffère du site.")
        files = [{"path": m["path"],
                  "action": "delete" if m["sha256"] is None
                  else "create" if project.base_content(root, m["path"]) is None
                  else "replace"} for m in manifest]
    else:
        plan = client.post(f"/sites/{site_id}/plan", {"manifest": manifest})
        pending = plan["need"] + plan["deleted"] + plan["reverted"]
        if pending or plan["errors"] or skipped:
            raise CliError(
                "Le dossier et la préproduction diffèrent : lancez `ripost push`, "
                "vérifiez la préproduction, puis relancez le déploiement.")
        session = plan["session"]
        if not session or not session["files"]:
            raise CliError("Rien à déployer : aucun fichier ne diffère du site.")
        files = session["files"]

    say(f"Déploiement sur {config['site_url']} — {len(files)} fichier(s) :")
    for entry in files:
        say(f"  {entry['action']:<8} {entry['path']}")
    message = args.message
    if message is None and not args.yes and sys.stdin.isatty():
        # Lancée à la main sans -m (tâche VS Code, terminal) : on le demande
        message = input("Titre du déploiement, pour l'historique du site "
                        "(facultatif) : ").strip()
    confirm(f"Appliquer ces modifications au site réel {config['site_url']} ?",
            args.yes)
    if local.is_local(config):
        _local_sync(root, config, client, manifest)

    deployment = client.post(f"/sites/{site_id}/deploy",
                             {"message": message or ""})["deployment"]
    deadline = time.monotonic() + DEPLOY_WAIT_SECONDS
    with progress.spinner("Déploiement (sauvegarde, écriture, contrôle de santé)") as task:
        while deployment["status"] not in TERMINAL_DEPLOY_STATUSES:
            if time.monotonic() > deadline:
                task.fail("Déploiement toujours en cours")
                raise CliError("Toujours en cours après 10 minutes. Suivez l'état "
                               "avec `ripost status`.")
            time.sleep(DEPLOY_POLL_SECONDS)
            deployment = client.get(
                f"/sites/{site_id}/deployments/{deployment['id']}")["deployment"]
        if deployment["status"] != "applied":
            task.fail("Déploiement non appliqué")

    if deployment["status"] != "applied":
        raise CliError(
            "Déploiement non appliqué, le site réel est intact.\n"
            f"{deployment['error'] or ''}\n"
            + ("Vos fichiers locaux ne sont pas touchés."
               if local.is_local(config) else
               "La préproduction est remise dans l'état du site ; vos fichiers "
               "locaux ne sont pas touchés."))
    # Le site réel porte maintenant cet état : c'est la nouvelle référence
    project.set_base(root, tree, f"Déploiement {deployment['id']} : "
                                 f"{deployment['title'] or ''}".strip())
    say(f"Déployé sur {config['site_url']}.")


def cmd_abandon(args) -> None:
    _, config, client = open_project()
    if _building(config):
        raise CliError(building_refusal(config))
    if local.is_local(config):
        # Rien à défaire sur le poste : seul un déploiement interrompu laisse
        # une session ouverte côté serveur
        client.post(f"/sites/{config['site_id']}/abandon")
        say("Déploiement en attente annulé. Vos fichiers locaux ne sont pas touchés.")
        return
    confirm("Annuler toutes vos modifications sur la préproduction "
            "(vos fichiers locaux ne sont pas touchés) ?", args.yes)
    client.post(f"/sites/{config['site_id']}/abandon")
    say("Session fermée : la préproduction revient à l'état du site réel.")


# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ripost",
        description="Développer sur la préproduction d'un site Ripost "
                    "(PrestaShop ou WordPress), puis déployer.")
    parser.add_argument("--version", action="version", version=f"ripost {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="commande")

    def add(name, handler, help_text, aliases=()):
        sub = commands.add_parser(name, help=help_text, description=help_text,
                                  aliases=list(aliases))
        sub.set_defaults(handler=handler)
        return sub

    login = add("login", cmd_login, "Se connecter en autorisant ce poste depuis le navigateur")
    login.add_argument("--password", action="store_true",
                       help="Sans navigateur : mot de passe puis code reçu par email")
    login.add_argument("--email", help="Avec --password")
    login.add_argument("--api", help="Adresse de l'API (défaut : %s)" % api_module.DEFAULT_API_URL)
    add("logout", cmd_logout, "Révoquer le jeton de ce poste")
    add("whoami", cmd_whoami, "Compte connecté")
    add("sites", cmd_sites, "Sites accessibles", aliases=("list", "ls"))

    init = add("init", cmd_init,
               "Créer un site : un PrestaShop ou un WordPress d'origine dans une "
               "préproduction durable")
    init.add_argument("release", metavar="plateforme:version",
                      help=f"Par exemple {RELEASE_EXAMPLES} (versions publiées par l'équipe)")
    init.add_argument("name", metavar="nom",
                      help="Nom court : minuscules, chiffres et tirets (mon-site)")
    init.add_argument("directory", nargs="?",
                      help="Dossier de destination (défaut : le nom)")
    init.add_argument("--demo", action="store_true",
                      help="Installer les produits de démonstration (PrestaShop seulement)")

    pull = add("pull", cmd_pull, "Télécharger le code d'un site dans un nouveau dossier")
    pull.add_argument("site", help="Numéro, nom ou adresse du site")
    pull.add_argument("directory", nargs="?",
                      help="Dossier de destination (défaut : le nom du site en "
                           "minuscules, avec des tirets)")
    pull.add_argument("--local", action="store_true",
                      help="Préproduction sur ce poste (Docker) : copie du code et "
                           "de la base, données personnelles réécrites sur le "
                           "serveur du site")
    pull.add_argument("--port", type=int, default=local.DEFAULT_PORT,
                      help="Avec --local : port de la boutique locale "
                           f"(défaut : {local.DEFAULT_PORT})")
    pull.add_argument("--fresh", action="store_true",
                      help="Avec --local : refaire la copie du site même si une "
                           "copie de moins de 24 heures existe")
    add("up", cmd_up, "Démarrer la boutique locale (dossier `pull --local`)")
    add("down", cmd_down, "Arrêter la boutique locale")

    storage = add("storage", cmd_storage,
                  "Où vont les copies et les sauvegardes : votre bucket S3 ou Ripost")
    storage.add_argument("site", nargs="?", help="Numéro, nom ou adresse du site "
                                                 "(défaut : celui du dossier)")
    storage.add_argument("--test", action="store_true",
                         help="Faire écrire, relire et supprimer un objet d'essai")
    backup = add("backup", cmd_backup,
                 "Sauvegarder le site (code et base) dans votre bucket S3")
    backup.add_argument("site", nargs="?", help="Numéro, nom ou adresse du site "
                                                "(défaut : celui du dossier)")
    backup.add_argument("--status", action="store_true",
                        help="Afficher l'état de la dernière sauvegarde, sans en lancer")

    add("preprod", cmd_preprod, "Préparer la préproduction si elle n'existe plus")
    add("status", cmd_status, "État de la préproduction et fichiers en attente")
    push = add("push", cmd_push, "Envoyer les modifications sur la préproduction")
    push.add_argument("--clear-cache", action="store_true",
                      help="Vider aussi tous les caches du site")
    add("watch", cmd_watch, "Envoyer chaque fichier dès qu'il est enregistré")
    open_cmd = add("open", cmd_open, "Ouvrir la préproduction dans le navigateur")
    open_cmd.add_argument("--print", action="store_true",
                          help="Afficher le lien au lieu d'ouvrir le navigateur")
    open_cmd.add_argument("--admin", action="store_true",
                          help="Ouvrir le back-office (PrestaShop) ou "
                               "l'administration (WordPress) de la préproduction")
    logs = add("logs", cmd_logs, "Journaux du serveur web de la préproduction")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("-n", "--lines", type=int, default=100)
    add("cache", cmd_cache, "Vider les caches de la préproduction")

    setup = add("setup", cmd_setup,
                "Configurer un assistant de code ou l'éditeur pour ce dossier "
                "(claude, codex, cursor, vscode)")
    setup.add_argument("assistants", nargs="*", metavar="outil",
                       help="claude, codex, cursor, vscode — plusieurs possibles ; aucun : les lister")
    # Pas mise en avant : absente de l'aide et du README
    setup.add_argument("--full", action="store_true", help=argparse.SUPPRESS)
    # Sans texte d'aide : `ripost help` ne la liste pas
    hook = commands.add_parser("hook")
    hook.set_defaults(handler=cmd_hook)
    hook.add_argument("name", choices=("php-lint",))

    deploy = add("deploy", cmd_deploy, "Appliquer les modifications au site réel")
    deploy.add_argument("-m", "--message", help="Titre du déploiement (historique du site)")
    deploy.add_argument("--yes", action="store_true", help="Ne pas demander confirmation")
    abandon = add("abandon", cmd_abandon, "Annuler les modifications sur la préproduction")
    abandon.add_argument("--yes", action="store_true", help="Ne pas demander confirmation")

    def cmd_help(args) -> None:
        """`ripost help` liste les commandes, `ripost help push` détaille l'une d'elles"""
        target = commands.choices.get(args.topic) if args.topic else parser
        if target is None:
            raise CliError(f"Commande inconnue : {args.topic}. `ripost help` les liste toutes.")
        target.print_help()

    help_cmd = add("help", cmd_help, "Lister les commandes, ou détailler l'une d'elles")
    help_cmd.add_argument("topic", nargs="?", metavar="commande")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "handler", None):
        parser.print_help()
        return 0
    try:
        args.handler(args)
        return 0
    except (CliError, ProjectError) as e:
        warn(str(e))
    except ApiError as e:
        warn(e.message)
    except KeyboardInterrupt:
        warn("\nInterrompu.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
