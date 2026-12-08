# ripost

Travailler en local sur le code d'un site suivi par Ripost (boutique
PrestaShop ou site WordPress), l'essayer
sur sa préproduction, puis le déployer sur le site réel. Pensée pour être
pilotée depuis VS Code avec Claude Code, utilisable à la main.

## Installation

Python 3.9 ou plus et git. Aucune autre dépendance.

```sh
pipx install git+https://github.com/ripost-io/ripost-cli
```

Depuis un clone du dépôt : `pipx install .` (ou `pip install .`).

## Parcours

```sh
ripost login                      # affiche un code et ouvre le navigateur pour autoriser ce poste
ripost sites                      # sites accessibles (aussi : ripost list, ripost ls)
ripost pull ma-boutique           # télécharge le code dans ./ma-boutique (nom du site, minuscules et tirets)
cd ma-boutique
ripost watch                      # envoie chaque fichier enregistré sur la préproduction
ripost open                       # ouvre la préproduction dans le navigateur
ripost open --admin               # ouvre son back-office (PrestaShop) ou son administration (WordPress), déjà connecté
ripost logs --follow              # journaux du serveur web
ripost deploy -m "Nouveau bandeau"   # applique au site réel
```

`ripost login --password` connecte sans navigateur (mot de passe puis code
reçu par email). `ripost push` envoie en une fois, `ripost status` montre ce qui est en
attente, `ripost abandon` annule tout sur la préproduction sans toucher aux
fichiers locaux.

## Préproduction locale

```sh
ripost pull ma-boutique --local   # copie du code et de la base, boutique dans Docker
cd ma-boutique
ripost open                       # http://localhost:8080
ripost open --admin               # back-office local, e-mail et mot de passe affichés
ripost deploy -m "Nouveau bandeau"   # applique vos fichiers modifiés au site réel
ripost down                       # arrête la boutique ; `ripost up` la redémarre
```

Avec `--local`, la préproduction tourne sur votre poste au lieu d'être
hébergée par Ripost : c'est le mode de l'offre gratuite. Il faut Docker
(Docker Desktop, ou Docker Engine avec le plugin compose) ; PrestaShop
seulement pour l'instant.

- **Données personnelles** : la base est copiée avec les clients, adresses,
  e-mails, mots de passe et messages réécrits ou retirés *sur le serveur du
  site*, par le module de la plateforme (1.3.1 ou plus), avant l'envoi. La base
  d'origine ne quitte pas ce serveur. Limite : une donnée qu'un module tiers
  range dans une colonne au nom sans rapport n'est pas reconnue.
- La boutique répond sur `127.0.0.1` seulement (`--port` pour changer de
  port). Elle n'envoie aucun e-mail, ses modules de paiement sont
  désactivés, et le module de la plateforme y est coupé pour ne pas parler à la
  plateforme à la place du vrai site.
- Les images des produits ne sont pas copiées : une image absente du dossier
  est demandée au site réel.
- Il n'y a rien à envoyer pour essayer : `push` et `watch` ne servent pas.
  `ripost deploy` part directement du dossier, avec la même sauvegarde, le
  même contrôle de santé et le même retour arrière qu'avec une préproduction
  hébergée.
- PrestaShop écrit dans le dossier en fonctionnant. `img/`, `upload/`,
  `download/`, `config/xml/` et les caches de thème ne partent jamais ;
  `ripost status` liste ce qu'un déploiement appliquerait : relisez-le.
- Tout l'outillage vit dans `.ripost/local/` (compose, image PHP, compte du
  back-office). `app/config/parameters.php` pointe vers la base locale et
  garde les clés du site ; il n'est ni suivi par git ni déployé.
- La copie reste disponible 24 heures : un second `pull --local` la reprend,
  `--fresh` en demande une neuve (trois par jour et par site).
- Avec votre propre bucket (ci-dessous), la copie y est rangée au lieu de
  passer par Ripost, sans limite du nombre de copies.

### Votre bucket S3

```sh
ripost storage ma-boutique --test   # où vont les copies ; essai réel du bucket
ripost backup ma-boutique           # sauvegarde du code et de la base dans votre bucket
ripost backup --status              # depuis le dossier du site : dernière sauvegarde
```

Le bucket (AWS, OVH, Scaleway, MinIO…) se règle dans le back-office de la
boutique, page du module de la plateforme, rubrique Votre stockage. Ses clés restent sur le
serveur du site : ni Ripost ni la commande ne les reçoivent. C'est le
module qui envoie les fichiers et qui signe les liens de téléchargement de
la copie, valables une heure.

`ripost backup` est ouvert à toutes les offres, trois fois par jour et par
site ; les sept dernières sauvegardes sont gardées. Une sauvegarde contient
la base d'origine, avec les données de vos clients : elle ne se télécharge
pas par Ripost, seulement depuis votre bucket avec vos clés.
- La version de PHP suit celle du site, dans la limite des images encore
  disponibles (7.4 à 8.4).

## Créer un site

```sh
ripost init prestashop:9.1.5 ma-boutique      # PrestaShop d'origine, catalogue vide
ripost init prestashop:9.1.5 ma-boutique --demo   # avec les produits de démonstration
ripost init wordpress:6.8.3 mon-site          # WordPress d'origine (pas de --demo)
cd ma-boutique
ripost watch
ripost open --admin
```

`ripost init` installe la version demandée dans une préproduction **durable**
et télécharge le code. Le site est « en construction » : il n'est pas encore
en ligne, sa préproduction fait référence (fichiers et base) et ne s'efface
pas.

- Les versions disponibles sont celles que l'équipe a publiées ; une version
  absente est refusée avec la liste des versions possibles.
- Relancer la même commande avec le même nom reprend la boutique (ou relance
  une installation qui avait échoué) au lieu d'en créer une autre.
- `push` et `watch` écrivent directement dans la préproduction, sans plafond
  de nombre de fichiers. Après un envoi complet, la référence locale avance :
  `ripost status` liste ce qui n'est pas encore envoyé, et
  `git diff refs/ripost/origine` ce qui diffère du PrestaShop ou du
  WordPress d'origine (fichiers suivis par git).
- L'installation de PrestaShop télécharge le pack de langue depuis
  i18n.prestashop-project.org : la préproduction doit pouvoir sortir en HTTPS.
- `deploy` et `abandon` n'existent pas pour un site en construction : la
  mise en ligne se fera avec `ripost golive`, qui n'est pas encore disponible.
- Un nouveau `ripost pull` de ce site rend l'état d'origine, pas ce
  qui a été envoyé depuis : gardez votre dossier, ou poussez votre dépôt git.

## WordPress

La plateforme du site (`prestashop` ou `wordpress`) est donnée par l'API et
enregistrée dans `.ripost/config.json` au `pull` et à l'`init`. Un dossier
téléchargé par une version précédente de la commande est un dossier
PrestaShop ; `ripost status` corrige la plateforme si l'API en donne une
autre, et demande alors de relancer `ripost setup`.

Pour un site WordPress :

- les consignes des assistants parlent de WordPress : code dans
  `wp-content/plugins/`, `wp-content/themes/` (thème enfant) et
  `wp-content/mu-plugins/`, crochets plutôt que modifier le cœur, jamais
  `wp-admin/`, `wp-includes/` ni `wp-config.php` ;
- `ripost open --admin` ouvre l'administration (`/wp-admin/`) ;
  l'identifiant affiché en secours est l'e-mail du compte de la préproduction ;
- `ripost cache` vide le cache objet, OPcache et les extensions de cache
  connues ;
- ne partent jamais : `wp-config.php`, `.env`, `wp-content/uploads/`,
  `wp-content/cache/`, `wp-content/upgrade/`, `node_modules/`.

## Avec un assistant de code ou sans terminal

`ripost setup <outil>` configure le dossier pour un assistant de code
(consignes d'utilisation de la commande, là où il les lit) ou pour l'éditeur
(tâches VS Code). Plusieurs outils peuvent être donnés à la suite ;
`ripost setup` seul les liste.

| Assistant | Fichiers écrits |
|---|---|
| `claude` | `CLAUDE.md`, `.claude/settings.json` |
| `codex` | `AGENTS.md` (format que lisent aussi d'autres assistants) |
| `cursor` | `.cursor/rules/ripost.mdc` |
| `vscode` | `.vscode/tasks.json` : `watch` démarre à l'ouverture du dossier, et les actions courantes (ouvrir la préproduction, le back-office, déployer…) sont des tâches « Ripost : … » de la palette de commandes |

- `ripost pull` configure Claude Code ; relancez `ripost setup claude` après
  une mise à jour de la commande pour rafraîchir les consignes.
- Dans `CLAUDE.md` et `AGENTS.md`, les consignes tiennent dans un bloc
  délimité. Ce que vous écrivez autour est conservé.
- Pour Claude Code, les commandes qui ne touchent pas le site réel (`status`,
  `push`, `watch`, `open`, `logs`, `cache`) passent sans demande. `deploy` et
  `abandon` demandent toujours votre accord.
- Aucun de ces fichiers n'est envoyé sur la préproduction.

`ripost watch` et `ripost push` peuvent tourner en même temps : le second
attend son tour.

## Ce qu'il faut savoir

- Le dossier téléchargé est un dépôt git ordinaire : commits et branches sont
  libres. Ce qui part est l'écart entre le dossier et le site réel, visible
  avec `git diff refs/ripost/base`.
- Seuls les fichiers sont déployés. Un réglage fait en base sur la
  préproduction n'arrive pas sur le site réel.
- Le déploiement sauvegarde les fichiers, contrôle la santé du site et revient
  en arrière seul en cas de problème. Il est refusé si le site réel a changé
  entre-temps sur les mêmes fichiers.
- Pendant une session, la préproduction du site est réservée : les correctifs
  automatiques attendent. Elle se libère au déploiement, à l'abandon, ou après
  24 h sans envoi.
- Ne partent jamais : `app/config/parameters.php`, `config/settings.inc.php`,
  `.env`, `var/`, `cache/`, `log/`, `node_modules/` (PrestaShop ; voir plus
  haut pour WordPress). Ne peuvent pas partir :
  un fichier de plus de 2 Mo, ou dont le nom contient un espace ou un accent.
- `pull` dépose un `CLAUDE.md` qui explique ces commandes à Claude Code, dont
  la règle de ne jamais déployer sans demande explicite.

## Tests

```sh
python -m pytest tests
```

## Licence

MIT, voir [LICENSE](LICENSE).
