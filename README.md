# Orderify Backend

Backend FastAPI de production utilisé par les outils locaux Orderify.

## Variables Render

```env
ETSY_API_KEY=...
ETSY_SECRET=...
ETSY_REFRESH_TOKEN=...
REDIRECT_URI=https://orderify-d26d.onrender.com/callback
# Facultatif : ORDERIFY_API_KEY=UNE_CLE_FORTE_PARTAGEE_AVEC_LES_CLIENTS_LOCAUX
```

## Démarrage

```text
uvicorn main:app --host 0.0.0.0 --port $PORT
```

## Sécurité

- `/`, `/health`, `/authorize` et `/callback` sont publics.
- Lorsque `ORDERIFY_API_KEY` est configurée, les routes de données exigent `X-Orderify-Key`. Sans cette variable, le mode personnel compatible reste accessible.
- Le backend contacte Etsy depuis Render; les applications locales ne doivent jamais contacter Etsy directement.
- Les fichiers `.env` et `tokens.json` ne doivent jamais être ajoutés à Git.

## Compatibilité

Les routes historiques restent disponibles. `/test-orders`, `/debug-env` et `/refresh-token` sont des alias cachés des routes de production correspondantes.

## Publication de drafts

- `POST /listing-publish/{id}/preview` vérifie le draft, l'inventaire, la mise en avant et les empreintes des images sans écrire sur Etsy.
- `POST /listing-publish/{id}/apply` exige l'empreinte fraîche de l'aperçu, la confirmation `PUBLISH` et les fichiers correspondants.
- L'activation du listing reste la dernière opération, après vérification du SEO et de l'ordre des images. Une erreur antérieure déclenche une restauration de l'inventaire, du SEO et des images ajoutées.

## SKU Generator

Déployer le backend avec un seul worker UVicorn. Le client peut signer les
requêtes à l’aide du secret Etsy déjà partagé avec Render ; il ne l’envoie
jamais. Une clé Orderify dédiée préexistante reste compatible. Render utilise
son `OPENAI_API_KEY` si configurée ; sinon le client fournit la clé de Mockify
uniquement sur la requête de préparation authentifiée. Ne pas journaliser
les en-têtes de ces routes ni enregistrer les clés dans Git.

- `POST /gemini-extractor/{id}/prepare` : démarre une préparation sans écriture Etsy.
- `GET /gemini-extractor/{id}/capabilities` : vérifie la prise en charge des SKU courts et planches numérotées sans appel Etsy ni OpenAI.
- `GET /gemini-extractor/missing` : liste les fiches actives dont toutes les variantes sont sans SKU, pour les modes boutique.
- `GET /gemini-extractor/{id}/jobs/{job_id}` : état et, une fois prêt, PNG ou manifeste de la série et inventaire.
- `GET /gemini-extractor/{id}/jobs/{job_id}/textures/{number}` : récupère un motif vérifié d’une série.
- `POST /gemini-extractor/{id}/apply` : applique puis relit un nouveau SKU. Si un SKU commun existe déjà, ou avec `reconcile=true`, ne fait qu’une vérification Etsy.

Le vérificateur propose les SKU courts sans appel supplémentaire. Le statut
expose le coût par étape en USD d’après les tokens observés et les tarifs
publics, ou `null` lorsqu’il manque l’usage ou le tarif.

La génération et la vérification des motifs se font en parallèle par défaut.
`ORDERIFY_SKU_IMAGE_WORKERS` limite le nombre de tâches simultanées (1 à 9,
9 par défaut). Le backend attend en cas de limite de débit OpenAI confirmée ;
il ne rejoue pas une génération après une erreur réseau ou un quota épuisé.

Un refus visuel déclenche au plus une retouche du seul motif concerné, avec
le même vérificateur. Une série incomplète ne modifie pas Etsy. Si elle peut
être reprise, les motifs validés restent en mémoire 30 minutes sur le même
worker ; relancer le même ID reprend uniquement les numéros manquants.

Sur les planches régulières de neuf motifs, le serveur propose des découpes
à partir des pastilles roses avant de les vérifier visuellement numéro par
numéro. Si elles échouent, il essaie la localisation par IA sur la même photo.
Un arrêt de recherche indique le motif du refus pour les premières photos.

Le prompt livré est `gemini_extractor_prompt.txt`. Le remplacer via
`ORDERIFY_EXTRACTOR_PROMPT` sur Render sans changer le code. Modèles par défaut :
`gpt-image-2.5-sunburst` et `gpt-5.6-luna`, surchargeables via
`ORDERIFY_EXTRACTOR_IMAGE_MODEL` et `ORDERIFY_EXTRACTOR_CHECKER_MODEL`.
Les préparations sont en mémoire et expirent au bout de 30 minutes après leur
fin. Après redémarrage, la relecture d’une écriture incertaine reste possible à
partir du journal local. En l’absence de preuve, le TUI conserve les fichiers
et ne rejoue pas l’écriture.

## Tests hors ligne

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```
