# PS5 watcher
1. Crée un repo **public** (Actions illimité ; en privé, 5 min = ~8 600 min/mois > 2 000 gratuites). Pousse ces fichiers.
2. Installe l'appli **ntfy** sur ton tel, abonne-toi à un topic long et aléatoire.
3. Repo > Settings > Secrets > Actions : crée `NTFY_TOPIC` = ton topic.
4. Édite `config.yaml` (produits, sites, seuils) : effet au prochain run.
5. Onglet Actions > "PS5 watcher" > Run workflow pour tester. Local : `python watcher.py --dry-run`.
