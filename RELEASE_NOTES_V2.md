# SignalBot V2 — Note de mise à jour (V1 → V2)

Version : `2.2.0` · Exécutable : `dist/SignalBotV2/SignalBotV2.exe` · Installateur : `dist/installer/SignalBotV2_Setup_2.2.0.exe` · Fichiers V1 : **inchangés**.

---

## 1. Résumé exécutif

**Nouveautés de la 2.2.0 :** mise à jour via GitHub Releases (`core/updater.py`, bibliothèque standard uniquement). Vérification 3 secondes après l'ouverture (silencieuse hors ligne, reportée tant que des trades sont suivis), bouton *Vérifier les mises à jour* dans Réglages > Exécution & Système, installateur téléchargé dans le dossier temporaire puis lancé en `/SILENT` (taille et empreinte SHA-256 vérifiées). Depuis les sources, la page de la release s'ouvre dans le navigateur. L'installateur ferme puis relance le bot (`CloseApplications`, `RestartApplications`).

**Nouveautés de la 2.1.0 :** tous les paramètres clés se règlent depuis l'interface Réglages (enregistrés dans `.env`, appliqués à chaud) :

- **Filtrage Telegram** : `ALLOWED_SENDERS` (nom, `@username` ou ID ; vide = tous), `IGNORED_KEYWORDS` (ex. `RECAP,BILAN,PROMO,ANNULE`), `MAX_SIGNAL_AGE_SEC` (10 à 3600, défaut 120, sans redémarrage). Rejets journalisés `[FILTRE] Message ignoré : ...`.
- **Exécution & Break-Even** : `BE_AUTO_ENABLED`, `BE_OFFSET_PIPS` (1 pip = 10 points, au-dessus d'un BUY / au-dessous d'un SELL), `MAX_DEVIATION_POINTS` (remplace `DEFAULT_DEVIATION`, toujours lu).
- **Horaires & spread** : `TRADING_HOURS_ENABLED` / `TRADING_HOURS_RANGE` (heure locale, plages à cheval sur minuit acceptées), `MAX_SPREAD_POINTS` (0 = désactivé).
- **Système MT5** : `MT5_DEFAULT_PATH` (remplace `MT5_PATH`, toujours lu), `MT5_MAGIC_NUMBER` (défaut 123456, refus de le modifier tant que des trades sont suivis).

Les anciens `.env` restent valides : aucune clé n'est obligatoire. Nouveautés de la 2.0.1 : installateur Windows (Inno Setup, installation dans `%LOCALAPPDATA%\SignalBotV2` sans droits administrateur, données utilisateur préservées à la mise à jour) et stratégie hybride des terminaux MT5.

**Pourquoi cette refonte ?** L'audit de la V1 a montré un code difficile à faire évoluer et risqué avec un compte réel : fichiers « fourre-tout » (`app_gui.py`, `main.py`), configuration rechargée à chaud via `importlib.reload`, JSON plats, mots de passe en clair, reconnexions MT5 répétées, et une interface qui parlait directement à MetaTrader 5.

**Ce qui change au quotidien :**

- **Stabilité** : un processus dédié par terminal MT5 isolé, session gardée ouverte tant qu'un trade est suivi, plus de reconnexion à chaque seconde. Silence total de MT5 au repos.
- **Protection FTMO** : plafonds stricts imposés par profil (4,5 % de drawdown journalier, 3 % de risque par trade sur compte réel), risque total par signal réparti entre les positions, badges `[LIVE]` / `[DEMO]`, confirmation avant d'activer un compte réel.
- **Visibilité** : en-tête « Data Cascade » (cours Yahoo, extrêmes 7 jours, comptes, trades suivis, Telegram), logs en temps réel, historique, journal d'audit des ordres, bouton d'urgence `47-OMEGA // CLOSE ALL`.

---

## 2. Ce qui a changé (nouveautés et améliorations)

### Gestion du risque et sécurité FTMO
- **Profils** (`config/profiles.py`) : `ftmo_challenge`, `ftmo_funded`, `personal_live` (compte réel hors FTMO), `demo`.
- **Plafonds** : `ftmo_challenge`, `ftmo_funded` et `personal_live` = **4,5 % de drawdown journalier max** et **3 % de risque par trade**. `demo` = 9,99 % et 4,99 %. Un compte dont les limites dépassent le plafond de son profil est **refusé** (ou ramené au plafond lors de l'import V1, avec avertissement).
- **Risque réparti** : en mode engagé (`FIXED_PER_TRADE`), le plafond de risque total d'un signal est divisé par le nombre de positions (`plafond ÷ nb_positions`).
- **Garde de drawdown journalier** par compte, avec verrouillage du jour.
- **Badges** `[LIVE]` (rouge/alerte) et `[DEMO]` (vert) ; **confirmation obligatoire** avant d'activer un compte réel. Validation FTMO bloquante au chargement des comptes.

### Connexion MT5 et fin du spam serveur
- **Stratégie hybride** : le 1er compte actif utilise le terminal standard `C:\Program Files\MetaTrader 5` (mode normal, jamais fermé par le bot) ; à partir du 2e compte actif, chaque compte a son instance portable isolée.
- **Session maintenue** tant qu'un trade est suivi sur le compte, fermée dès qu'il n'y en a plus. Fin des ré-authentifications toutes les secondes.
- **Nettoyage IPC ciblé** : uniquement les processus des dossiers isolés du bot et sans trade suivi ; retries sur les erreurs IPC (-10001, -10004, -10005), `timeout=30000`.
- **`retcode 10019 (No money)`** : annule proprement les fractions différées restantes, sans boucle de tentatives.
- **Configuration fraîche** envoyée aux workers à chaque lot.
- **Urgence** : `close_all_positions` prioritaire, non bloquée par les lots de signaux en cours ; le moteur refuse les nouveaux signaux pendant l'urgence.
- **Yahoo `GC=F`** toutes les 10 s pour l'en-tête (prix, W-High, W-Low) : **zéro appel MT5 au repos**. Le spread affiché est « ON TRADE ».

### Réception et parsing des signaux
- **Déduplication persistante** par `message.id` (SQLite) : un signal n'est jamais rejoué après redémarrage.
- **Reconnexion Telethon automatique** avec délai croissant ; arrêt propre via `asyncio.Event`.
- **Messages de plus de 120 s ignorés** (rattrapage après une coupure).
- **Mise à jour du SL par message Telegram** (`parse_sl_update`).
- **Source unique des symboles** (`signals/symbols.py`) avec surcharges via `SYMBOL_MAP_JSON`.

### Persistance et identifiants
- **SQLite en mode WAL** (`signalbot_v2.db`) avec migrations versionnées : signaux, ordres, trades suivis, fractions différées, état du risque, comptes, historique d'équité.
- **Mots de passe MT5 dans le Gestionnaire d'identifiants Windows** (`keyring`), protégés par la session Windows de l'utilisateur ; repli sur la base locale uniquement si `keyring` est indisponible. Migration silencieuse des secrets existants.
- **Snapshots de marché** : bougies M5 prises à l'exécution, en JSON (50 derniers conservés).

### Observabilité et audit
- `logs/signalbot.log` : **fichier rotatif**, avec **masquage automatique** des motifs `password`, `passwd`, `api_hash`, `secret`.
- `logs/orders_audit.jsonl` : **journal d'audit des ordres** (signal, compte, volume, prix, `retcode`, ticket).

### Interface LCARS Picard
- Totalement **découplée de MT5** : elle ne s'abonne qu'à l'`EventBus`.
- **Header Data Cascade** de 130 px : matrice 4×3 de labels pré-allouées (aucun widget recréé à chaque tick), boutons `01-START / PAUSE` et bandeau `02-ALERT`.
- **Sous-menus compacts** (boutons 28 px, police 10, liseré cyan sous Picard).
- **Pages** : Dashboard (comptes, switch, ordre de réaction, ajout/modif/suppression), Historique (audit + courbe d'équité + snapshots), Logs (plafonnés à 2000 lignes, ouverture du dossier), Réglages (Apparence et éditeur de couleurs, Telegram et symboles, Risk Management).
- **Thèmes** : Picard (défaut), LCARS, Cyberpunk, couleurs personnalisables (`custom_themes.json`).
- **Footer `47-OMEGA // CLOSE ALL`** avec confirmation, relié à la fermeture d'urgence.

---

## 3. Bugs de la V1 corrigés en V2

| # | Bug V1 | Correction V2 |
|---|--------|---------------|
| 1 | `TP 4140` (sans deux-points) lu comme `TP = 0.0` : ordre envoyé **sans take-profit** | Regex du parseur corrigée, couverte par des tests |
| 2 | Alias `XAU`, `DOW`, `SILVER` envoyés tels quels au courtier (symbole introuvable) | Source unique de mapping des symboles |
| 3 | Configuration **périmée** dans les workers après modification des réglages | Config transmise à chaque lot ; plus de `importlib.reload` |
| 4 | Course entre `hold` de session et jobs dans le worker | File unique triée par (priorité, ordre d'arrivée) |
| 5 | Perte du **SL** à la relecture d'un trade suivi (`save` ne le persistait pas) | Le stop loss est persisté |
| 6 | Reconnexions MT5 à chaque seconde (spam serveur, risque d'IPC timeout) | Session maintenue tant qu'un trade est suivi |
| 7 | Retries inutiles sur `10019 (No money)` | Annulation propre des fractions restantes |
| 8 | Signature fautive de `update_trade` (`ticket_tp2` en double) | Interface de stockage unifiée |
| 9 | Log « Terminal relié au serveur (ping) » répété | Journalisation sobre |
| 10 | Mots de passe en clair dans `accounts.json` | `keyring` + masquage dans les logs |
| 11 | Terminal MT5 partagé entre plusieurs comptes (conflits IPC) | Un seul compte par terminal : standard pour le 1er, instances portables isolées ensuite |
| 12 | Fuites de callbacks Tk (`after` orphelins à la destruction) | Tous les `after` sont suivis et annulés |
| 13 | Interrogation MT5 en continu pour l'affichage des prix | Flux Yahoo indépendant |
| 14 | `unset_key` journalisait un avertissement sur une clé absente du `.env` | Vérification préalable |
| 15 | Import du mauvais `accounts.json` par l'exe (remontée jusqu'à `dist/`) | Recherche limitée à `v2/` (ou dossier de l'exe) puis racine du dépôt |

---

## 4. Ce qui a été conservé à l'identique

- **Règles d'entrée** : Sniper sur la zone d'entrée ; en mode **layering** et en mode **engagé**, l'entrée se fait **toujours au marché**, même hors zone.
- **Suivi** : une position unique **sans TP2 ni fraction différée n'est pas suivie** (pas de break-even).
- **Zone sûre / break-even / fractions différées** : même logique (extraite en code pur et testé).
- **Thème LCARS Picard** (palettes reprises de la V1) et identifiants matriciels.
- **Format du `.env`** : mêmes clés et mêmes unités (ex. `FIXED_TRADE_RISK_PCT` en fraction, `RISK_MODE` = `SPLIT` ou `FIXED_PER_TRADE`).
- **Import automatique de l'ancien `accounts.json`** (une seule fois, fichier source jamais modifié). L'ordre de la liste détermine l'ordre de réaction.
- **Fichiers V1** : non modifiés, la V1 et son exécutable restent utilisables.

---

## 5. Architecture technique et qualité

```
v2/
├─ app.py            point d'entrée (freeze_support, logs, Settings, secrets, UI)
├─ runtime.py        BotRuntime : Engine + Telegram + Yahoo + suivi, hors interface
├─ build.py          compilation PyInstaller → dist/SignalBotV2
├─ config/           settings.py (typé, frozen), profiles.py, envfile.py
├─ core/             moteur 100 % Python pur (aucun MetaTrader5/tkinter/sqlite3)
│                    models, risk, execution_plan, tracking, maintenance,
│                    pipeline, engine, events (EventBus), ports
├─ brokers/          base.py (interface Broker) · mt5/ : terminals, session,
│                    orders, worker (1 processus/terminal), adapter
├─ signals/          parser.py, symbols.py, telegram_source.py
├─ storage/          db.py (SQLite WAL), accounts, secrets (keyring), records,
│                    trades, snapshots
├─ market/           yahoo.py (flux de prix public)
├─ observability/    logging.py (logs rotatifs + audit JSONL)
├─ ui/               app, controllers, state, theme, context, sysstats,
│                    widgets/ (lcars_widgets, data_cascade, dialogs),
│                    pages/ (dashboard, history, logs, settings*)
└─ tests/            fakes, fake_mt5, ui_harness, unit/ (27 fichiers de tests)
```

- **Règles garanties par des tests d'architecture** : `core/` pur ; MetaTrader5 jamais importé hors du worker (chargé par nom) ; `ui/` n'importe jamais MT5, `brokers`, `runtime`, `app` ni le moteur ; aucun module V1 importé.
- **Taille des fichiers** : maximum **366 lignes** (`core/models.py`), tous sous 370.
- **Tests** : **578 tests automatisés, tous verts**, exécutés avec les `ResourceWarning` traités comme des erreurs (`python -m unittest discover -s v2/tests -t .`). Ils couvrent parser, risque, plan d'exécution, suivi, moteur, urgence, MT5 (session, worker avec vrais processus `spawn`, adapter), Telegram, stockage, secrets, runtime, composition, build et interface (fenêtre Tk réelle).
- **Limite** : aucune connexion MT5 ni Telegram réelle n'a été testée ; tout passe par des faux.

---

## 6. Guide de premier lancement et points d'attention

1. **Lancer** `dist/SignalBotV2/SignalBotV2.exe`.
2. **Telegram** : la session V2 est **nouvelle** (`data/telegram_v2`). Renseignez `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` et `TELEGRAM_CHANNEL_ID` (Réglages > Telegram, ou `.env`), puis validez le **code reçu par SMS/application** au premier `01-START`.
3. **Comptes** : importés une seule fois depuis `accounts.json`. Le compte **`FTMO [LIVE]`** est importé avec son état actuel, et il est **désactivé** dans votre fichier : il le reste tant que vous ne l'activez pas (confirmation demandée). Les limites supérieures aux plafonds du profil sont ramenées à 4,5 % / 3 %.
4. **Ordre de réaction** : la position dans la liste décide de l'ordre ; vérifiez-la avant d'activer un compte réel.
5. **Emplacements** (à côté de l'exécutable) :
   - base SQLite : `data/signalbot_v2.db` ;
   - snapshots et thèmes : `data/` ;
   - logs : `logs/signalbot.log` ; audit : `logs/orders_audit.jsonl` ;
   - mots de passe : Gestionnaire d'identifiants Windows (service `signalbot-v2`).
6. **Points d'attention** : le callback de confirmation de signal existe mais n'est branché sur aucune fonctionnalité du moteur ; la base du drawdown (équité au premier signal de la journée serveur) et les limites officielles FTMO sont à confirmer avec votre contrat ; le comportement réel du pool `spawn` + `keyring` dans l'exe gelé est à valider lors du premier trade en démo.
