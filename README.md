# SignalBot V2 (version 2.2.0)

Robot de trading qui lit les signaux d'un canal Telegram et les exécute sur un ou plusieurs comptes MetaTrader 5, avec une interface LCARS « Picard ».

> Le trading comporte un risque de perte en capital. Ce logiciel est fourni sans garantie : testez-le d'abord sur un compte démo.

## Présentation

- **Architecture modulaire** : un moteur de décision en Python pur (`core/`) découplé de l'interface, du courtier et du stockage.
  - `core/` : modèles, risque, plan d'exécution, suivi des trades, bus d'événements (aucune dépendance à MetaTrader5, Tk ou SQLite)
  - `brokers/` : interface `Broker` et implémentation MT5 (un processus worker par terminal)
  - `signals/` : parseur de signaux, correspondance des symboles, source Telegram (Telethon)
  - `storage/` : SQLite (mode WAL) ; mots de passe MT5 dans le Gestionnaire d'identifiants Windows (`keyring`)
  - `market/` : flux de prix public pour l'en-tête · `observability/` : logs rotatifs (secrets masqués) et audit JSONL des ordres
  - `ui/` : interface `customtkinter`, abonnée uniquement au bus d'événements
- **Protection FTMO** : chaque compte a un profil (`ftmo_challenge`, `ftmo_funded`, `personal_live`, `demo`) qui plafonne le drawdown journalier (4,5 % en réel) et le risque par trade (3 % en réel). Un compte hors plafond est refusé, le drawdown journalier est surveillé avec verrouillage du jour, les comptes sont badgés `[LIVE]` / `[DEMO]` et l'activation d'un compte réel demande une confirmation.
- **Terminaux MT5** : le 1er compte actif utilise le terminal standard (`C:\Program Files\MetaTrader 5\terminal64.exe`, mode normal). À partir du 2e compte actif, chaque compte a une instance portable isolée pour tourner en parallèle sans conflit. Le terminal standard n'est jamais fermé par le bot.
- **Interface LCARS Picard** : thèmes Picard (défaut), LCARS et Cyberpunk, couleurs personnalisables, en-tête de données en temps réel, pages Dashboard, Historique, Logs et Réglages, bouton d'urgence de fermeture de toutes les positions.

## Prérequis

- Windows, Python 3.10 ou supérieur
- Terminal MetaTrader 5 installé (le module `MetaTrader5` n'existe que pour Windows)
- Un compte Telegram et ses identifiants API (https://my.telegram.org)

## Installation depuis les sources

```powershell
git clone <url-du-depot>
cd <dossier-du-depot>
python -m pip install -r requirements.txt
python app.py
```

## Configuration

1. Copiez `.env.example` en `.env` :
   ```powershell
   Copy-Item .env.example .env
   ```
2. Renseignez au minimum `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` et `TELEGRAM_CHANNEL_ID` (les autres réglages ont une valeur par défaut). Ces réglages sont aussi modifiables dans l'interface (Réglages).
3. Ajoutez vos comptes MT5 depuis la page **Dashboard** (login, serveur, mot de passe, profil). L'ordre de la liste est l'ordre de réaction.
4. Ajustez le reste dans **Réglages** (écrit dans `.env` et appliqué à chaud, sans toucher au code) :
   - *Telegram* : expéditeurs autorisés (`ALLOWED_SENDERS`, vide = tous), mots-clés ignorés (`IGNORED_KEYWORDS`), âge maximum d'un signal (`MAX_SIGNAL_AGE_SEC`, 10 à 3600 s)
   - *Exécution & Système* : Break-Even automatique et offset en pips, slippage maximal, plage horaire de trading, spread maximal, chemin de `terminal64.exe` et Magic Number

Le fichier `.env`, la base `data/signalbot_v2.db`, la session Telegram, les logs et les instances MT5 restent en local : ils sont exclus du dépôt par `.gitignore`. Ne publiez jamais vos identifiants.

## Compilation

```powershell
python build.py
```

L'exécutable est généré dans `dist/SignalBotV2/SignalBotV2.exe` (mode dossier). Placez votre `.env` à côté de l'exécutable.

### Installateur (Inno Setup)

Après `python build.py`, compilez l'installateur avec [Inno Setup 6](https://jrsoftware.org/isinfo.php) :

```powershell
ISCC installer.iss
```

Il produit `dist/installer/SignalBotV2_Setup_2.2.0.exe`. L'installation se fait dans `%LOCALAPPDATA%\SignalBotV2` sans droits administrateur. Les dossiers `data\` et `logs\` ainsi que le `.env` ne sont ni embarqués ni écrasés lors d'une mise à jour.

## Mises à jour

Au démarrage (après 3 secondes) puis à la demande (*Réglages > Exécution & Système > Vérifier les mises à jour*), l'application interroge la dernière release GitHub du dépôt `Sultranos/SignalBot` (bibliothèque standard uniquement, aucune donnée envoyée). Hors ligne, la vérification échoue sans bruit.

- **Exécutable installé** : l'installateur `SignalBotV2_Setup_*.exe` est téléchargé dans le dossier temporaire (taille et empreinte SHA-256 vérifiées), lancé en mode silencieux, puis l'application s'arrête proprement et est relancée. Rien n'est proposé tant que des trades sont suivis.
- **Depuis les sources** : la page de la release s'ouvre dans le navigateur, rien n'est installé.

## Tests

```powershell
python -m unittest discover -s tests -t .
```
