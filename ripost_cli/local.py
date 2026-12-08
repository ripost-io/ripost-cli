"""
Préproduction locale (`ripost pull --local`) : le site tourne sur le poste
du développeur, dans Docker, depuis le dossier de travail lui-même.

- Le code est celui du site ; la base arrive avec les données personnelles
  déjà réécrites sur le serveur du site (le dump d'origine ne quitte jamais
  ce serveur).
- Tout ce que la commande pose vit dans .ripost/local/ (compose, image PHP,
  réglages Apache, compte du back-office) : rien de cela n'est suivi par git
  ni déployé. Les identifiants de base du dossier (parameters.php,
  settings.inc.php) sont réécrits vers la base locale et ne partent jamais.
- La boutique répond sur 127.0.0.1 seulement.

Le serveur fournit le SQL qui adapte la base au poste : aucune règle
PrestaShop n'est écrite ici.
"""
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import time

from ripost_cli import project
from ripost_cli.project import ProjectError

LOCAL_DIR = os.path.join(project.CONFIG_DIR, "local")
COMPOSE_FILE = "compose.yaml"
ADMIN_FILE = "admin.json"
STATEMENTS_FILE = "adaptation.json"
DUMP_DIR = "db"
DEFAULT_PORT = 8080

# Images php:<version>-apache encore construisibles (dépôts Debian en ligne)
SUPPORTED_PHP = ("7.4", "8.0", "8.1", "8.2", "8.3", "8.4")
DEFAULT_PHP = "8.1"
DB_IMAGE = "mariadb:10.11"
DB_NAME = DB_USER = "prestashop"
DB_WAIT_SECONDS = 120

# Dossiers exclus de la copie (images, caches) : PrestaShop et les modules de
# thème les parcourent au démarrage
STANDARD_DIRS = (
    "img", "img/c", "img/p", "img/cms", "img/m", "img/su", "img/st",
    "img/os", "img/co", "img/l", "img/t", "img/genders", "img/scenes",
    "var/cache", "var/logs", "download",
)
_DB_PARAMETER_KEYS = ("database_host", "database_port", "database_name",
                      "database_user", "database_password")
# PrestaShop 1.6 : config/settings.inc.php
_DB_DEFINES = {"database_host": "_DB_SERVER_", "database_name": "_DB_NAME_",
               "database_user": "_DB_USER_", "database_password": "_DB_PASSWD_"}
_ADMIN_DIR_RE = re.compile(r"^admin[A-Za-z0-9_-]*$")

DOCKERFILE = """# Image du site sur le poste (ripost pull --local) — même base que les
# préproductions hébergées de Ripost.
FROM php:{php}-apache

RUN set -eux; \\
    apt-get update; \\
    apt-get install -y --no-install-recommends \\
        curl unzip mariadb-client \\
        libzip-dev libpng-dev libjpeg62-turbo-dev libfreetype6-dev libwebp-dev \\
        libicu-dev libxml2-dev; \\
    docker-php-ext-configure gd --with-freetype --with-jpeg --with-webp; \\
    docker-php-ext-install -j"$(nproc)" \\
        gd intl zip pdo_mysql mysqli opcache bcmath soap exif; \\
    a2enmod rewrite headers expires deflate; \\
    rm -rf /var/lib/apt/lists/*

COPY apache.conf /etc/apache2/conf-available/ripost.conf
RUN a2enconf ripost
COPY php.ini /usr/local/etc/php/conf.d/ripost.ini

EXPOSE 80
"""

PHP_INI = """memory_limit = 512M
upload_max_filesize = 64M
post_max_size = 64M
max_execution_time = 300
max_input_vars = 10000
date.timezone = Europe/Paris
display_errors = On
; Poste de développement : un fichier enregistré est pris tout de suite
opcache.enable = 1
opcache.validate_timestamps = 1
opcache.revalidate_freq = 0
"""

APACHE_CONF = """<Directory /var/www/html>
    Options FollowSymLinks
    AllowOverride All
    Require all granted
</Directory>

# Les images (img/) ne font pas partie de la copie : une image absente du
# dossier est demandée au site réel. InheritDown : la règle vaut aussi dans
# l'hôte virtuel par défaut de l'image.
RewriteEngine On
RewriteOptions InheritDown
RewriteCond %{{DOCUMENT_ROOT}}%{{REQUEST_URI}} !-f
RewriteRule "^/(img/.+|c/.+\\.(?:jpe?g|png|gif|webp|avif)|[0-9]+(?:-[A-Za-z0-9_-]*)?/.+\\.(?:jpe?g|png|gif|webp|avif))$" "{origin}/$1" [R=302,L]
"""

COMPOSE = """# Préproduction locale de {site_name} — écrit par `ripost pull --local`.
# `ripost up` la démarre, `ripost down` l'arrête.
name: {project}
services:
  web:
    build:
      context: .
    ports:
      - "127.0.0.1:{port}:80"
    volumes:
      - ../..:/var/www/html
    environment:{apache_user}
      RIPOST_LOCAL: "1"
    depends_on:
      db:
        condition: service_healthy
  db:
    image: {db_image}
    environment:
      MARIADB_DATABASE: {db_name}
      MARIADB_USER: {db_user}
      MARIADB_PASSWORD: "{db_password}"
      MARIADB_ROOT_PASSWORD: "{db_root_password}"
    command: ["--max-allowed-packet=64M", "--character-set-server=utf8mb4"]
    volumes:
      - db:/var/lib/mysql
    healthcheck:
      test: ["CMD", "healthcheck.sh", "--connect", "--innodb_initialized"]
      interval: 3s
      timeout: 5s
      retries: 40
volumes:
  db:
"""


class DockerMissing(ProjectError):
    """Docker n'est pas installé ou ne tourne pas"""


def local_dir(root: str) -> str:
    return os.path.join(root, LOCAL_DIR)


def settings(config: dict) -> dict:
    """Réglages de la préproduction locale du dossier ({} : dossier ordinaire)"""
    return dict(config.get("local") or {})


def is_local(config: dict) -> bool:
    return bool(config.get("local"))


def host_of(port: int) -> str:
    return f"localhost:{int(port)}"


def base_url(config: dict) -> str:
    return f"http://{host_of(settings(config).get('port') or DEFAULT_PORT)}"


def php_series(version: str) -> str:
    """« 8.1.27 » -> « 8.1 », ramené à une série dont l'image existe encore"""
    match = re.match(r"^(\d+)\.(\d+)", version or "")
    if not match:
        return DEFAULT_PHP
    series = f"{match.group(1)}.{match.group(2)}"
    if series in SUPPORTED_PHP:
        return series
    return SUPPORTED_PHP[0] if series < SUPPORTED_PHP[0] else SUPPORTED_PHP[-1]


def project_name(site_id) -> str:
    return f"ripost-site-{site_id}"


# ---------------------------------------------------------------------------
# Fichiers de l'environnement
# ---------------------------------------------------------------------------
def write_environment(root: str, site: dict, setup: dict, port: int) -> dict:
    """
    Pose .ripost/local/ (image PHP, Apache, compose, compte du back-office)
    et retourne les réglages à enregistrer dans la configuration du dossier.
    """
    directory = local_dir(root)
    os.makedirs(directory, exist_ok=True)
    php = php_series(setup.get("php_version"))
    db_password = secrets.token_hex(12)
    apache_user = ""
    if hasattr(os, "getuid"):
        # Linux : Apache écrit dans le dossier avec le compte du développeur
        # (caches, images) ; sans effet sous Docker Desktop
        apache_user = (f'\n      APACHE_RUN_USER: "#{os.getuid()}"'
                       f'\n      APACHE_RUN_GROUP: "#{os.getgid()}"')
    files = {
        "Dockerfile": DOCKERFILE.format(php=php),
        "php.ini": PHP_INI,
        "apache.conf": APACHE_CONF.format(origin=(site.get("url") or "").rstrip("/")),
        COMPOSE_FILE: COMPOSE.format(
            site_name=" ".join(str(site.get("name") or site["id"]).split()),
            project=project_name(site["id"]),
            port=int(port), apache_user=apache_user, db_image=DB_IMAGE,
            db_name=DB_NAME, db_user=DB_USER, db_password=db_password,
            db_root_password=secrets.token_hex(12)),
    }
    for name, content in files.items():
        with open(os.path.join(directory, name), "w", encoding="utf-8") as fh:
            fh.write(content)
    save_admin(root, setup.get("admin") or {})
    return {
        "port": int(port), "php": php, "imported": False,
        "table_prefix": setup.get("table_prefix") or "ps_",
        "db": {"host": "db", "port": "3306", "name": DB_NAME, "user": DB_USER,
               "password": db_password},
    }


def save_admin(root: str, admin: dict) -> None:
    """Compte du back-office local, lisible du seul développeur"""
    path = os.path.join(local_dir(root), ADMIN_FILE)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(admin, fh, indent=2)


def save_statements(root: str, statements: list) -> None:
    """SQL d'adaptation au poste, gardé jusqu'à l'import (`ripost up`)"""
    with open(os.path.join(local_dir(root), STATEMENTS_FILE), "w", encoding="utf-8") as fh:
        json.dump(statements, fh)


def load_statements(root: str) -> list:
    try:
        with open(os.path.join(local_dir(root), STATEMENTS_FILE), encoding="utf-8") as fh:
            return list(json.load(fh))
    except (OSError, ValueError):
        return []


def load_admin(root: str) -> dict:
    try:
        with open(os.path.join(local_dir(root), ADMIN_FILE), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def admin_dir(root: str):
    """Dossier du back-office (nom aléatoire par boutique), None si introuvable"""
    for name in sorted(os.listdir(root)):
        if (_ADMIN_DIR_RE.match(name) and name != "admin-api"
                and os.path.isdir(os.path.join(root, name, "themes"))):
            return name
    return None


# ---------------------------------------------------------------------------
# Identifiants de base du dossier
# ---------------------------------------------------------------------------
def _php_quote(value: str) -> str:
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


_PHP_STRING = r"(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")"


def patch_parameters(content: str, db: dict) -> str:
    """parameters.php du site avec la base locale ; ses clés restent en place"""
    values = {"database_host": db["host"], "database_port": db["port"],
              "database_name": db["name"], "database_user": db["user"],
              "database_password": db["password"]}
    for key in _DB_PARAMETER_KEYS:
        pattern = re.compile(r"(['\"]" + re.escape(key) + r"['\"]\s*=>\s*)" + _PHP_STRING)
        content = pattern.sub(lambda m, v=values[key]: m.group(1) + _php_quote(v), content)
    return content


def patch_settings_inc(content: str, db: dict) -> str:
    """config/settings.inc.php (PrestaShop 1.6) avec la base locale"""
    values = {"database_host": db["host"], "database_name": db["name"],
              "database_user": db["user"], "database_password": db["password"]}
    for key, constant in _DB_DEFINES.items():
        pattern = re.compile(
            r"(define\(\s*['\"]" + constant + r"['\"]\s*,\s*)" + _PHP_STRING)
        content = pattern.sub(lambda m, v=values[key]: m.group(1) + _php_quote(v), content)
    return content


def generate_parameters(db: dict, table_prefix: str) -> str:
    """parameters.php complet, quand la copie n'en porte pas"""
    payload = b"\xde\xf0\x00\x00" + os.urandom(32)
    entries = {
        "database_host": db["host"], "database_port": db["port"],
        "database_name": db["name"], "database_user": db["user"],
        "database_password": db["password"], "database_prefix": table_prefix,
        "database_engine": "InnoDB", "mailer_transport": "smtp",
        "mailer_host": "127.0.0.1", "mailer_user": "", "mailer_password": "",
        "secret": secrets.token_urlsafe(42), "ps_caching": "CacheMemcache",
        "ps_cache_enable": False, "ps_creation_date": "2020-01-01",
        "locale": "fr-FR", "use_debug_toolbar": False,
        "cookie_key": secrets.token_urlsafe(64)[:56], "cookie_iv": secrets.token_hex(4),
        "new_cookie_key": (payload + hashlib.sha256(payload).digest()).hex(),
    }
    lines = []
    for key, value in entries.items():
        rendered = ("true" if value else "false") if isinstance(value, bool) \
            else _php_quote(str(value))
        lines.append(f"        '{key}' => {rendered},")
    return ("<?php\n// Écrit par `ripost pull --local` (absent de la copie du site)\n"
            "return array(\n    'parameters' => array(\n"
            + "\n".join(lines) + "\n    ),\n);\n")


def point_to_local_database(root: str, db: dict, table_prefix: str) -> str:
    """
    Fait pointer le dossier vers la base locale. Les fichiers touchés sont
    ceux que la commande n'envoie ni ne déploie jamais (project.PROTECTED_FILES).

    Returns:
        Chemin relatif du fichier écrit
    """
    legacy = os.path.join(root, "config", "settings.inc.php")
    parameters = os.path.join(root, "app", "config", "parameters.php")
    if os.path.isfile(parameters) or not os.path.isfile(legacy):
        if os.path.isfile(parameters):
            with open(parameters, encoding="utf-8") as fh:
                content = patch_parameters(fh.read(), db)
        else:
            content = generate_parameters(db, table_prefix)
        os.makedirs(os.path.dirname(parameters), exist_ok=True)
        with open(parameters, "w", encoding="utf-8") as fh:
            fh.write(content)
        return "app/config/parameters.php"
    with open(legacy, encoding="utf-8") as fh:
        content = patch_settings_inc(fh.read(), db)
    with open(legacy, "w", encoding="utf-8") as fh:
        fh.write(content)
    return "config/settings.inc.php"


def ensure_standard_dirs(root: str) -> None:
    for rel in STANDARD_DIRS:
        os.makedirs(os.path.join(root, rel), exist_ok=True)


def clear_cache(root: str) -> int:
    """Vide var/cache (et cache/ en 1.6) du dossier. Retourne le nombre d'entrées retirées."""
    removed = 0
    for rel in ("var/cache", "cache/smarty/compile", "cache/smarty/cache"):
        directory = os.path.join(root, rel)
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            if name in ("index.php", ".htaccess"):
                continue
            path = os.path.join(directory, name)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    continue
            removed += 1
    return removed


# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------
def compose(root: str, *args, input_stream=None, capture: bool = False,
            check: bool = True):
    """
    `docker compose` sur l'environnement du dossier.

    Raises:
        DockerMissing: Docker absent du poste
        ProjectError: commande en échec (check)
    """
    command = ["docker", "compose", "-f", os.path.join(local_dir(root), COMPOSE_FILE), *args]
    try:
        done = subprocess.run(command, stdin=input_stream,
                              capture_output=capture, cwd=root)
    except FileNotFoundError:
        raise DockerMissing(
            "Docker est introuvable. Installez Docker Desktop (ou Docker Engine "
            "avec le plugin compose), démarrez-le, puis lancez `ripost up`.")
    if check and done.returncode != 0:
        detail = (done.stderr or b"").decode("utf-8", "replace").strip() if capture else ""
        raise ProjectError(f"docker compose {args[0]} a échoué"
                           + (f" : {detail[-400:]}" if detail else "."))
    return done


def docker_available() -> bool:
    try:
        return subprocess.run(["docker", "compose", "version"],
                              capture_output=True).returncode == 0
    except OSError:
        return False


def _mysql_args(db: dict) -> list:
    return ["exec", "-T", "db", "mariadb", "--default-character-set=utf8mb4",
            f"-u{db['user']}", f"-p{db['password']}", db["name"]]


def wait_for_database(root: str, db: dict) -> None:
    deadline = time.monotonic() + DB_WAIT_SECONDS
    while time.monotonic() < deadline:
        done = compose(root, *_mysql_args(db), "-e", "SELECT 1", capture=True, check=False)
        if done.returncode == 0:
            return
        time.sleep(2)
    raise ProjectError("La base locale ne répond pas. `ripost logs` montre "
                       "ce que dit Docker.")


def dump_parts(root: str) -> list:
    directory = os.path.join(local_dir(root), DUMP_DIR)
    if not os.path.isdir(directory):
        return []
    return sorted(os.path.join(directory, name) for name in os.listdir(directory)
                  if name.endswith(".sql.gz"))


def sql_stream(parts: list, statements: list):
    """
    Blocs du SQL à jouer : les parts du dump (membres gzip concaténés, lus
    en flux), puis les instructions d'adaptation au poste.
    """
    for part in parts:
        with gzip.open(part, "rb") as fh:
            while True:
                block = fh.read(1024 * 1024)
                if not block:
                    break
                yield block
        yield b"\n"
    for statement in statements:
        yield statement.rstrip().rstrip(";").encode("utf-8") + b";\n"


def import_database(root: str, db: dict, statements: list) -> None:
    """
    Charge le dump dans la base locale puis l'adapte au poste. Le dump est
    supprimé du disque une fois chargé.

    Raises:
        ProjectError: dump absent, ou import refusé par la base
    """
    parts = dump_parts(root)
    if not parts:
        raise ProjectError("La copie de la base n'est plus dans ce dossier : "
                           "refaites `ripost pull --local` dans un nouveau dossier.")
    command = ["docker", "compose", "-f", os.path.join(local_dir(root), COMPOSE_FILE),
               *_mysql_args(db)]
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                   stderr=subprocess.PIPE, cwd=root)
    except FileNotFoundError:
        raise DockerMissing("Docker est introuvable.")
    try:
        for block in sql_stream(parts, statements):
            process.stdin.write(block)
        process.stdin.close()
    except BrokenPipeError:
        pass  # la base a refusé une instruction : son message suit
    error = process.stderr.read().decode("utf-8", "replace").strip()
    if process.wait() != 0:
        raise ProjectError(f"L'import de la base a échoué : {error[-600:]}")
    shutil.rmtree(os.path.join(local_dir(root), DUMP_DIR), ignore_errors=True)
    try:
        os.remove(os.path.join(local_dir(root), STATEMENTS_FILE))
    except OSError:
        pass
