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

## Gemini Extractor

Déployer le backend avec un seul worker UVicorn. Dans les variables Render,
ajouter `OPENAI_API_KEY` depuis la configuration privée de Mockify et
`ORDERIFY_EXTRACTOR_API_KEY` (même secret que dans le TUI). Si une
`ORDERIFY_API_KEY` est déjà partagée, elle peut servir à la place.
La clé dédiée évite de changer l’authentification des autres outils.
Ne pas enregistrer de clé en Git, dans le prompt ou dans un rapport.

- `POST /gemini-extractor/{id}/prepare` : démarre une préparation sans écriture Etsy.
- `GET /gemini-extractor/{id}/jobs/{job_id}` : état et, une fois prêt, PNG et inventaire à sauvegarder.
- `POST /gemini-extractor/{id}/apply` : applique et relit le SKU ; avec `reconcile=true`, relit sans jamais écrire.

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
