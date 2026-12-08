"""
Dossier de travail d'un site : un dépôt git local dont une référence privée
(refs/ripost/base) garde l'état du site réel.

L'écart à envoyer est la différence entre cette référence et le dossier tel
qu'il est sur le disque — fichiers non suivis et non commités compris. Il
est calculé avec un index git à part (.git/ripost-index) : ni l'index ni
les commits du développeur ne sont touchés, il utilise git comme il veut.
"""
import hashlib
import json
import os
import re
import subprocess
import time
import zipfile

CONFIG_DIR = ".ripost"
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
BASE_REF = "refs/ripost/base"
# Site en construction : l'état d'origine (PrestaShop ou WordPress tel
# qu'installé), gardé à part parce que la référence, elle, avance à chaque envoi
ORIGIN_REF = "refs/ripost/origine"
INDEX_NAME = "ripost-index"

PRESTASHOP, WORDPRESS = "prestashop", "wordpress"
PLATFORMS = (PRESTASHOP, WORDPRESS)
# Dossier sans plateforme enregistrée (versions précédentes de la commande)
DEFAULT_PLATFORM = PRESTASHOP

# Jamais extraits ni envoyés : identifiants de base et clés du site
PROTECTED_FILES = (
    "app/config/parameters.php", "app/config/parameters.yml",
    "config/settings.inc.php", ".env",
)
PLATFORM_PROTECTED_FILES = {
    PRESTASHOP: (),
    WORDPRESS: ("wp-config.php",),
}
# Hors du périmètre : outillage local. Le serveur applique les mêmes
# exclusions (developer/session.py du backend).
EXCLUDED_TOP = (CONFIG_DIR,
                # Consignes et réglages des assistants (ripost setup)
                ".claude", "CLAUDE.md", "AGENTS.md", ".cursor", ".vscode",
                # Journaux des tests de navigateur des assistants
                ".playwright-cli")
# Caches, journaux et médias propres à chaque plateforme (chemins depuis la
# racine du site ; wp-content/uploads couvre aussi le dossier de l'extension)
PLATFORM_EXCLUDED_TOP = {
    PRESTASHOP: ("var", "cache", "log"),
    WORDPRESS: ("wp-content/uploads", "wp-content/cache", "wp-content/upgrade"),
}
EXCLUDED_ANYWHERE = ("node_modules", ".DS_Store")
# Préproduction locale (`pull --local`) : le site tourne DANS le dossier, et
# PrestaShop y écrit en fonctionnant (miniatures, caches de configuration et
# de thème, fichiers téléversés). Rien de cela n'est du code à déployer.
LOCAL_EXCLUDED_TOP = ("img", "upload", "download", "config/xml",
                      "translations/cldr")
LOCAL_EXCLUDED_GLOBS = ("themes/*/assets/cache/**", "themes/*/cache/**",
                        "modules/*/config_*.xml")

# Chemins que le serveur accepte (mêmes caractères que le module du site)
SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
MAX_FILE_BYTES = 2 * 1024 * 1024

# `ripost watch` et `ripost push` partagent le même index git : celui qui
# arrive pendant que l'autre travaille attend son tour au lieu d'échouer
INDEX_LOCK_WAIT_SECONDS = 20
# Verrou plus vieux que ça : laissé par une commande tuée, on le retire
INDEX_LOCK_STALE_SECONDS = 120

_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "ripost", "GIT_AUTHOR_EMAIL": "ripost@localhost",
    "GIT_COMMITTER_NAME": "ripost", "GIT_COMMITTER_EMAIL": "ripost@localhost",
}


class ProjectError(Exception):
    """Erreur de dossier de travail (message en français)"""


def git(root: str, *args, env: dict = None, check: bool = True,
        input: str = None) -> str:
    full_env = dict(os.environ)
    full_env.update(env or {})
    try:
        done = subprocess.run(["git", *args], cwd=root, env=full_env,
                              capture_output=True,
                              input=input.encode("utf-8", "surrogateescape")
                              if input is not None else None)
    except FileNotFoundError:
        raise ProjectError("git est introuvable : installez-le pour utiliser ripost.")
    if check and done.returncode != 0:
        raise ProjectError(
            f"git {args[0]} a échoué : "
            f"{done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout.decode("utf-8", "surrogateescape")


def find_root(start: str = None) -> str:
    """Racine du dossier de travail (remonte jusqu'à .ripost/config.json)"""
    current = os.path.abspath(start or os.getcwd())
    while True:
        if os.path.isfile(os.path.join(current, CONFIG_FILE)):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            raise ProjectError(
                "Ce dossier n'est pas un site téléchargé avec `ripost pull`.")
        current = parent


def load_config(root: str) -> dict:
    with open(os.path.join(root, CONFIG_FILE), encoding="utf-8") as fh:
        return json.load(fh)


def normalize_platform(value) -> str:
    """Plateforme d'un site ou d'un dossier ; absente : PrestaShop"""
    return str(value or DEFAULT_PLATFORM).lower()


def platform_of(root: str) -> str:
    """Plateforme enregistrée dans le dossier de travail (défaut : PrestaShop)"""
    try:
        return normalize_platform(load_config(root).get("platform"))
    except (OSError, ValueError):
        return DEFAULT_PLATFORM


def local_of(root: str) -> bool:
    """Vrai pour un dossier dont la préproduction tourne sur le poste"""
    try:
        return bool(load_config(root).get("local"))
    except (OSError, ValueError):
        return False


def excluded_top(platform: str, local: bool = False) -> tuple:
    return (EXCLUDED_TOP + PLATFORM_EXCLUDED_TOP.get(platform, ())
            + (LOCAL_EXCLUDED_TOP if local else ()))


def protected_files(platform: str) -> tuple:
    return PROTECTED_FILES + PLATFORM_PROTECTED_FILES.get(platform, ())


def save_config(root: str, config: dict) -> None:
    os.makedirs(os.path.join(root, CONFIG_DIR), exist_ok=True)
    with open(os.path.join(root, CONFIG_FILE), "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2, ensure_ascii=False)


def _pathspecs(platform: str, local: bool = False) -> list:
    specs = ["."]
    specs += [f":(exclude,top){name}"
              for name in excluded_top(platform, local) + protected_files(platform)]
    if local:
        specs += [f":(exclude,top,glob){pattern}" for pattern in LOCAL_EXCLUDED_GLOBS]
    specs += [f":(exclude,top,glob)**/{name}" for name in EXCLUDED_ANYWHERE]
    specs += [f":(exclude,top,glob)**/{name}/**" for name in EXCLUDED_ANYWHERE]
    return specs


def _index_env(root: str) -> dict:
    git_dir = git(root, "rev-parse", "--absolute-git-dir").strip()
    return {"GIT_INDEX_FILE": os.path.join(git_dir, INDEX_NAME)}


def _glob_regex(pattern: str):
    """Motif de chemin : « * » ne traverse pas les dossiers, « ** » si"""
    out = ""
    for piece in re.split(r"(\*\*|\*)", pattern):
        out += ".*" if piece == "**" else "[^/]*" if piece == "*" else re.escape(piece)
    return re.compile("^" + out + "$")


_LOCAL_GLOB_RES = tuple(_glob_regex(p) for p in LOCAL_EXCLUDED_GLOBS)


def _excluded(path: str, platform: str, local: bool = False) -> bool:
    segments = path.split("/")
    return (any(path == name or path.startswith(name + "/")
                for name in excluded_top(platform, local))
            or path in protected_files(platform)
            or any(s in EXCLUDED_ANYWHERE for s in segments)
            or (local and any(r.match(path) for r in _LOCAL_GLOB_RES)))


def _prune_index(root: str, env: dict, platform: str, local: bool = False) -> None:
    """
    Retire de l'index ce qui n'est pas un fichier du site :
    - les autres dépôts git posés dans le dossier (un autre site téléchargé
      à l'intérieur, par exemple), que git add enregistre comme sous-modules ;
    - ce qu'une exclusion ajoutée depuis met hors du périmètre : git add ne
      retire pas de l'index ce qu'il y a déjà mis.
    """
    staged = git(root, "ls-files", "-s", "-z", env=env)
    drop = []
    for entry in filter(None, staged.split("\0")):
        meta, path = entry.split("\t", 1)
        if meta.startswith("160000 ") or _excluded(path, platform, local):
            drop.append(path)
    if drop:
        git(root, "update-index", "--force-remove", "-z", "--stdin", env=env,
            input="".join(f"{path}\0" for path in drop))


def snapshot_tree(root: str) -> str:
    """
    Arbre git de l'état actuel du dossier (exclusions appliquées).

    -f : les .gitignore livrés avec le site ne doivent rien masquer, ce
    sont des fichiers du site comme les autres.
    """
    env = _index_env(root)
    platform = platform_of(root)
    local = local_of(root)
    lock = env["GIT_INDEX_FILE"] + ".lock"
    deadline = time.monotonic() + INDEX_LOCK_WAIT_SECONDS
    while True:
        try:
            git(root, "add", "-A", "-f", "--", *_pathspecs(platform, local), env=env)
            _prune_index(root, env, platform, local)
            return git(root, "write-tree", env=env).strip()
        except ProjectError as e:
            if ".lock" not in str(e):
                raise
            try:
                if time.time() - os.path.getmtime(lock) > INDEX_LOCK_STALE_SECONDS:
                    os.remove(lock)
                    continue
            except OSError:
                pass  # verrou déjà relâché : on réessaie tout de suite
            if time.monotonic() > deadline:
                raise ProjectError(
                    "Une autre commande ripost occupe ce dossier depuis trop "
                    "longtemps. Si aucune ne tourne, supprimez "
                    f"{os.path.relpath(lock, root)} puis recommencez.")
            time.sleep(0.2)


def base_tree(root: str) -> str:
    return git(root, "rev-parse", f"{BASE_REF}^{{tree}}").strip()


def set_base(root: str, tree: str, message: str) -> None:
    """Fait de cet arbre la nouvelle référence (l'état du site réel)"""
    parent = git(root, "rev-parse", "--verify", "--quiet", BASE_REF,
                 check=False).strip()
    args = ["commit-tree", tree, "-m", message]
    if parent:
        args += ["-p", parent]
    commit = git(root, *args, env=_GIT_IDENTITY).strip()
    git(root, "update-ref", BASE_REF, commit)


def mark_origin(root: str) -> None:
    """Garde la référence actuelle comme état d'origine (refs/ripost/origine)"""
    commit = git(root, "rev-parse", "--verify", BASE_REF).strip()
    git(root, "update-ref", ORIGIN_REF, commit)


def ensure_git_excludes(root: str) -> None:
    """
    Hors du suivi git du développeur : l'outillage local et les secrets.
    Complète .git/info/exclude sans rien y répéter (dossier d'une version
    précédente de la commande, nouvel assistant configuré).
    """
    exclude = os.path.join(root, ".git", "info", "exclude")
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    present = set()
    if os.path.exists(exclude):
        with open(exclude, encoding="utf-8") as fh:
            present = {line.strip() for line in fh}
    platform = platform_of(root)
    missing = [f"/{name}"
               for name in excluded_top(platform) + protected_files(platform)
               if f"/{name}" not in present]
    if missing:
        with open(exclude, "a", encoding="utf-8") as fh:
            fh.write("\n# ripost\n" + "".join(f"{line}\n" for line in missing))


def init_repository(root: str, message: str) -> None:
    """Dépôt git du dossier fraîchement extrait + référence initiale"""
    git(root, "init", "-q")
    for key, value in (("core.autocrlf", "false"), ("core.safecrlf", "false"),
                       ("core.fileMode", "false")):
        git(root, "config", key, value)
    ensure_git_excludes(root)
    git(root, "add", "-A", "-f", "--", *_pathspecs(platform_of(root), local_of(root)))
    git(root, "commit", "-q", "--allow-empty", "-m", message, env=_GIT_IDENTITY)
    set_base(root, snapshot_tree(root), message)


def base_content(root: str, path: str):
    """Contenu d'un fichier dans la référence (l'état du site), None s'il n'y est pas"""
    done = subprocess.run(["git", "cat-file", "blob", f"{BASE_REF}:{path}"],
                          cwd=root, capture_output=True)
    return done.stdout if done.returncode == 0 else None


def changed_paths(root: str, tree: str) -> list:
    """[(statut, chemin)] entre la référence et l'arbre : A, M, D ou T"""
    raw = git(root, "diff-tree", "-r", "--no-renames", "--name-status", "-z",
              base_tree(root), tree)
    fields = raw.split("\0")
    return [(fields[i], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def build_manifest(root: str):
    """
    État voulu de tous les fichiers qui diffèrent de la référence.

    Returns:
        (manifest, skipped, tree) — manifest: [{path, sha256 | None}],
        skipped: [(chemin, raison)] des fichiers qui ne peuvent pas partir
    """
    tree = snapshot_tree(root)
    manifest, skipped = [], []
    for status, path in changed_paths(root, tree):
        if not SAFE_PATH_RE.match(path):
            skipped.append((path, "nom avec espace, accent ou caractère spécial"))
            continue
        if status == "D":
            manifest.append({"path": path, "sha256": None})
            continue
        full = os.path.join(root, path)
        if os.path.islink(full):
            skipped.append((path, "lien symbolique"))
        elif os.path.getsize(full) > MAX_FILE_BYTES:
            skipped.append((path, f"plus de {MAX_FILE_BYTES // (1024 * 1024)} Mo"))
        else:
            manifest.append({"path": path, "sha256": file_sha256(full)})
    return manifest, skipped, tree


# ---------------------------------------------------------------------------
# Extraction des archives de code
# ---------------------------------------------------------------------------
def _skip_member(rel: str, platform: str, keep_protected: bool = False) -> bool:
    segments = rel.split("/")
    return ((rel in protected_files(platform) and not keep_protected)
            or ".git" in segments or segments[0] == CONFIG_DIR)


def safe_extract(zip_path: str, dest: str, platform: str = DEFAULT_PLATFORM,
                 keep_protected: bool = False) -> int:
    """
    Extrait une archive de code dans dest. Refuse tout chemin qui en sort ;
    n'écrit ni les identifiants du site (parameters.php, wp-config.php…) ni
    d'éventuels dossiers .git. `keep_protected` : préproduction locale, les
    fichiers d'identifiants sont extraits pour être réécrits vers la base du
    poste (ripost_cli/local.py) — ils ne sont de toute façon jamais envoyés.

    Returns:
        Nombre de fichiers écrits
    """
    dest_real = os.path.realpath(dest)
    written = 0
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            rel = member.filename.replace("\\", "/").lstrip("/")
            rel = "/".join(s for s in rel.split("/") if s not in ("", "."))
            if not rel or member.is_dir() or _skip_member(rel, platform, keep_protected):
                continue
            target = os.path.realpath(os.path.join(dest_real, rel))
            if not target.startswith(dest_real + os.sep):
                raise ProjectError(f"Archive invalide : chemin hors du dossier ({member.filename})")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(member) as source, open(target, "wb") as out:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    out.write(block)
            written += 1
    return written
