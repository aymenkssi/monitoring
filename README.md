# VPS Monitor

Tableau de bord auto-hébergé qui remplace Uptime Kuma : disponibilité des sites **et** performances du serveur
et de chaque conteneur Docker, avec alertes Telegram. Une seule image Python légère (FastAPI + SQLite, ~45 Mo de RAM).

## Fonctionnalités

| | |
|---|---|
| **Sites** | Sondes HTTP(S) gérées dans l'interface : ajout, modification, pause, suppression, test d'URL. Disponibilité 24 h / 7 j / 30 j, temps de réponse, expiration des certificats TLS. |
| **Serveur** | CPU, iowait, charge, RAM, swap, disque, réseau — lus dans `/proc` de l'hôte, historique 1 h à 7 j. |
| **Docker** | CPU et RAM de chaque conteneur en % de la capacité du serveur (cgroups v2), état, healthcheck, regroupement par projet, part « hors Docker ». Démarrer / arrêter / redémarrer depuis l'interface. |
| **Alertes** | Telegram, configuré dans l'interface (assistant en 5 étapes) : site down/up, conteneur arrêté/unhealthy, CPU/RAM/disque au-delà d'un seuil, certificat bientôt expiré. |
| **dailyshorts** | Aperçu, téléchargement et suppression des vidéos générées ; nettoyage des fichiers intermédiaires. |

## Installation

Prérequis : Docker avec Compose, un Traefik relié au réseau externe `web` avec un resolver `letsencrypt`, cgroups v2.

```bash
git clone git@github.com:aymenkssi/monitoring.git /opt/apps/monitoring
cd /opt/apps/monitoring
cp .env.example .env                  # renseigner MONITORING_HOST et MONITORING_BASICAUTH
cp monitors.example.yml monitors.yml  # liste initiale des sites (facultatif)
openssl passwd -apr1 'MotDePasse'     # hash à mettre dans MONITORING_BASICAUTH='admin:<hash>'
docker compose up -d --build
```

## Sécurité

- L'accès passe par l'authentification basique de Traefik.
- Les actions (conteneurs, sondes, suppressions, Telegram) exigent un en-tête propre à l'interface et refusent les autres origines (protection CSRF).
- `traefik` et `monitoring` ne peuvent pas être arrêtés depuis l'interface (`PROTECTED_CONTAINERS`).
- Le conteneur a accès au socket Docker : quiconque a le mot de passe peut piloter les conteneurs. Gardez-le secret.
- Ne versionnez jamais `.env`, `.credentials` ni `data/` (déjà dans `.gitignore`).

## Exploitation

- Code : `app/main.py` (API et collecte), `app/static/` (interface).
- Mise à jour : `git pull && docker compose up -d --build`.
- Logs : `docker logs -f monitoring`.
- Données : `data/monitor.db` (métriques 7 j, sondes 30 j, événements 90 j, réglages).
