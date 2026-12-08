PATH FORWARD PLATFORM COCKPIT V56
QWEN3 0.6B Q8 LOCAL CPU - SANS FOURNISSEUR CLOUD ET SANS CLE API

Cette livraison conserve toutes les fonctions du cockpit v54 :
authentification, synchronisation Excel, plans de saisie, PowerPoint, KPI,
backups, historique et assistant Path Forward.

NOUVEAU
- Aucun fournisseur IA cloud n'est actif.
- Qwen3-0.6B-Q8_0.gguf est lance localement par llama.cpp.
- Aucun secret ni abonnement API n'est necessaire.
- Le serveur Qwen n'ecoute que sur 127.0.0.1.
- Les calculs KPI restent executes et valides par Python.
- En cas d'indisponibilite Qwen, le cockpit continue en mode Python securise.

FICHIERS PRINCIPAUX
- 01_INSTALLER.bat : dependances Python.
- 10_INSTALLER_QWEN_LOCAL.bat : installation/test llama.cpp et modele.
- 11_TESTER_QWEN_LOCAL.bat : diagnostic complet.
- 02_LANCER_PATH_FORWARD.bat : lancement normal.
- models/Qwen3-0.6B-Q8_0.gguf : modele a ajouter localement.

CONFIGURATION
Copiez config.template.json vers config.json uniquement si vous devez changer
les chemins, le port, le nombre de threads CPU ou l'adresse locale de Qwen.

HEBERGEMENT
La machine qui heberge l'application doit contenir le modele GGUF et llama.cpp.
Une plateforme cloud qui ne permet pas d'installer un executable local ou de
conserver un fichier d'environ 600 Mo ne pourra pas lancer ce modele.
