# Le registre d'un compte-titres

Référence de l'origine des lignes, des provisions automatiques et des doublons à l'import pour un PEA ou un CTO
(`services/stock_provisions.py`, `services/imports/stock_matching.py`, `services/transaction_origin.py`). Le code la
suit, et chaque changement de comportement la met à jour. Les règles d'abord ; le journal daté en fin.

## D'où vient une ligne

**O1.** Chaque transaction titres ou crypto porte son origine dans une colonne chiffrée, `origin_enc` :

| `origin` | Vient de |
| --- | --- |
| `manual` | le formulaire (achat, vente, dépôt, opération crypto, transfert entre comptes) |
| `csv:<parser>` | un import par plateforme : `csv:generic_stock`, `csv:degiro`, `csv:binance`… |
| `bulk` | l'import CSV historique encore offert pour la crypto (`/crypto/transactions/bulk-composite`) |
| `photo` | l'import par photo |
| `auto_provision` | une provision automatique (P1), titres seulement |
| `NULL` | une ligne antérieure à la colonne : origine inconnue, rien n'est affiché |

Chiffrée parce que le nom d'un parser dit le courtier, chiffré partout ailleurs. Aucune migration ne la remplit : la
clé est propre à chaque utilisateur. Une provision antérieure se lit `auto_provision` par son drapeau. Sur une ligne
crypto, `is_auto_provision` marque une jambe d'un groupe (`docs/crypto-ledger.md`), qui porte l'origine du groupe.

## Les provisions automatiques

**P1. Une provision est dérivée, jamais saisie.** C'est un `DEPOSIT EUR` noté « Provision automatique », marqué
`is_auto_provision`, daté une seconde avant l'achat qu'il finance. Une ligne écrite avant le drapeau se reconnaît à sa
note. Elle ne se modifie ni ne se supprime à la main (409) : elle se recalcule à chaque écriture sur le compte.

**P2.** Le compte se rejoue sans ses provisions, dans l'ordre de l'import (date, puis dépôts, dividendes, achats,
ventes). Un achat qui manque d'espèces reçoit une provision de ce qui lui manque, arrondie au centime. Toute écriture
(création, modification, suppression, import) recalcule l'ensemble : une provision existante est gardée, ajustée,
supprimée, ou une nouvelle est écrite. Supprimer un achat emporte donc sa provision.

**P3. Un vrai dépôt remplace la provision qu'il couvre, même daté jusqu'à 7 jours après l'achat.** Sur un PEA, on ne
peut pas acheter sans espèces : un dépôt postérieur à l'achat est un décalage de date entre l'avis d'opéré et le
relevé espèces. Avant de provisionner, l'achat prend les dépôts réels des 7 jours qui suivent, du plus ancien au plus
récent. L'historique se reconstruit donc à partir de 7 jours avant la date écrite.

**P4.** L'aperçu d'un import liste les provisions qu'il change (`stock_provisions` : avant, après, dépôts qui les
absorbent), et la confirmation renvoie leur nombre (`provisions_changed`).

## Les doublons à l'import

**D1. Une ligne du fichier ressemble à une ligne stockée** quand elle a le même actif, le même type (un `GIFT EUR`
vaut un `DIVIDEND EUR`), le même jour à Paris, et :

- pour une ligne en euros : le même montant au centime ;
- sinon : la même quantité à la précision la plus grossière des deux (à 0,1 % près), et un prix à 1 % près.

Les frais ne comptent pas : une saisie les omet souvent. Les provisions ne sont jamais comparées : elles sont dérivées
(P1), un dépôt importé les remplace par P3.

**D2. Le même jour, pas une fenêtre en heures.** Un fichier sans heure (00:00) et un ordre saisi à 17:30 tombent le même
jour. Deux jours d'écart font déjà deux vrais ordres (mesure du 09/12, journal).

**D3. Un pour un.** Une ligne stockée n'est revendiquée que par une ligne du fichier, et l'appariement en trouve le plus
possible. Quand une ligne du fichier et ses semblables n'ont pas autant de lignes stockées en face, toutes sont
`ambiguous` : celle restée sans jumelle stockée est importée par défaut (un ordre de plus), les autres ignorées.

**D4. Les statuts et le choix par défaut**, que l'utilisateur change ligne par ligne (Importer / Ignorer / Remplacer) :

| Statut | Quand | Par défaut |
| --- | --- | --- |
| `new` | aucune ligne semblable | importer |
| `duplicate` | même ligne à la seconde près : un import déjà fait | ignorer |
| `probable_duplicate` | semblable, mais pas à la seconde | ignorer |
| `replaces_manual` | semblable à une saisie (`manual`) | remplacer : l'avis d'opéré fait foi, comme côté banque (L8) |
| `ambiguous` | D3 | voir D3 |

Une ligne identique en tout ce qu'un remplacement écrirait (date à la seconde, quantité, prix, frais, notes) n'offre
que Ignorer et Garder les deux (`match.identical`) : la remplacer ne changerait que son origine.

**D5. Remplacer, c'est réécrire la ligne stockée en place** : son id reste, ses quantité, prix, frais, date et notes
deviennent ceux du fichier, et son origine `csv:<parser>`. Rien n'est supprimé, et une vente qui dépasserait alors la
position laisse la ligne telle quelle. La confirmation reclasse tout côté serveur : un remplacement ne vise qu'une des
lignes semblables de la ligne, chacune une seule fois. Un client qui n'envoie aucun choix reçoit les choix par défaut,
ou tout importé s'il a demandé de ne pas ignorer les doublons.

## Journal

**2026-12-09.** Origine, provisions dérivées et doublons approchés (O1, P1 à P4, D1 à D5). Avant : empreinte exacte
(date à la seconde, actif, type, quantité) tenue dans un ensemble, sans origine ; une provision écrite une fois pour
toutes à la création d'un achat, jamais retirée, comptée dans `total_deposits` ; l'import CSV historique des titres
sans aucune détection de doublon. Mesuré sur le dump de prod du 22/11 (315 lignes titres) :

- D2 : 0 paire même compte, actif, type, jour et quantité. En revanche, sur deux jours, ESE ×5 les 07 et 09/04/2025 (prix
  à 0,7 %) aurait fusionné à tort ; PUST ×2 (3,6 %) et ESE ×4 (2,2 %) les 24 et 25/02/2025 sont écartés par le prix ;
- P2 seul : 3 provisions (06/11 : 303,30 et 496,72 € ; 12/11 : 61,59 €), toutes reproduites à l'identique ;
- P3 avec l'import simulé du relevé espèces PEA (1 000 € le 06/11, 750 € le 20/11, absents de la base) : les trois
  disparaissent. Le 1 000 € daté de 9 h précède les achats de 10 h 47 et 10 h 49 et laisse 199,97 € d'espèces, qui
  couvrent les 61,59 € du 12/11 : ce n'était ni un vrai manque ni un décalage de date, mais le reste de ce versement
  jamais saisi. Fenêtre de 7 ou de 14 jours : même résultat.

**2026-12-09, essai en local.** Réimport du relevé espèces PEA sur la base de dev : les 56 lignes sortent « déjà
importées », toutes identiques à l'existant. Remplacer n'y apportait rien : une ligne identique n'offre plus que Ignorer
et Garder les deux (D4).
