"""
Configuration des assistants de code pour un dossier de travail
(`ripost setup <assistant>` ; `ripost pull` configure Claude Code).

Les mêmes consignes pour tous, posées là où chaque assistant les lit :

- claude : CLAUDE.md, et .claude/settings.json — les commandes ripost sans
  effet sur le site réel passent sans demande d'autorisation, `deploy` et
  `abandon` en exigent toujours une ;
- codex : AGENTS.md, format commun que lisent aussi d'autres assistants ;
- cursor : .cursor/rules/ripost.mdc, règle toujours appliquée ;
- vscode : .vscode/tasks.json — pas un assistant mais l'éditeur lui-même :
  `watch` démarre à l'ouverture du dossier et les actions courantes sont
  dans la palette de commandes, sans rien taper dans un terminal.

Les consignes suivent la plateforme du site (project.platform_of) : un site
WordPress reçoit des consignes WordPress, sans rien de PrestaShop.

Dans CLAUDE.md et AGENTS.md, les consignes tiennent dans un bloc délimité que
la commande remplace à chaque mise à jour, sans toucher à ce que le
développeur écrit autour. Aucun de ces fichiers n'est jamais envoyé
(project.EXCLUDED_TOP).

`ripost setup claude --full` (option absente de l'aide) ajoute de quoi
vérifier, déboguer et relire : des skills dans .claude/skills/, le contrôle
de syntaxe de chaque fichier PHP écrit, et les autorisations qui vont avec.
"""
import json
import os
import re
import shutil
import subprocess

from ripost_cli import project
from ripost_cli.project import ProjectError

BLOCK_BEGIN = "<!-- ripost : début (bloc géré par `ripost setup`, ne pas modifier) -->"
BLOCK_END = "<!-- ripost : fin -->"
# Tout début de bloc, quelle que soit la version de la commande qui l'a écrit
_BLOCK_RE = re.compile(r"<!-- ripost : début[^\n]*-->.*?<!-- ripost : fin -->", re.S)
# Première ligne du CLAUDE.md écrit par les versions sans bloc délimité
_LEGACY_MARK = "boutique PrestaShop suivie par Ripost"

CONSIGNES = """# {site_name} — boutique PrestaShop suivie par Ripost

Ce dossier est une copie du code de la boutique {site_url}, téléchargée avec
la commande `ripost`. Tu y travailles en local ; la commande envoie ensuite
les fichiers modifiés sur une **préproduction** (copie de la boutique, base
anonymisée), puis sur le site réel quand le développeur le décide.

## Commandes

| Commande | Effet |
|---|---|
| `ripost status` | État de la préproduction, fichiers en attente d'envoi |
| `ripost push` | Envoie sur la préproduction tout ce qui diffère du site |
| `ripost watch` | Envoie chaque fichier dès qu'il est enregistré (laisser tourner) |
| `ripost open --print` | Lien d'accès à la préproduction (valable 60 s, ouvre 6 h) |
| `ripost open --admin --print` | Idem vers le back-office, déjà connecté quand c'est possible ; l'e-mail et le mot de passe du compte de la préproduction sont affichés en secours |
| `ripost logs` / `ripost logs --follow` | Journaux du serveur web de la préproduction |
| `ripost cache` | Vide le cache PrestaShop de la préproduction |
| `ripost deploy -m "message"` | Applique les modifications au site réel |
| `ripost abandon` | Annule tout sur la préproduction (les fichiers locaux restent) |

`git diff refs/ripost/base` montre tout ce qui diffère du site réel.

## Règles

- **Ne lance jamais `ripost deploy` ni `ripost abandon` de ta propre
  initiative.** Uniquement quand le développeur le demande explicitement,
  dans ce message-ci. L'option `--yes` suit la même règle.
- Après une modification, envoie-la (`ripost push`) et vérifie le résultat
  sur la préproduction avant de dire que c'est fait.
- Le développeur laisse souvent `ripost watch` tourner : les fichiers
  partent alors tout seuls, une à deux secondes après l'enregistrement.
  `ripost push` reste utilisable et le signale ; il attend son tour et
  confirme ce qui est sur la préproduction. Ne lance pas un second `watch`,
  et ne supprime aucun fichier de verrou dans `.git/`.
- Pour vérifier une page avec curl, échange d'abord le lien contre un cookie :
  `curl -s -c /tmp/pp.jar -o /dev/null -L "$(ripost open --print)"` puis
  `curl -s -b /tmp/pp.jar https://<hôte de la préproduction>/...`.
- Seuls les **fichiers** sont déployés. Une modification faite en base sur la
  préproduction (réglage du back-office, installation de module) n'arrive pas
  sur le site réel : signale-le au développeur quand ton travail en dépend.
- Jamais envoyés, inutile de les modifier : `app/config/parameters.php`,
  `config/settings.inc.php`, `.env`, `var/`, `cache/`, `log/`,
  `node_modules/`. Ils sont absents de ce dossier ou ignorés.
- Un fichier dont le nom contient un espace, un accent ou un caractère
  spécial, ou qui dépasse 2 Mo, ne peut pas être envoyé : renomme-le ou
  préviens le développeur.
- Si le déploiement est refusé pour « dérive », le site réel a changé depuis
  le téléchargement sur les mêmes fichiers. Ne force rien : explique-le au
  développeur.
- Un gabarit `.tpl` envoyé vide le cache Smarty automatiquement. Pour une
  classe PHP, un service ou une configuration, lance `ripost cache`.
"""

# Préproduction locale (`ripost pull --local`) : le site tourne sur le poste
CONSIGNES_LOCAL = """# {site_name} — boutique PrestaShop suivie par Ripost, préproduction locale

Ce dossier est une copie du code de la boutique {site_url}, téléchargée avec
`ripost pull --local`. La boutique **tourne sur ce poste**, dans Docker,
directement depuis ce dossier : un fichier enregistré est servi tout de
suite. Sa base est une copie dont les données personnelles ont été réécrites
(clients, adresses, e-mails factices). Le site réel n'est touché que par
`ripost deploy`.

## Commandes

| Commande | Effet |
|---|---|
| `ripost up` / `ripost down` | Démarre / arrête la boutique locale (Docker) |
| `ripost status` | Adresse locale, fichiers qui diffèrent du site réel |
| `ripost open --print` | Adresse de la boutique locale |
| `ripost open --admin --print` | Adresse du back-office local, e-mail et mot de passe du compte |
| `ripost logs` / `ripost logs --follow` | Journaux du serveur web local |
| `ripost cache` | Vide le cache PrestaShop du dossier |
| `ripost deploy -m "message"` | Applique les modifications au site réel |

`git diff refs/ripost/base` montre tout ce qui diffère du site réel.

## Règles

- **Ne lance jamais `ripost deploy` de ta propre initiative.** Uniquement
  quand le développeur le demande explicitement, dans ce message-ci.
  L'option `--yes` suit la même règle.
- Il n'y a rien à envoyer pour essayer : `ripost push` et `ripost watch`
  ne servent pas ici. Vérifie ton travail sur la boutique locale
  (`curl -s "$(ripost open --print)"`) avant de dire que c'est fait.
- Seuls les **fichiers** sont déployés. Une modification faite en base sur la
  boutique locale (réglage du back-office, installation de module) n'arrive
  pas sur le site réel : signale-le au développeur quand ton travail en dépend.
- PrestaShop écrit dans ce dossier en fonctionnant. Avant un déploiement,
  `ripost status` liste ce qui partirait : si un fichier que personne n'a
  modifié y figure (cache, fichier généré), préviens le développeur au lieu
  de le déployer. Ne partent jamais : `img/`, `upload/`, `download/`,
  `var/`, `cache/`, `log/`, `config/xml/`, les caches de thème,
  `node_modules/`.
- N'édite pas `app/config/parameters.php`, `config/settings.inc.php` ni
  `.env` : ils pointent vers la base locale et ne sont jamais déployés. Ne
  touche pas à `.ripost/`.
- Les images des produits ne sont pas dans la copie : la boutique locale les
  demande au site réel. Une image absente n'est pas un bogue de ton code.
- Aucun e-mail ne part de la boutique locale et les paiements y sont
  désactivés : c'est voulu.
- Un fichier dont le nom contient un espace, un accent ou un caractère
  spécial, ou qui dépasse 2 Mo, ne peut pas être déployé : renomme-le ou
  préviens le développeur.
- Si le déploiement est refusé pour « dérive », le site réel a changé depuis
  le téléchargement sur les mêmes fichiers. Ne force rien : explique-le au
  développeur.
- Pour une classe PHP, un service ou une configuration qui ne semble pas
  pris en compte, lance `ripost cache`.
"""

# Boutique en construction (`ripost init`) : pas encore de site en ligne
CONSIGNES_BUILDING = """# {site_name} — boutique PrestaShop en construction, suivie par Ripost

Ce dossier porte le code d'une boutique créée avec `ripost init`. Elle
n'est pas encore en ligne : elle vit dans une **préproduction** durable
({site_url}), qui fait référence. Tu y travailles en local ; la commande
envoie les fichiers modifiés sur cette préproduction.

## Commandes

| Commande | Effet |
|---|---|
| `ripost status` | État de la préproduction, fichiers en attente d'envoi |
| `ripost push` | Envoie sur la préproduction tout ce qui a changé depuis le dernier envoi |
| `ripost watch` | Envoie chaque fichier dès qu'il est enregistré (laisser tourner) |
| `ripost open --print` | Lien d'accès à la préproduction (valable 60 s, ouvre 6 h) |
| `ripost open --admin --print` | Idem vers le back-office, déjà connecté quand c'est possible |
| `ripost logs` / `ripost logs --follow` | Journaux du serveur web de la préproduction |
| `ripost cache` | Vide le cache PrestaShop de la préproduction |

`ripost status` liste ce qui n'est pas encore envoyé. `git diff
refs/ripost/origine` montre ce qui diffère du PrestaShop d'origine, pour
les fichiers suivis par git.

## Règles

- Après une modification, envoie-la (`ripost push`) et vérifie le résultat
  sur la préproduction avant de dire que c'est fait.
- Le développeur laisse souvent `ripost watch` tourner : les fichiers
  partent alors tout seuls, une à deux secondes après l'enregistrement.
  Ne lance pas un second `watch`, et ne supprime aucun fichier de verrou
  dans `.git/`.
- Il n'y a ni `ripost deploy` ni `ripost abandon` sur une boutique en
  construction : un envoi ne s'annule pas depuis la commande. Avant de
  supprimer ou de réécrire beaucoup de fichiers, demande au développeur.
- Pour vérifier une page avec curl, échange d'abord le lien contre un cookie :
  `curl -s -c /tmp/pp.jar -o /dev/null -L "$(ripost open --print)"` puis
  `curl -s -b /tmp/pp.jar https://<hôte de la préproduction>/...`.
- La base de données de la préproduction fait partie de la boutique : un
  réglage du back-office ou un module installé y reste. Seuls les fichiers
  de ce dossier sont sous git : signale au développeur ce qui a été fait
  en base.
- Jamais envoyés, inutile de les modifier : `app/config/parameters.php`,
  `config/settings.inc.php`, `.env`, `var/`, `cache/`, `log/`,
  `node_modules/`. Ils sont absents de ce dossier ou ignorés.
- Un fichier dont le nom contient un espace, un accent ou un caractère
  spécial, ou qui dépasse 2 Mo, ne peut pas être envoyé : renomme-le ou
  préviens le développeur.
- Un gabarit `.tpl` envoyé vide le cache Smarty automatiquement. Pour une
  classe PHP, un service ou une configuration, lance `ripost cache`.
"""

CONSIGNES_WORDPRESS = """# {site_name} — site WordPress suivi par Ripost

Ce dossier est une copie du code du site WordPress {site_url}, téléchargée
avec la commande `ripost`. Tu y travailles en local ; la commande envoie
ensuite les fichiers modifiés sur une **préproduction** (copie du site, base
anonymisée), puis sur le site réel quand le développeur le décide.

## Commandes

| Commande | Effet |
|---|---|
| `ripost status` | État de la préproduction, fichiers en attente d'envoi |
| `ripost push` | Envoie sur la préproduction tout ce qui diffère du site |
| `ripost watch` | Envoie chaque fichier dès qu'il est enregistré (laisser tourner) |
| `ripost open --print` | Lien d'accès à la préproduction (valable 60 s, ouvre 6 h) |
| `ripost open --admin --print` | Idem vers l'administration (`/wp-admin/`), déjà connecté quand c'est possible ; l'identifiant (l'e-mail) et le mot de passe du compte de la préproduction sont affichés en secours |
| `ripost logs` / `ripost logs --follow` | Journaux du serveur web de la préproduction |
| `ripost cache` | Vide les caches de la préproduction (cache objet, OPcache, extensions de cache) |
| `ripost deploy -m "message"` | Applique les modifications au site réel |
| `ripost abandon` | Annule tout sur la préproduction (les fichiers locaux restent) |

`git diff refs/ripost/base` montre tout ce qui diffère du site réel.

## Règles

- **Ne lance jamais `ripost deploy` ni `ripost abandon` de ta propre
  initiative.** Uniquement quand le développeur le demande explicitement,
  dans ce message-ci. L'option `--yes` suit la même règle.
- Après une modification, envoie-la (`ripost push`) et vérifie le résultat
  sur la préproduction avant de dire que c'est fait.
- Le développeur laisse souvent `ripost watch` tourner : les fichiers
  partent alors tout seuls, une à deux secondes après l'enregistrement.
  `ripost push` reste utilisable et le signale ; il attend son tour et
  confirme ce qui est sur la préproduction. Ne lance pas un second `watch`,
  et ne supprime aucun fichier de verrou dans `.git/`.
- Pour vérifier une page avec curl, échange d'abord le lien contre un cookie :
  `curl -s -c /tmp/pp.jar -o /dev/null -L "$(ripost open --print)"` puis
  `curl -s -b /tmp/pp.jar https://<hôte de la préproduction>/...`.
- Seuls les **fichiers** sont déployés. Une modification faite en base sur la
  préproduction (réglage de l'administration, extension ou thème activé,
  page modifiée) n'arrive pas sur le site réel : signale-le au développeur
  quand ton travail en dépend.
- Jamais envoyés, inutile de les modifier : `wp-config.php`, `.env`,
  `wp-content/uploads/`, `wp-content/cache/`, `wp-content/upgrade/`,
  `node_modules/`. Ils sont absents de ce dossier ou ignorés.
- Un fichier dont le nom contient un espace, un accent ou un caractère
  spécial, ou qui dépasse 2 Mo, ne peut pas être envoyé : renomme-le ou
  préviens le développeur.
- Si le déploiement est refusé pour « dérive », le site réel a changé depuis
  le téléchargement sur les mêmes fichiers. Ne force rien : explique-le au
  développeur.
{wordpress}"""

# Site en construction (`ripost init wordpress:…`) : pas encore en ligne
CONSIGNES_WORDPRESS_BUILDING = """# {site_name} — site WordPress en construction, suivi par Ripost

Ce dossier porte le code d'un site WordPress créé avec `ripost init`. Il
n'est pas encore en ligne : il vit dans une **préproduction** durable
({site_url}), qui fait référence. Tu y travailles en local ; la commande
envoie les fichiers modifiés sur cette préproduction.

## Commandes

| Commande | Effet |
|---|---|
| `ripost status` | État de la préproduction, fichiers en attente d'envoi |
| `ripost push` | Envoie sur la préproduction tout ce qui a changé depuis le dernier envoi |
| `ripost watch` | Envoie chaque fichier dès qu'il est enregistré (laisser tourner) |
| `ripost open --print` | Lien d'accès à la préproduction (valable 60 s, ouvre 6 h) |
| `ripost open --admin --print` | Idem vers l'administration (`/wp-admin/`), déjà connecté quand c'est possible |
| `ripost logs` / `ripost logs --follow` | Journaux du serveur web de la préproduction |
| `ripost cache` | Vide les caches de la préproduction (cache objet, OPcache, extensions de cache) |

`ripost status` liste ce qui n'est pas encore envoyé. `git diff
refs/ripost/origine` montre ce qui diffère du WordPress d'origine, pour
les fichiers suivis par git.

## Règles

- Après une modification, envoie-la (`ripost push`) et vérifie le résultat
  sur la préproduction avant de dire que c'est fait.
- Le développeur laisse souvent `ripost watch` tourner : les fichiers
  partent alors tout seuls, une à deux secondes après l'enregistrement.
  Ne lance pas un second `watch`, et ne supprime aucun fichier de verrou
  dans `.git/`.
- Il n'y a ni `ripost deploy` ni `ripost abandon` sur un site en
  construction : un envoi ne s'annule pas depuis la commande. Avant de
  supprimer ou de réécrire beaucoup de fichiers, demande au développeur.
- Pour vérifier une page avec curl, échange d'abord le lien contre un cookie :
  `curl -s -c /tmp/pp.jar -o /dev/null -L "$(ripost open --print)"` puis
  `curl -s -b /tmp/pp.jar https://<hôte de la préproduction>/...`.
- La base de données de la préproduction fait partie du site : un réglage
  de l'administration, une extension activée ou une page créée y reste.
  Seuls les fichiers de ce dossier sont sous git : signale au développeur
  ce qui a été fait en base.
- Jamais envoyés, inutile de les modifier : `wp-config.php`, `.env`,
  `wp-content/uploads/`, `wp-content/cache/`, `wp-content/upgrade/`,
  `node_modules/`. Ils sont absents de ce dossier ou ignorés.
- Un fichier dont le nom contient un espace, un accent ou un caractère
  spécial, ou qui dépasse 2 Mo, ne peut pas être envoyé : renomme-le ou
  préviens le développeur.
{wordpress}"""

# Commun aux deux consignes WordPress : où mettre le code, ce qui ne se touche pas
_WORDPRESS_RULES = """
## Travailler dans WordPress

- Le code du site vit dans `wp-content/` : extensions dans
  `wp-content/plugins/<extension>/`, thèmes dans `wp-content/themes/<thème>/`,
  code toujours chargé dans `wp-content/mu-plugins/`.
- **Ne modifie jamais le cœur** : `wp-admin/`, `wp-includes/` et les fichiers
  `wp-*.php` de la racine sont remplacés à chaque mise à jour de WordPress.
  Ne touche pas non plus à `wp-config.php` : il n'est jamais envoyé.
- Pas de modification directe d'une extension ou d'un thème tiers : une mise
  à jour l'effacerait. Passe par les crochets (`add_action`, `add_filter`)
  depuis le thème enfant, une extension du site ou un fichier de
  `wp-content/mu-plugins/`.
- Pour adapter l'apparence, utilise un **thème enfant**
  (`wp-content/themes/<thème>-child/`, avec `style.css` et `functions.php`).
  S'il n'existe pas encore, préviens le développeur : l'activer est un
  réglage en base, fait dans l'administration.
- Une nouvelle extension doit être activée dans l'administration (réglage en
  base). Un fichier posé dans `wp-content/mu-plugins/` est chargé sans
  activation : c'est le bon endroit pour un petit code propre au site.
- Ce dossier n'a ni base de données ni `wp-config.php` : si WP-CLI (`wp`)
  est installé sur le poste, il ne sert ici qu'aux commandes qui n'ont pas
  besoin de la base (`wp i18n make-pot`, par exemple).
- Si une page ne reflète pas un fichier envoyé (PHP, CSS, JS), lance
  `ripost cache` : il vide le cache objet, OPcache et les extensions de
  cache connues (WP Rocket, W3 Total Cache, LiteSpeed Cache, WP Super Cache,
  Autoptimize).
"""

# Sans effet sur le site réel : aucune demande d'autorisation
ALLOWED_COMMANDS = ("status", "push", "watch", "open", "logs", "cache",
                    "preprod", "sites", "list", "ls", "whoami", "help",
                    # Préproduction locale : démarrer et arrêter Docker
                    "up", "down")
# Touchent le site réel ou défont le travail en cours : toujours demandées
CONFIRMED_COMMANDS = ("deploy", "abandon")


def _rule(command: str) -> str:
    return f"Bash(ripost {command}:*)"


def render(site_name: str, site_url: str, building: bool = False,
           platform: str = project.DEFAULT_PLATFORM, local: bool = False) -> str:
    if local:
        return CONSIGNES_LOCAL.format(site_name=site_name, site_url=site_url)
    if project.normalize_platform(platform) == project.WORDPRESS:
        template = CONSIGNES_WORDPRESS_BUILDING if building else CONSIGNES_WORDPRESS
        return template.format(site_name=site_name, site_url=site_url,
                               wordpress=_WORDPRESS_RULES)
    template = CONSIGNES_BUILDING if building else CONSIGNES
    return template.format(site_name=site_name, site_url=site_url)


def merge_block(existing: str, block: str) -> str:
    """Contenu d'un fichier de consignes avec le bloc ripost posé ou remplacé"""
    managed = f"{BLOCK_BEGIN}\n{block.rstrip()}\n{BLOCK_END}"
    if _BLOCK_RE.search(existing):
        # Fonction de remplacement : le bloc est repris tel quel, sans que ses
        # « \ » soient lus comme des références de groupe
        return _BLOCK_RE.sub(lambda match: managed, existing, count=1)
    first_line = existing.lstrip().split("\n", 1)[0]
    if not existing.strip() or _LEGACY_MARK in first_line:
        return managed + "\n"
    return existing.rstrip("\n") + "\n\n" + managed + "\n"


def merge_settings(settings: dict) -> dict:
    """Réglages Claude Code avec les autorisations ripost ajoutées"""
    settings = dict(settings or {})
    permissions = dict(settings.get("permissions") or {})
    wanted = {"allow": [_rule(c) for c in ALLOWED_COMMANDS],
              "ask": [_rule(c) for c in CONFIRMED_COMMANDS]}
    for key, rules in wanted.items():
        current = list(permissions.get(key) or [])
        permissions[key] = current + [r for r in rules if r not in current]
    # Une règle « ask » ne doit pas être court-circuitée par un « allow »
    permissions["allow"] = [r for r in permissions["allow"] if r not in wanted["ask"]]
    settings["permissions"] = permissions
    return settings


def _write_block(root: str, name: str, block: str) -> None:
    path = os.path.join(root, name)
    existing = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            existing = fh.read()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(merge_block(existing, block))


def _load_settings(root: str) -> dict:
    settings_path = os.path.join(root, ".claude", "settings.json")
    if not os.path.exists(settings_path):
        return {}
    try:
        with open(settings_path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError:
        raise ProjectError(
            f"{settings_path} n'est pas un JSON valide : corrigez-le ou "
            "supprimez-le, puis relancez `ripost setup claude`.")


def _save_settings(root: str, settings: dict) -> None:
    settings_path = os.path.join(root, ".claude", "settings.json")
    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    with open(settings_path, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def _setup_claude(root: str, block: str, platform: str) -> list:
    _write_block(root, "CLAUDE.md", block)
    _save_settings(root, merge_settings(_load_settings(root)))
    return [
        "CLAUDE.md : consignes d'utilisation de la commande ripost",
        ".claude/settings.json : status, push, watch, open, logs et cache sans "
        "demande d'autorisation ; deploy et abandon toujours avec",
    ]


def _setup_codex(root: str, block: str, platform: str) -> list:
    _write_block(root, "AGENTS.md", block)
    return ["AGENTS.md : consignes d'utilisation de la commande ripost"]


CURSOR_RULE_PATH = os.path.join(".cursor", "rules", "ripost.mdc")
_CURSOR_FRONTMATTER = (
    "---\n"
    "description: Commande ripost — préproduction et déploiement de {ce_site}\n"
    "alwaysApply: true\n"
    "---\n\n")


def _setup_cursor(root: str, block: str, platform: str) -> list:
    # Fichier de règle dédié, entièrement géré par la commande
    path = os.path.join(root, CURSOR_RULE_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        ce_site = ("ce site WordPress" if platform == project.WORDPRESS
                   else "cette boutique")
        fh.write(_CURSOR_FRONTMATTER.format(ce_site=ce_site) + block)
    return [f"{CURSOR_RULE_PATH} : règle toujours appliquée, avec les consignes "
            "d'utilisation de la commande ripost"]


VSCODE_TASKS_PATH = os.path.join(".vscode", "tasks.json")
TASK_PREFIX = "Ripost : "


def _task(label: str, command: str, reveal: str = "always", **extra) -> dict:
    return {
        "label": TASK_PREFIX + label,
        "type": "shell",
        "command": command,
        "problemMatcher": [],
        "presentation": {"reveal": reveal, "panel": "dedicated", "clear": True},
        **extra,
    }


def vscode_tasks(platform: str = project.DEFAULT_PLATFORM) -> list:
    """Tâches VS Code (reprises par Cursor) pour les actions courantes"""
    admin = ("l'administration" if project.normalize_platform(platform) == project.WORDPRESS
             else "le back-office")
    return [
        # Démarre à l'ouverture du dossier, une fois les tâches automatiques
        # autorisées dans VS Code ; discrète tant qu'il n'y a rien à dire
        _task("surveiller et envoyer (watch)", "ripost watch", reveal="silent",
              isBackground=True, runOptions={"runOn": "folderOpen"}),
        _task("ouvrir la préproduction", "ripost open", reveal="silent"),
        _task(f"ouvrir {admin} de la préproduction", "ripost open --admin"),
        _task("état", "ripost status"),
        _task("envoyer maintenant (push)", "ripost push"),
        _task("journaux de la préproduction", "ripost logs --follow", isBackground=True),
        _task("vider le cache de la préproduction", "ripost cache"),
        # Terminal interactif : la commande demande le titre puis confirmation
        _task("déployer sur le site réel", "ripost deploy",
              presentation={"reveal": "always", "panel": "dedicated",
                            "clear": True, "focus": True}),
    ]


def merge_tasks(existing: dict, platform: str = project.DEFAULT_PLATFORM) -> dict:
    """tasks.json avec les tâches ripost posées ou remplacées, les autres gardées"""
    merged = dict(existing or {})
    others = [t for t in merged.get("tasks") or []
              if not str(t.get("label", "")).startswith(TASK_PREFIX)]
    merged.setdefault("version", "2.0.0")
    merged["tasks"] = others + vscode_tasks(platform)
    return merged


def _setup_vscode(root: str, block: str, platform: str) -> list:
    path = os.path.join(root, VSCODE_TASKS_PATH)
    existing = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                existing = json.load(fh)
        except ValueError:
            # VS Code y tolère des commentaires, que json ne sait pas lire :
            # plutôt refuser que réécrire le fichier en les perdant
            raise ProjectError(
                f"{VSCODE_TASKS_PATH} existe et contient des commentaires ou "
                "une erreur de syntaxe : je ne le modifie pas. Retirez les "
                "commentaires, ou renommez le fichier, puis relancez "
                "`ripost setup vscode`.")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(merge_tasks(existing, platform), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return [
        f"{VSCODE_TASKS_PATH} : {len(vscode_tasks(platform))} tâches « Ripost : … » "
        "(palette de commandes, « Tâches : Exécuter la tâche »)",
        "watch démarrera à l'ouverture du dossier : à la première fois, "
        "acceptez les tâches automatiques quand VS Code le propose "
        "(ou « Tâches : Gérer les tâches automatiques »)",
    ]


# ---------------------------------------------------------------------------
# `ripost setup claude --full` : vérifier, déboguer, relire
# ---------------------------------------------------------------------------
PLAYWRIGHT_INSTALL = "npm install -g @playwright/cli@latest"
# Appelée par Claude Code après chaque fichier écrit (cli.cmd_hook)
PHP_LINT_HOOK = "ripost hook php-lint"
# Lecture seule ou navigateur de test : aucune demande d'autorisation
FULL_ALLOWED_RULES = ("Bash(playwright-cli:*)", "Bash(php -l:*)",
                      "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)")

_SKILL_CHECK = """---
name: ripost-check
description: Vérifier une page de {la_preprod} dans un vrai navigateur — capture, console, réseau, affichage mobile. À utiliser après toute modification visible, avant de dire que c'est fait.
---

# Vérifier dans le navigateur

{envoyer}- Ouvre le site : `playwright-cli open "$(ripost open --print)"`.
  {lien}
- Va sur la page modifiée (`playwright-cli goto <adresse>`), puis regarde :
  `playwright-cli screenshot` (lis l'image), `playwright-cli console`
  (erreurs JavaScript), `playwright-cli requests` (fichiers en 404 ou 500).
- Affichage mobile : `playwright-cli resize 390 844`, puis une nouvelle
  capture. Reviens ensuite à `playwright-cli resize 1440 900`.
- Pour {admin}, `ripost open --admin --print` affiche l'adresse et le
  compte à utiliser.
- Si la page ne reflète pas ton fichier, lance `ripost cache` et recharge.
- Termine par `playwright-cli close`. Les captures restent dans
  `.playwright-cli/`, qui n'est jamais envoyé.

Compare toujours à ce qui était demandé : une page qui s'affiche sans erreur
n'est pas forcément la bonne. Si `playwright-cli` n'est pas installé, dis-le
au développeur (`{install}`) et vérifie avec curl, comme indiqué dans
CLAUDE.md.
"""

_SKILL_DEBUG = """---
name: ripost-debug
description: Trouver la cause d'une erreur sur {la_preprod} — page blanche, erreur 500, comportement inattendu. À utiliser avant de modifier du code pour corriger un bogue.
---

# Déboguer

Cherche la cause avant de corriger : une correction sans cause identifiée
masque le bogue.

1. Reproduis l'erreur et note l'adresse exacte de la page.
2. Lis les journaux juste après : `ripost logs -n 200`. Pendant un essai,
   `ripost logs --follow` dans une commande en arrière-plan.
3. Côté navigateur (erreur JavaScript, requête en échec), utilise le skill
   `ripost-check` : `playwright-cli console` et `playwright-cli requests`.
4. Écarte le cache : `ripost cache`, puis réessaie.
5. S'il manque une information, ajoute un `error_log(...)` temporaire à
   l'endroit suspect{envoie}, et relis les journaux.
6. Regarde ce qui a changé : `git diff {base_ref}` montre tout ce qui
   diffère {de_la_reference}. Un bogue absent de cette liste existait déjà :
   dis-le au développeur.

{debug_plateforme}

Avant de conclure, retire toutes tes traces (`error_log`, `var_dump`,
`console.log`) : `git diff {base_ref}` ne doit montrer que la correction.
Explique au développeur la cause, pas seulement le correctif.
"""

_DEBUG_PRESTASHOP = """Ne modifie pas `config/defines.inc.php` pour activer le mode debug : le
fichier partirait avec le déploiement. Si le mode debug est nécessaire,
demande au développeur de l'activer dans le back-office de la préproduction
(Paramètres avancés > Performances). Une classe surchargée (`override/`) ou
un module qui se greffe sur le même hook sont des causes fréquentes : cherche
le nom de la classe ou du hook dans tout le dossier."""

_DEBUG_WORDPRESS = """`WP_DEBUG` se règle dans `wp-config.php`, qui n'est pas dans ce dossier : ne
cherche pas à l'activer, passe par `error_log(...)` et les journaux. Une
extension qui se greffe sur le même crochet (`add_action`, `add_filter`) est
une cause fréquente : cherche le nom du crochet dans tout `wp-content/`."""

_SKILL_REVIEW = """---
name: ripost-review
description: Relire tout ce qui partirait sur le site réel avant un déploiement — fichiers inattendus, syntaxe PHP, sécurité, traces de débogage. À utiliser quand le développeur demande si c'est prêt, ou avant qu'il lance `ripost deploy`.
---

# Relire avant de déployer

Ce skill prépare le déploiement, il ne le lance pas : `ripost deploy` reste
une décision du développeur, demandée explicitement.

1. `ripost status` puis `git diff {base_ref}` : chaque fichier listé doit
   correspondre à ce qui était demandé. Signale tout fichier que personne
   n'a voulu modifier.
2. Syntaxe : `php -l <fichier>` sur chaque fichier PHP modifié.
3. Sécurité, sur chaque ligne ajoutée :
{securite}
   - aucun mot de passe, clé ou jeton écrit dans le code ;
   - aucune trace de débogage (`error_log`, `var_dump`, `console.log`).
4. Ce qui ne part pas : seuls les fichiers sont déployés. Liste au
   développeur les réglages faits en base sur {la_preprod} et qu'il devra
   refaire sur le site réel.
5. Vérifie les pages touchées avec le skill `ripost-check`, en grand écran
   et en mobile.

Rends un compte rendu court : ce qui part, ce que tu as vérifié, ce qui
reste à faire à la main, et tes doutes éventuels.
"""

_SECURITE_PRESTASHOP = """   - SQL : valeurs passées par `pSQL()` ou converties (`(int)`), jamais
     concaténées telles quelles ;
   - gabarits : variables affichées avec `|escape:'html':'UTF-8'` (ou
     `'javascript'` dans un script) ;
   - contrôleurs et appels AJAX : jeton vérifié, droits de l'employé
     contrôlés côté back-office ;
   - fichiers reçus : extension et type contrôlés, jamais enregistrés sous
     le nom fourni ;"""

_SECURITE_WORDPRESS = """   - SQL : requêtes passées par `$wpdb->prepare()`, jamais de valeur
     concaténée telle quelle ;
   - affichage : `esc_html()`, `esc_attr()`, `esc_url()` sur toute valeur
     affichée ; `sanitize_text_field()` sur toute valeur reçue ;
   - formulaires et appels AJAX : `wp_verify_nonce()` ou
     `check_ajax_referer()`, et `current_user_can()` pour les droits ;
   - fichiers reçus : passés par `wp_handle_upload()`, jamais enregistrés
     sous le nom fourni ;"""


def full_skills(platform: str = project.DEFAULT_PLATFORM, building: bool = False,
                local: bool = False) -> dict:
    """Skills posés par `setup claude --full` : nom -> contenu de SKILL.md"""
    wordpress = project.normalize_platform(platform) == project.WORDPRESS
    if local:
        la_preprod = "la boutique locale"
        envoyer = ""
        lien = "C'est l'adresse de la boutique qui tourne sur ce poste."
        envoie = ""
    else:
        la_preprod = "la préproduction"
        envoyer = ("- Envoie d'abord tes modifications : `ripost push` (il le signale "
                   "si\n  `ripost watch` s'en charge déjà).\n")
        lien = ("Le lien ne vaut que 60 secondes : génère-le dans la même commande. "
                "Il\n  ouvre l'accès pour 6 heures.")
        envoie = ", envoie-le (`ripost push`)"
    base_ref = project.ORIGIN_REF if building else project.BASE_REF
    words = {
        "la_preprod": la_preprod, "envoyer": envoyer, "lien": lien, "envoie": envoie,
        "admin": "l'administration" if wordpress else "le back-office",
        "install": PLAYWRIGHT_INSTALL, "base_ref": base_ref,
        "de_la_reference": ("de l'installation d'origine" if building
                            else "du site réel"),
        "debug_plateforme": _DEBUG_WORDPRESS if wordpress else _DEBUG_PRESTASHOP,
        "securite": _SECURITE_WORDPRESS if wordpress else _SECURITE_PRESTASHOP,
    }
    skills = {"ripost-check": _SKILL_CHECK.format(**words),
              "ripost-debug": _SKILL_DEBUG.format(**words)}
    # Pas de `ripost deploy` sur un site en construction : rien à relire avant
    if not building:
        skills["ripost-review"] = _SKILL_REVIEW.format(**words)
    return skills


def merge_full_settings(settings: dict, platform: str = project.DEFAULT_PLATFORM) -> dict:
    """Réglages Claude Code de `--full` : autorisations, secrets illisibles, hook PHP"""
    settings = merge_settings(settings)
    permissions = settings["permissions"]
    # Identifiants de base et jeton du poste : rien à y lire pour travailler
    denied = [f"Read(./{path})" for path in project.protected_files(
        project.normalize_platform(platform))] + [f"Read(./{project.CONFIG_DIR}/**)"]
    for key, rules in (("allow", FULL_ALLOWED_RULES), ("deny", denied)):
        current = list(permissions.get(key) or [])
        permissions[key] = current + [r for r in rules if r not in current]
    hooks = dict(settings.get("hooks") or {})
    after_write = list(hooks.get("PostToolUse") or [])
    if not any(hook.get("command") == PHP_LINT_HOOK
               for entry in after_write for hook in entry.get("hooks") or []):
        after_write.append({"matcher": "Edit|Write", "hooks": [
            {"type": "command", "command": PHP_LINT_HOOK, "timeout": 15}]})
    hooks["PostToolUse"] = after_write
    settings["hooks"] = hooks
    return settings


def php_lint(payload: dict):
    """
    Erreur de syntaxe du fichier PHP que l'assistant vient d'écrire, ou None.
    Sans PHP sur le poste, rien n'est vérifié.

    Args:
        payload: ce que Claude Code passe à un hook PostToolUse
    """
    path = ((payload or {}).get("tool_input") or {}).get("file_path") or ""
    php = shutil.which("php")
    if not php or not path.endswith(".php") or not os.path.isfile(path):
        return None
    try:
        result = subprocess.run([php, "-d", "display_errors=1", "-l", path],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return None
    # Le même message sort sur les deux canaux : un seul suffit
    return result.stdout.strip() or result.stderr.strip()


def _setup_claude_full(root: str, platform: str, building: bool, local: bool) -> list:
    _save_settings(root, merge_full_settings(_load_settings(root), platform))
    skills = full_skills(platform, building, local)
    for name, content in skills.items():
        path = os.path.join(root, ".claude", "skills", name, "SKILL.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
    lines = [
        f".claude/skills/ : {', '.join(skills)}",
        ".claude/settings.json : syntaxe de chaque fichier PHP écrit contrôlée "
        "(`php -l`), navigateur de test sans demande d'autorisation, fichiers "
        "d'identifiants illisibles",
    ]
    if not shutil.which("php"):
        lines.append("PHP absent de ce poste : la syntaxe ne sera pas contrôlée")
    if not shutil.which("playwright-cli"):
        lines.append("playwright-cli absent : les vérifications dans le navigateur "
                     f"en ont besoin — `{PLAYWRIGHT_INSTALL}`")
    return lines


# Outil -> (nom affiché, installation)
ASSISTANTS = {
    "claude": ("Claude Code", _setup_claude),
    "codex": ("Codex", _setup_codex),
    "cursor": ("Cursor", _setup_cursor),
    "vscode": ("VS Code (tâches, reprises par Cursor)", _setup_vscode),
}


def install(root: str, site_name: str, site_url: str, assistant: str = "claude",
            building: bool = False, platform: str = None, local: bool = None,
            full: bool = False) -> list:
    """
    Configure un assistant pour le dossier de travail.

    Args:
        platform: 'prestashop' ou 'wordpress' ; absente, celle enregistrée
            dans le dossier (PrestaShop par défaut)
        local: préproduction locale ; absent, ce que dit le dossier
        full: Claude Code seulement — skills, hook PHP et autorisations en plus

    Returns:
        Une ligne par fichier écrit, à afficher

    Raises:
        ProjectError: assistant inconnu
    """
    if assistant not in ASSISTANTS:
        raise ProjectError(
            f"Outil inconnu : {assistant}. Disponibles : {', '.join(ASSISTANTS)}.")
    # Les fichiers posés ne doivent ni partir ni encombrer `git status`
    if os.path.isdir(os.path.join(root, ".git")):
        project.ensure_git_excludes(root)
    platform = project.normalize_platform(platform or project.platform_of(root))
    if local is None:
        local = project.local_of(root)
    lines = ASSISTANTS[assistant][1](
        root, render(site_name, site_url, building, platform, local), platform)
    if full and assistant == "claude":
        lines += _setup_claude_full(root, platform, building, local)
    return lines
