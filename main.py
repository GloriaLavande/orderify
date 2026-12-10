"""Orderify backend: production gateway between local tools and Etsy Open API v3."""

import base64
import hashlib
import html
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlparse

import requests
from fastapi import Body, Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

if __package__:
    from .gemini_extractor import make_router as make_extractor_router
else:
    from gemini_extractor import make_router as make_extractor_router


APP_NAME = "Orderify API"
APP_VERSION = "3.9.3"
STARTED_AT = time.time()

CLIENT_ID = os.getenv("ETSY_API_KEY")
CLIENT_SECRET = os.getenv("ETSY_SECRET")
REDIRECT_URI = os.getenv("REDIRECT_URI")
API_KEY = os.getenv("ORDERIFY_API_KEY")
ENV_REFRESH_TOKEN = os.getenv("ETSY_REFRESH_TOKEN")

SCOPES = "transactions_r transactions_w shops_r listings_r listings_w listings_d"
AUTH_URL = "https://www.etsy.com/oauth/connect"
TOKEN_URL = "https://api.etsy.com/v3/public/oauth/token"
API_BASE = "https://openapi.etsy.com/v3/application"
REQUEST_TIMEOUT = max(10, int(os.getenv("ETSY_REQUEST_TIMEOUT", "45")))
TOKEN_FILE = Path(os.getenv("ETSY_TOKEN_FILE", "tokens.json"))
INDEX_FILE = Path(__file__).with_name("index.html")

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description="Passerelle sécurisée pour les commandes, expéditions et statistiques Etsy d’Orderify.",
    openapi_tags=[
        {"name": "service", "description": "État et configuration non sensible du service."},
        {"name": "oauth", "description": "Autorisation OAuth Etsy."},
        {"name": "orders", "description": "Commandes et articles Etsy."},
        {"name": "shipping", "description": "Suivi et transporteurs."},
        {"name": "analytics", "description": "Données et statistiques des listings."},
        {"name": "listings", "description": "Aperçu et publication contrôlée des drafts."},
        {"name": "pricing", "description": "Aperçu et modification sécurisée des prix."},
        {"name": "admin", "description": "Actions administratives protégées."},
    ],
)

STATE = {
    "code_verifier": None,
    "oauth_state": None,
    "oauth_started_at": None,
    "access_token": None,
    "refresh_token": ENV_REFRESH_TOKEN,
    "expires_at": None,
    "shop_id": None,
}
_TOKEN_LOCK = threading.RLock()
_THUMBNAIL_CACHE = {}
_INVENTORY_CACHE = {}
_INVENTORY_CACHE_SECONDS = 300


def _build_etsy_session():
    retries = Retry(
        total=3,
        connect=3,
        read=2,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retries, pool_connections=10, pool_maxsize=10)
    session = requests.Session()
    session.headers.update({"Accept": "application/json", "User-Agent": f"Orderify/{APP_VERSION}"})
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


ETSY_SESSION = _build_etsy_session()


def _safe_json(response):
    try:
        return response.json()
    except ValueError:
        return {"message": "Réponse Etsy non JSON", "body": response.text[:500]}


def load_tokens_from_disk():
    if not TOKEN_FILE.exists():
        return
    try:
        saved = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    for key in ("access_token", "refresh_token", "expires_at"):
        if saved.get(key) is not None:
            STATE[key] = saved[key]


def save_tokens_to_disk():
    payload = {
        "access_token": STATE["access_token"],
        "refresh_token": STATE["refresh_token"],
        "expires_at": STATE["expires_at"],
    }
    temporary_file = TOKEN_FILE.with_suffix(TOKEN_FILE.suffix + ".tmp")
    try:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary_file.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary_file, TOKEN_FILE)
    except OSError:
        # Render peut utiliser un disque éphémère; le token reste alors en mémoire.
        pass


load_tokens_from_disk()


def require_api_key(x_orderify_key: str = Header(default=None, alias="X-Orderify-Key")):
    if not API_KEY:
        return
    if not x_orderify_key or not secrets.compare_digest(x_orderify_key, API_KEY):
        raise HTTPException(401, "Clé API Orderify absente ou invalide")


PROTECTED = [Depends(require_api_key)]


def generate_pkce_pair():
    code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    digest = hashlib.sha256(code_verifier.encode()).digest()
    code_challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return code_verifier, code_challenge


def refresh_access_token():
    with _TOKEN_LOCK:
        refresh_token = STATE.get("refresh_token") or ENV_REFRESH_TOKEN
        if not refresh_token:
            raise HTTPException(401, "Autorisation Etsy requise via /authorize")

        response = ETSY_SESSION.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": CLIENT_ID,
                "refresh_token": refresh_token,
            },
            timeout=REQUEST_TIMEOUT,
        )
        data = _safe_json(response)
        if response.status_code != 200:
            raise HTTPException(401, f"Impossible de renouveler l'autorisation Etsy: {data}")

        STATE["access_token"] = data.get("access_token")
        STATE["refresh_token"] = data.get("refresh_token") or refresh_token
        STATE["expires_at"] = time.time() + data.get("expires_in", 3600) - 60
        save_tokens_to_disk()
        return STATE["access_token"]


def ensure_valid_token():
    with _TOKEN_LOCK:
        if STATE.get("access_token") and STATE.get("expires_at", 0) > time.time():
            return STATE["access_token"]
        return refresh_access_token()


def get_headers():
    if not CLIENT_ID or not CLIENT_SECRET:
        raise HTTPException(503, "Configuration Etsy incomplète sur le serveur")
    return {
        "Authorization": f"Bearer {ensure_valid_token()}",
        "x-api-key": f"{CLIENT_ID}:{CLIENT_SECRET}",
    }


def etsy_request(method, path, *, params=None, data=None, json_data=None, files=None, authenticated=True,
                 allow_redirects=True):
    url = path if path.startswith("http") else f"{API_BASE}{path}"
    headers = get_headers() if authenticated else None
    try:
        request_kwargs = {
            "headers": headers,
            "params": params,
            "data": data,
            "files": files,
            "timeout": REQUEST_TIMEOUT,
        }
        if json_data is not None:
            request_kwargs["json"] = json_data
        if not allow_redirects:
            request_kwargs["allow_redirects"] = False
        response = ETSY_SESSION.request(method, url, **request_kwargs)
    except requests.RequestException as exc:
        raise HTTPException(502, f"Etsy est momentanément inaccessible: {exc}") from exc
    return response, _safe_json(response)


def require_etsy_success(response, data, operation):
    if response.status_code >= 400:
        detail = data.get("error") or data.get("message") if isinstance(data, dict) else data
        raise HTTPException(response.status_code, f"{operation}: {detail or 'erreur Etsy'}")


def get_shop_id_for_user():
    if STATE.get("shop_id"):
        return STATE["shop_id"]
    access_token = ensure_valid_token()
    user_id = access_token.split(".")[0]
    response, data = etsy_request("GET", f"/users/{user_id}/shops")
    require_etsy_success(response, data, "Récupération de la boutique")
    shop_id = data.get("shop_id")
    if not shop_id and data.get("results"):
        shop_id = data["results"][0].get("shop_id")
    if not shop_id:
        raise HTTPException(502, "Aucune boutique Etsy associée à cette autorisation")
    STATE["shop_id"] = shop_id
    return shop_id


def get_listing_thumbnail(listing_id):
    if listing_id in _THUMBNAIL_CACHE:
        return _THUMBNAIL_CACHE[listing_id]
    response, data = etsy_request("GET", f"/listings/{listing_id}/images")
    if response.status_code != 200 or not data.get("results"):
        _THUMBNAIL_CACHE[listing_id] = None
        return None
    image = data["results"][0]
    url = image.get("url_fullxfull") or image.get("url_570xN") or image.get("url_170x135") or image.get("url_75x75")
    _THUMBNAIL_CACHE[listing_id] = url
    return url


def _normalized_variation_value(value):
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(character for character in decomposed if character.isalnum())


def get_listing_inventory_products(listing_id):
    """Lit l'inventaire actuel uniquement côté backend Render, avec cache court."""
    cached = _INVENTORY_CACHE.get(listing_id)
    now = time.time()
    if cached and now - cached[0] < _INVENTORY_CACHE_SECONDS:
        return cached[1]
    response, data = etsy_request("GET", f"/listings/{listing_id}/inventory")
    products = data.get("products", []) if response.status_code == 200 else []
    _INVENTORY_CACHE[listing_id] = (now, products)
    return products


def get_listing_inventory_sku(listing_id, variations):
    """Retrouve le SKU courant quand l'instantané historique Etsy n'en avait pas."""
    if not listing_id:
        return None
    products = get_listing_inventory_products(listing_id)
    selected_by_id = {
        str(variation.get("property_id")): str(variation.get("value_id"))
        for variation in (variations or [])
        if variation.get("property_id") is not None
        and variation.get("value_id") is not None
    }
    selected_by_name = {
        _normalized_variation_value(variation.get("formatted_name")):
        _normalized_variation_value(variation.get("formatted_value"))
        for variation in (variations or [])
        if variation.get("formatted_name") and variation.get("formatted_value")
    }

    matches = []
    all_skus = set()
    for product in products:
        sku = str(product.get("sku") or "").strip()
        if not sku:
            continue
        all_skus.add(sku)
        comparable = 0
        mismatch = False
        for value in product.get("property_values", []):
            property_id = value.get("property_id")
            property_name = _normalized_variation_value(value.get("property_name"))
            expected_id = selected_by_id.get(str(property_id))
            expected_value = selected_by_name.get(property_name)
            if expected_id is not None:
                comparable += 1
                value_ids = {str(item) for item in value.get("value_ids", [])}
                if expected_id not in value_ids:
                    mismatch = True
                    break
            elif expected_value:
                comparable += 1
                values = {
                    _normalized_variation_value(item)
                    for item in value.get("values", [])
                }
                if expected_value not in values:
                    mismatch = True
                    break
        if not mismatch and comparable:
            matches.append((comparable, sku))

    if matches:
        best_score = max(score for score, _ in matches)
        best_skus = {sku for score, sku in matches if score == best_score}
        if len(best_skus) == 1:
            return best_skus.pop()
    if len(all_skus) == 1:
        return all_skus.pop()
    return None


def money_value(value):
    value = value or {}
    return (value.get("amount", 0) or 0) / (value.get("divisor", 100) or 100)


def _decimal_price(value):
    """Convertit un prix Etsy (Money ou nombre) en Decimal sans erreur de float."""
    if isinstance(value, dict):
        divisor = Decimal(str(value.get("divisor") or 100))
        return Decimal(str(value.get("amount") or 0)) / divisor
    return Decimal(str(value))


def _is_no_strap_variant(variant):
    """Repère les options Etsy dont une valeur de variation contient « No strap »."""
    return "no strap" in " ".join(str(variant or "").lower().split())


def _inventory_fingerprint(payload):
    """Empreinte stable du payload restaurable utilisé pour bloquer les données périmées."""
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _normalized_variant_name(variant):
    value = unicodedata.normalize("NFKD", str(variant or ""))
    value = "".join(char for char in value if not unicodedata.combining(char)).lower()
    for token in ("·", "_", "/", "-", "&", "+"):
        value = value.replace(token, " ")
    return " ".join(value.split())


def _kindle_pricing_rule(variant):
    """Classe une valeur de variation dans une règle de prix cible."""
    normalized = _normalized_variant_name(variant)
    if "clear back no strap" in normalized or "clearback no strap" in normalized:
        return "Clear Back No Strap"
    if (
        "build in hand strap" in normalized
        or "built in hand strap" in normalized
    ):
        return "Built-in Hand Strap"
    if "clearback hand strap" in normalized or "clear back hand strap" in normalized:
        return "ClearBack Hand Strap"
    if "rotate detach" in normalized:
        return "Rotate&Detach"
    if "no strap" in normalized:
        return "No strap"
    return None


def _kindle_discounted_target(rule, current_discounted_price):
    targets = {
        "No strap": Decimal("14.33"),
        "Clear Back No Strap": Decimal("18.90"),
        "Built-in Hand Strap": Decimal("21.90"),
        "ClearBack Hand Strap": Decimal("21.60"),
    }
    if rule in targets:
        return targets[rule]
    if rule == "Rotate&Detach":
        reference_targets = (
            (Decimal("19.93"), Decimal("23.90")),
            (Decimal("17.53"), Decimal("21.70")),
        )
        return min(
            reference_targets,
            key=lambda pair: min(
                abs(current_discounted_price - pair[0]),
                abs(current_discounted_price - pair[1]),
            ),
        )[1]
    return None


def _parse_delivered_targets(raw_config):
    """Valide la politique locale transmise au backend pour les totaux livrés."""
    if not raw_config:
        raise HTTPException(422, "Configuration des prix livrés manquante")
    try:
        config = json.loads(raw_config) if isinstance(raw_config, str) else dict(raw_config)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(422, "Configuration des prix livrés invalide") from exc
    targets = config.get("delivered_targets_eur") or config.get("targets")
    required = {
        "No strap",
        "Clear Back No Strap",
        "Built-in Hand Strap",
        "ClearBack Hand Strap",
        "Rotate&Detach sans sangle - standard",
    }
    if not isinstance(targets, dict) or not required.issubset(targets):
        raise HTTPException(422, "La configuration ne contient pas toutes les cibles livrées")
    try:
        normalized_targets = {
            key: Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            for key, value in targets.items()
        }
        no_strap_cap = Decimal(str(
            config.get("no_strap_discounted_item_cap_eur", "14.33")
        )).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        no_strap_max_increase = Decimal(str(
            config.get("no_strap_maximum_discounted_increase_from_saved_baseline_eur", "1.00")
        )).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(422, "Montant invalide dans la configuration des prix livrés") from exc
    if any(value <= 0 for value in normalized_targets.values()):
        raise HTTPException(422, "Les cibles livrées doivent être positives")
    if no_strap_cap <= 0 or no_strap_max_increase < 0:
        raise HTTPException(422, "Plafond No strap invalide")
    attraction_overrides = []
    for index, item in enumerate(config.get("attraction_price_overrides") or []):
        if not isinstance(item, dict):
            raise HTTPException(422, f"Prix d’attraction invalide à la ligne {index + 1}")
        model = _normalized_variant_name(item.get("model"))
        style = _normalized_variant_name(item.get("style"))
        try:
            discounted_price = Decimal(str(item.get("discounted_price_eur"))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise HTTPException(422, f"Prix d’attraction invalide à la ligne {index + 1}") from exc
        if not model or not style or discounted_price <= 0:
            raise HTTPException(422, f"Prix d’attraction incomplet à la ligne {index + 1}")
        attraction_overrides.append({
            "model": model,
            "style": style,
            "discounted_price": discounted_price,
        })
    return {
        "market": str(config.get("market") or "FR").upper(),
        "currency": str(config.get("currency") or "EUR").upper(),
        "quantity": int(config.get("quantity") or 1),
        "shipping_service": str(config.get("shipping_service") or "standard"),
        "allow_price_decreases": bool(config.get("allow_price_decreases", False)),
        "targets": normalized_targets,
        "no_strap_cap": no_strap_cap,
        "no_strap_max_increase": no_strap_max_increase,
        "rotate_low_patterns": [
            _normalized_variant_name(item)
            for item in (config.get("rotate_detach_low_model_patterns") or [])
            if str(item).strip()
        ],
        "review_model_keywords": [
            _normalized_variant_name(item)
            for item in (config.get("review_model_keywords") or ["scribe", "oasis", "kobo", "fire"])
            if str(item).strip()
        ],
        "attraction_overrides": attraction_overrides,
    }


def _parse_discounted_baselines(raw_baselines):
    if not raw_baselines:
        return {}
    try:
        values = json.loads(raw_baselines) if isinstance(raw_baselines, str) else dict(raw_baselines)
        return {
            str(key): Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            for key, value in values.items()
        }
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError) as exc:
        raise HTTPException(422, "Références No strap invalides") from exc


def _attraction_price_override(model, style, config):
    """Retourne le prix d’appel exact d’une combinaison explicitement protégée."""
    normalized_model = _normalized_variant_name(model)
    normalized_style = _normalized_variant_name(style)
    for item in config.get("attraction_overrides") or []:
        if item["model"] == normalized_model and item["style"] == normalized_style:
            return item["discounted_price"]
    return None


def _product_model_style(property_values, sku=""):
    """Extrait modèle et style sans dépendre de la position des propriétés Etsy."""
    model_values = []
    style_values = []
    other_values = []
    for item in property_values or []:
        values = [str(value) for value in (item.get("values") or []) if str(value).strip()]
        name = _normalized_variant_name(item.get("property_name") or "")
        if any(token in name for token in ("model", "device", "kindle", "kobo", "reader")):
            model_values.extend(values)
        elif any(token in name for token in ("style", "case", "cover", "strap")):
            style_values.extend(values)
        else:
            other_values.extend(values)
    all_values = model_values + style_values + other_values
    if not style_values:
        style_values = [
            value for value in all_values
            if any(token in _normalized_variant_name(value) for token in (
                "strap", "clear back", "clearback", "rotate", "detach", "magnetic"
            ))
        ]
    if not model_values:
        style_set = set(style_values)
        model_values = [value for value in all_values if value not in style_set]
    return (
        " / ".join(model_values) or str(sku or "Modèle inconnu"),
        " / ".join(style_values) or "Style inconnu",
    )


def _stable_baseline_key(product, offering_index):
    """Identité stable d'une offre, indépendante de l'ordre des produits Etsy."""
    identity = {
        "sku": product.get("sku") or "",
        "property_values": [{
            "property_id": item.get("property_id"),
            "value_ids": item.get("value_ids") or [],
            "values": item.get("values") or [],
        } for item in product.get("property_values") or []],
        "offering_index": offering_index,
    }
    digest = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:20]
    return f"{product.get('sku') or 'sans-sku'}:{digest}"


def _delivered_pricing_rule(model, style, config):
    """Classe uniquement des constructions certaines; aucune proximité de prix."""
    normalized_model = _normalized_variant_name(model)
    normalized_style = _normalized_variant_name(style)
    combined = f"{normalized_model} {normalized_style}".strip()
    special = next(
        (keyword for keyword in config["review_model_keywords"] if keyword in normalized_model),
        None,
    )
    if special:
        return None, f"modèle particulier à vérifier ({special})"
    if "clear back no strap" in combined or "clearback no strap" in combined:
        return "Clear Back No Strap", None
    if "build in hand strap" in combined or "built in hand strap" in combined:
        return "Built-in Hand Strap", None
    if "clearback hand strap" in combined or "clear back hand strap" in combined:
        return "ClearBack Hand Strap", None
    if "rotate detach" in combined:
        # Ancien nom erroné de l'usine. Il reste un alias tarifaire temporaire
        # jusqu'à ce que la migration d'inventaire l'ait supprimé partout.
        if any(pattern in normalized_model for pattern in config["rotate_low_patterns"]):
            if "Rotate&Detach sans sangle - bas" not in config["targets"]:
                return None, "cible du niveau bas absente"
            return "Rotate&Detach sans sangle - bas", None
        return "Rotate&Detach sans sangle - standard", None
    if "side magnetic" in combined or "magnetic back" in combined:
        return None, "construction magnétique distincte à vérifier"
    if "no strap" in combined or "sans sangle" in combined:
        return "No strap", None
    return None, "variante inconnue"


def _get_listing_shipping_profile(listing_id):
    response, data = etsy_request(
        "GET",
        "/listings/batch/shipping",
        params={"listing_ids": str(listing_id)},
    )
    require_etsy_success(response, data, "Récupération du profil de livraison")
    for item in data.get("results") or []:
        if int(item.get("listing_id") or 0) == int(listing_id):
            return item.get("shipping_profile")
    return None


def _fr_primary_shipping(profile, currency="EUR"):
    """Retourne le port principal FR d'un profil manuel, jamais le coût additionnel."""
    if not isinstance(profile, dict):
        return None, None, "profil de livraison inconnu"
    if str(profile.get("profile_type") or "manual").lower() != "manual":
        return None, None, "livraison calculée : devis France requis"
    for destination in profile.get("shipping_profile_destinations") or []:
        if str(destination.get("destination_country_iso") or "").upper() != "FR":
            continue
        money = destination.get("primary_cost")
        if not isinstance(money, dict) or money.get("amount") is None:
            return None, None, "coût principal France inconnu"
        money_currency = str(money.get("currency_code") or currency).upper()
        if money_currency != str(currency).upper():
            return None, None, f"devise du port inattendue ({money_currency})"
        divisor = Decimal(str(money.get("divisor") or 100))
        cost = (Decimal(str(money.get("amount"))) / divisor).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return cost, "profil Etsy · destination FR · primary_cost", None
    return None, None, "destination France absente du profil"


def _base_price_for_discounted_target(target, multiplier, prefer_lowest=False):
    """Trouve un prix Etsy au centime donnant exactement la cible après remise."""
    approximate = (target / multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    candidates = [approximate + Decimal(offset) / Decimal("100") for offset in range(-4, 5)]
    exact = [
        candidate
        for candidate in candidates
        if candidate > 0
        and (candidate * multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == target
    ]
    if not exact:
        raise HTTPException(422, f"Impossible d’atteindre exactement le prix remisé {target}")
    if prefer_lowest:
        return min(exact)
    return min(exact, key=lambda candidate: abs(candidate - (target / multiplier)))


def _clean_inventory_payload(
    inventory,
    adjustment,
    no_strap_policy="full",
    pricing_profile="fixed",
    sale_discount_percent=40,
    delivered_context=None,
):
    """Reconstruit le payload complet accepté par updateListingInventory."""
    if no_strap_policy not in {"full", "exclude", "half"}:
        raise HTTPException(422, "Politique No strap invalide : full, exclude ou half")
    if pricing_profile not in {"fixed", "kindle_sale_targets", "delivered_targets"}:
        raise HTTPException(422, "Profil de prix invalide")
    try:
        discount = Decimal(str(sale_discount_percent))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(422, "Promotion invalide") from exc
    if discount < 0 or discount >= 100:
        raise HTTPException(422, "La promotion doit être comprise entre 0 et 99,99 %")
    multiplier = (Decimal("100") - discount) / Decimal("100")
    delivered_context = delivered_context or {}
    delivered_config = delivered_context.get("config")
    shipping_cost = delivered_context.get("shipping_cost")
    shipping_source = delivered_context.get("shipping_source")
    shipping_error = delivered_context.get("shipping_error")
    baselines = delivered_context.get("baselines") or {}
    promotion_source = delivered_context.get("promotion_source") or "non renseignée"
    if pricing_profile == "delivered_targets" and delivered_config is None:
        raise HTTPException(422, "Contexte des prix livrés manquant")
    products = []
    changes = []
    for product_index, source_product in enumerate(inventory.get("products") or []):
        product = {
            "sku": source_product.get("sku") or "",
            "property_values": [],
            "offerings": [],
        }
        for source_property in source_product.get("property_values") or []:
            property_value = {
                key: source_property[key]
                for key in ("property_id", "property_name", "scale_id", "value_ids", "values")
                if source_property.get(key) is not None
            }
            product["property_values"].append(property_value)

        variant = " · ".join(
            "/".join(str(value) for value in (item.get("values") or []))
            for item in product["property_values"]
            if item.get("values")
        ) or product["sku"] or f"Option {product_index + 1}"
        model, style = _product_model_style(product["property_values"], product["sku"])
        is_no_strap = _is_no_strap_variant(variant)
        applied_adjustment = adjustment
        pricing_rule = "Montant fixe"
        matched = True
        attraction_discounted_price = None
        if is_no_strap and no_strap_policy == "exclude":
            applied_adjustment = Decimal("0")
        elif is_no_strap and no_strap_policy == "half":
            applied_adjustment = (adjustment / Decimal("2")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        if pricing_profile == "kindle_sale_targets":
            pricing_rule = _kindle_pricing_rule(variant) or "Non reconnue"
            matched = pricing_rule != "Non reconnue"
        elif pricing_profile == "delivered_targets":
            attraction_discounted_price = _attraction_price_override(
                model, style, delivered_config
            )
            if attraction_discounted_price is not None:
                pricing_rule = "Prix d’attraction"
                match_error = None
                matched = True
            else:
                pricing_rule, match_error = _delivered_pricing_rule(model, style, delivered_config)
                matched = pricing_rule is not None

        for offering_index, source_offering in enumerate(source_product.get("offerings") or []):
            baseline_key = _stable_baseline_key(product, offering_index)
            old_price = _decimal_price(source_offering.get("price"))
            old_discounted_price = (old_price * multiplier).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            status = "inchangé"
            status_detail = None
            delivered_target = None
            baseline_discounted_price = None
            current_total = None
            proposed_total = None
            target_gap = None
            if pricing_profile == "kindle_sale_targets" and matched:
                target_discounted_price = _kindle_discounted_target(
                    pricing_rule, old_discounted_price
                )
                new_price = _base_price_for_discounted_target(
                    target_discounted_price, multiplier
                )
                applied_adjustment = new_price - old_price
            elif pricing_profile == "kindle_sale_targets":
                target_discounted_price = old_discounted_price
                new_price = old_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                applied_adjustment = Decimal("0")
            elif pricing_profile == "delivered_targets":
                baseline_discounted_price = baselines.get(baseline_key, old_discounted_price)
                target_discounted_price = old_discounted_price
                new_price = old_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                applied_adjustment = Decimal("0")
                if shipping_cost is not None:
                    current_total = (old_discounted_price + shipping_cost).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                if shipping_error:
                    status = "à vérifier"
                    status_detail = shipping_error
                elif not matched:
                    status = "à vérifier"
                    status_detail = match_error
                else:
                    if attraction_discounted_price is not None and shipping_cost is not None:
                        delivered_target = (
                            attraction_discounted_price + shipping_cost
                        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    elif attraction_discounted_price is not None:
                        delivered_target = attraction_discounted_price
                    else:
                        delivered_target = delivered_config["targets"].get(pricing_rule)
                    if delivered_target is None:
                        status = "à vérifier"
                        status_detail = "cible livrée absente"
                    elif shipping_cost is None:
                        status = "à vérifier"
                        status_detail = "port France inconnu"
                    elif shipping_cost >= delivered_target:
                        status = "à vérifier"
                        status_detail = "le port est supérieur ou égal à la cible livrée"
                    else:
                        proposed_discounted = (
                            attraction_discounted_price
                            if attraction_discounted_price is not None
                            else (delivered_target - shipping_cost).quantize(
                                Decimal("0.01"), rounding=ROUND_HALF_UP
                            )
                        )
                        if pricing_rule == "No strap":
                            proposed_discounted = min(
                                proposed_discounted,
                                delivered_config["no_strap_cap"],
                                baseline_discounted_price + delivered_config["no_strap_max_increase"],
                            )
                        candidate_price = _base_price_for_discounted_target(
                            proposed_discounted,
                            multiplier,
                            prefer_lowest=attraction_discounted_price is not None,
                        )
                        if (
                            attraction_discounted_price is None
                            and
                            not delivered_config["allow_price_decreases"]
                            and candidate_price < old_price
                        ):
                            status = "déjà au-dessus de la cible"
                            status_detail = "hausse uniquement : baisse non appliquée"
                        else:
                            new_price = candidate_price
                            target_discounted_price = proposed_discounted
                            applied_adjustment = new_price - old_price
                            status = "modification" if new_price != old_price else "inchangé"
                            if attraction_discounted_price is not None:
                                status_detail = "prix d’attraction protégé"
                        final_discounted = (new_price * multiplier).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                        proposed_total = (final_discounted + shipping_cost).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                        target_gap = (proposed_total - delivered_target).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                        if pricing_rule == "No strap" and proposed_total < delivered_target:
                            prefix = f"{status_detail} · " if status_detail else ""
                            status_detail = prefix + "plafond d’appel No strap"
            else:
                new_price = (old_price + applied_adjustment).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                target_discounted_price = (new_price * multiplier).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            if old_price <= 0 or new_price <= 0:
                raise HTTPException(422, f"Prix invalide pour {variant}: {new_price}")
            offering = {
                "price": float(new_price),
                "quantity": source_offering.get("quantity", 0),
                # Un prix d'attraction invisible ne peut pas remplir son rôle.
                # L'override exact SY69JL + No strap implique donc sa disponibilité.
                "is_enabled": (
                    True if attraction_discounted_price is not None
                    else bool(source_offering.get("is_enabled", True))
                ),
            }
            if source_offering.get("readiness_state_id") is not None:
                offering["readiness_state_id"] = source_offering["readiness_state_id"]
            product["offerings"].append(offering)
            changes.append({
                "product_index": product_index,
                "offering_index": offering_index,
                "sku": product["sku"],
                "variant": variant,
                "model": model,
                "style": style,
                "enabled": offering["is_enabled"],
                "is_no_strap": is_no_strap,
                "pricing_rule": pricing_rule,
                "matched": matched,
                "applied_adjustment": float(applied_adjustment),
                "old_price": float(old_price.quantize(Decimal("0.01"))),
                "new_price": float(new_price),
                "discounted_old_price": float(old_discounted_price),
                "discounted_new_price": float(target_discounted_price),
                "discounted_delta": float(target_discounted_price - old_discounted_price),
                "promotion_percent": float(discount),
                "promotion_source": promotion_source,
                "shipping_cost": float(shipping_cost) if shipping_cost is not None else None,
                "shipping_source": shipping_source,
                "current_total": float(current_total) if current_total is not None else None,
                "delivered_target": float(delivered_target) if delivered_target is not None else None,
                "proposed_total": float(proposed_total) if proposed_total is not None else None,
                "target_gap": float(target_gap) if target_gap is not None else None,
                "baseline_key": baseline_key,
                "baseline_discounted_price": (
                    float(baseline_discounted_price)
                    if baseline_discounted_price is not None else None
                ),
                "status": status,
                "status_detail": status_detail,
            })
        products.append(product)

    if not changes:
        raise HTTPException(422, "Ce listing ne contient aucune option tarifaire modifiable")

    payload = {"products": products}
    for key in (
        "price_on_property",
        "quantity_on_property",
        "sku_on_property",
        "readiness_state_on_property",
    ):
        if inventory.get(key) is not None:
            payload[key] = inventory[key]
    return payload, changes


_ROTATE_PLAIN_NAMES = {"rotate detach", "rotate and detach"}
_ROTATE_STRAP_NAMES = {"rotate detach strap", "rotate and detach strap"}


def _rotate_style_property(product):
    """Retourne (index, type) pour les deux anciens libellés exacts."""
    for index, item in enumerate(product.get("property_values") or []):
        values = [_normalized_variant_name(value) for value in (item.get("values") or [])]
        if any(value in _ROTATE_STRAP_NAMES for value in values):
            return index, "strap"
        if any(value in _ROTATE_PLAIN_NAMES for value in values):
            return index, "plain"
    return None, None


def _rotate_product_group(product, style_index):
    """Identité de toutes les dimensions sauf Style, indépendante des IDs Etsy."""
    values = []
    for index, item in enumerate(product.get("property_values") or []):
        if index == style_index:
            continue
        values.append((
            item.get("property_id"),
            _normalized_variant_name(item.get("property_name") or ""),
            tuple(sorted(_normalized_variant_name(value) for value in (item.get("values") or []))),
        ))
    return tuple(sorted(values, key=lambda item: (str(item[0]), item[1], item[2])))


def _offering_merge_signature(product):
    return [(
        offering.get("quantity", 0),
        offering.get("readiness_state_id"),
    ) for offering in (product.get("offerings") or [])]


def _semantic_inventory_fingerprint(inventory):
    """Empreinte logique tolérant seulement la réattribution d'un value_id par Etsy."""
    products = []
    for product in inventory.get("products") or []:
        properties = sorted((
            item.get("property_id"),
            _normalized_variant_name(item.get("property_name") or ""),
            tuple(sorted(_normalized_variant_name(value) for value in (item.get("values") or []))),
        ) for item in (product.get("property_values") or []))
        offerings = []
        for offering in product.get("offerings") or []:
            offerings.append({
                "price": str(_decimal_price(offering.get("price")).quantize(Decimal("0.01"))),
                "quantity": offering.get("quantity", 0),
                "is_enabled": bool(offering.get("is_enabled", True)),
                "readiness_state_id": offering.get("readiness_state_id"),
            })
        products.append({
            "sku": product.get("sku") or "",
            "properties": properties,
            "offerings": offerings,
        })
    products.sort(key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True))
    root = {
        "products": products,
        "price_on_property": inventory.get("price_on_property") or [],
        "quantity_on_property": inventory.get("quantity_on_property") or [],
        "sku_on_property": inventory.get("sku_on_property") or [],
        "readiness_state_on_property": inventory.get("readiness_state_on_property") or [],
    }
    return _inventory_fingerprint(root)


def _device_property_index(product, expected_device=None):
    """Return Device by its property name, or by an exact expected value."""
    matches = []
    for index, item in enumerate(product.get("property_values") or []):
        name = _normalized_variant_name(item.get("property_name") or "")
        if any(token in name for token in ("device", "model", "kindle", "kobo", "reader")):
            matches.append(index)
    if len(matches) > 1:
        raise HTTPException(422, "Plusieurs propriétés Device ambiguës dans un produit")
    if matches:
        return matches[0]
    expected_key = _normalized_variant_name(expected_device)
    if expected_key:
        value_matches = []
        for index, item in enumerate(product.get("property_values") or []):
            joined = " / ".join(
                str(value).strip() for value in (item.get("values") or [])
                if str(value).strip()
            )
            if _normalized_variant_name(joined) == expected_key:
                value_matches.append(index)
        if len(value_matches) > 1:
            raise HTTPException(422, "Plusieurs valeurs Device identiques dans un produit")
        if value_matches:
            return value_matches[0]
    return None


def _device_value(product, expected_device=None):
    index = _device_property_index(product, expected_device)
    if index is None:
        return None
    values = product["property_values"][index].get("values") or []
    return " / ".join(str(value).strip() for value in values if str(value).strip())


def _device_combination_signature(product, expected_device=None):
    """Identify a product by every variation except Device."""
    device_index = _device_property_index(product, expected_device)
    values = []
    for index, item in enumerate(product.get("property_values") or []):
        if index == device_index:
            continue
        values.append((
            item.get("property_id"),
            _normalized_variant_name(item.get("property_name") or ""),
            tuple(sorted(_normalized_variant_name(value) for value in (item.get("values") or []))),
        ))
    return tuple(sorted(values, key=lambda item: (str(item[0]), item[1], item[2])))


def _canonical_device_style(style):
    return _kindle_pricing_rule(style) or _normalized_variant_name(style)


def _parse_device_styles(raw_styles):
    if raw_styles in (None, "", []):
        return []
    try:
        styles = json.loads(raw_styles) if isinstance(raw_styles, str) else list(raw_styles)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(422, "Liste de styles Device invalide") from exc
    if not isinstance(styles, list):
        raise HTTPException(422, "La liste de styles Device doit être un tableau")
    cleaned = [str(style).strip() for style in styles if str(style).strip()]
    if len({_canonical_device_style(style) for style in cleaned}) != len(cleaned):
        raise HTTPException(422, "La liste de styles Device contient des doublons")
    return cleaned


def _add_device_option_payload(inventory, source_device, new_device, included_styles=None):
    """Clone all combinations of one Device value under a new Device value."""
    clean, _changes = _clean_inventory_payload(inventory, Decimal("0"))
    source_key = _normalized_variant_name(source_device)
    new_key = _normalized_variant_name(new_device)
    if not source_key or not new_key:
        raise HTTPException(422, "Le Device source et le nouveau Device sont obligatoires")
    if source_key == new_key:
        raise HTTPException(422, "Le nouveau Device doit être différent du Device source")

    all_source_products = [
        product for product in clean.get("products") or []
        if _normalized_variant_name(_device_value(product, source_device)) == source_key
    ]
    if not all_source_products:
        raise HTTPException(422, f"Device source introuvable : {source_device}")

    included_styles = _parse_device_styles(included_styles)
    selected_style_keys = {_canonical_device_style(style) for style in included_styles}
    source_products = list(all_source_products)
    found_style_keys = set()
    for product in all_source_products:
        _model, style = _product_model_style(
            product.get("property_values"), product.get("sku")
        )
        style_key = _canonical_device_style(style)
        if not selected_style_keys or style_key in selected_style_keys:
            found_style_keys.add(style_key)
    missing_styles = selected_style_keys - found_style_keys
    if missing_styles:
        missing_labels = [
            style for style in included_styles
            if _canonical_device_style(style) in missing_styles
        ]
        raise HTTPException(
            422,
            "Styles absents du Device source : " + ", ".join(missing_labels),
        )

    target_products = [
        product for product in clean.get("products") or []
        if _normalized_variant_name(_device_value(product, new_device)) == new_key
    ]
    source_signatures = sorted(
        repr(_device_combination_signature(item, source_device)) for item in source_products
    )
    target_signatures = sorted(
        repr(_device_combination_signature(item, new_device)) for item in target_products
    )
    if target_products:
        if target_signatures != source_signatures:
            raise HTTPException(
                422,
                f"Le Device {new_device} existe partiellement ou avec des combinaisons différentes",
            )
        return clean, [], {
            "affected": False,
            "already_exists": True,
            "count_added": 0,
            "count_products_before": len(clean["products"]),
            "count_products_after": len(clean["products"]),
            "included_styles": included_styles,
        }

    additions = []
    changes = []
    for source_product in source_products:
        cloned = json.loads(json.dumps(source_product, ensure_ascii=False))
        device_index = _device_property_index(cloned, source_device)
        if device_index is None:
            raise HTTPException(422, "Produit source sans propriété Device")
        device_property = cloned["property_values"][device_index]
        device_property["values"] = [str(new_device).strip()]
        device_property["value_ids"] = []
        _model, style = _product_model_style(
            cloned.get("property_values"), cloned.get("sku")
        )
        style_enabled = (
            not selected_style_keys
            or _canonical_device_style(style) in selected_style_keys
        )
        for offering in cloned.get("offerings") or []:
            offering["is_enabled"] = bool(style_enabled and offering.get("is_enabled", True))
        additions.append(cloned)
        changes.append({
            "source_device": str(source_device).strip(),
            "new_device": str(new_device).strip(),
            "style": style,
            "sku": cloned.get("sku") or "",
            "count_offerings": len(cloned.get("offerings") or []),
            "is_enabled": style_enabled,
        })

    before = len(clean["products"])
    clean["products"].extend(additions)
    return clean, changes, {
        "affected": True,
        "already_exists": False,
        "count_added": len(additions),
        "count_enabled_added": sum(change["is_enabled"] for change in changes),
        "count_disabled_placeholders": sum(not change["is_enabled"] for change in changes),
        "count_products_before": before,
        "count_products_after": len(clean["products"]),
        "included_styles": included_styles,
    }


def _count_inventory_offerings(inventory):
    return sum(len(product.get("offerings") or []) for product in inventory.get("products") or [])


def _audit_rotate_inventory(inventory, shipping_cost, sale_discount_percent, delivered_target):
    """Compte anciens noms, doublons et totaux livrés incorrects."""
    discount = Decimal(str(sale_discount_percent))
    multiplier = (Decimal("100") - discount) / Decimal("100")
    target = Decimal(str(delivered_target)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    groups = {}
    legacy_count = 0
    plain_offerings = 0
    wrong_totals = 0
    for product in inventory.get("products") or []:
        style_index, kind = _rotate_style_property(product)
        if not kind:
            continue
        group = _rotate_product_group(product, style_index)
        groups.setdefault(group, []).append(kind)
        if kind == "strap":
            legacy_count += 1
            continue
        for offering in product.get("offerings") or []:
            plain_offerings += 1
            if shipping_cost is None:
                wrong_totals += 1
                continue
            delivered = (
                (_decimal_price(offering.get("price")) * multiplier).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                + Decimal(str(shipping_cost))
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if delivered != target:
                wrong_totals += 1
    duplicate_count = sum(max(0, kinds.count("plain") - 1) for kinds in groups.values())
    return {
        "count_legacy_remaining": legacy_count,
        "count_plain_rotate_offerings": plain_offerings,
        "count_duplicate_plain": duplicate_count,
        "count_wrong_delivered_total": wrong_totals,
    }


def _assert_attraction_anchor(inventory, multiplier):
    """Le prix d'appel exact SY69JL + No strap ne doit jamais dériver."""
    matches = []
    for product in inventory.get("products") or []:
        model, style = _product_model_style(product.get("property_values") or [], product.get("sku"))
        if (
            _normalized_variant_name(model) == "sy69jl"
            and _normalized_variant_name(style) == "no strap"
        ):
            for offering in product.get("offerings") or []:
                discounted = (_decimal_price(offering.get("price")) * multiplier).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                matches.append(discounted)
    if matches and any(value != Decimal("13.33") for value in matches):
        raise HTTPException(
            422,
            "Protection SY69JL + No strap invalide : le prix remisé doit rester exactement à 13,33 EUR",
        )
    return len(matches)


def _normalize_rotate_inventory(inventory, shipping_cost, sale_discount_percent, delivered_target):
    """Construit l'inventaire complet canonique sans jamais modifier l'entrée source."""
    clean, _changes = _clean_inventory_payload(inventory, Decimal("0"))
    try:
        discount = Decimal(str(sale_discount_percent))
        target = Decimal(str(delivered_target)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(422, "Promotion ou cible livrée invalide") from exc
    if discount < 0 or discount >= 100:
        raise HTTPException(422, "La promotion doit être comprise entre 0 et 99,99 %")
    multiplier = (Decimal("100") - discount) / Decimal("100")
    _assert_attraction_anchor(clean, multiplier)

    indexed = {}
    affected = []
    for index, product in enumerate(clean.get("products") or []):
        style_index, kind = _rotate_style_property(product)
        if kind:
            key = _rotate_product_group(product, style_index)
            indexed.setdefault(key, {}).setdefault(kind, []).append((index, style_index))
            if kind == "strap":
                affected.append(index)
    if not affected:
        return clean, [], {
            "affected": False, "count_renamed": 0, "count_merged": 0,
            "count_removed": 0, "count_enabled_promoted": 0,
        }
    if shipping_cost is None:
        raise HTTPException(422, "Port France inconnu : normalisation impossible")
    discounted_item_target = (target - Decimal(str(shipping_cost))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if discounted_item_target <= 0:
        raise HTTPException(422, "Le port France est supérieur ou égal à la cible livrée")
    catalog_target = _base_price_for_discounted_target(discounted_item_target, multiplier)

    remove_indexes = set()
    changes = []
    counts = {
        "affected": True, "count_renamed": 0, "count_merged": 0,
        "count_removed": 0, "count_enabled_promoted": 0,
    }
    for key, variants in indexed.items():
        straps = variants.get("strap") or []
        plains = variants.get("plain") or []
        if len(straps) > 1 or len(plains) > 1:
            raise HTTPException(422, "Doublon Rotate&Detach ambigu : fusion sans perte impossible")
        if not straps:
            continue
        strap_index, strap_style_index = straps[0]
        strap_product = clean["products"][strap_index]
        if plains:
            plain_index, _plain_style_index = plains[0]
            plain_product = clean["products"][plain_index]
            if (plain_product.get("sku") or "") != (strap_product.get("sku") or ""):
                raise HTTPException(422, "SKU différents entre Rotate&Detach et +Strap")
            if _offering_merge_signature(plain_product) != _offering_merge_signature(strap_product):
                raise HTTPException(422, "Quantité ou profil de préparation différent : fusion bloquée")
            if len(plain_product.get("offerings") or []) != len(strap_product.get("offerings") or []):
                raise HTTPException(422, "Nombre d'offres différent : fusion bloquée")
            for plain_offering, strap_offering in zip(
                plain_product.get("offerings") or [], strap_product.get("offerings") or []
            ):
                promoted = bool(strap_offering.get("is_enabled")) and not bool(plain_offering.get("is_enabled"))
                plain_offering["is_enabled"] = bool(
                    plain_offering.get("is_enabled") or strap_offering.get("is_enabled")
                )
                plain_offering["price"] = float(catalog_target)
                if promoted:
                    counts["count_enabled_promoted"] += 1
            remove_indexes.add(strap_index)
            counts["count_merged"] += 1
            counts["count_removed"] += 1
            action = "fusion"
        else:
            style_property = strap_product["property_values"][strap_style_index]
            style_property["values"] = ["Rotate&Detach"]
            style_property["value_ids"] = []
            for offering in strap_product.get("offerings") or []:
                offering["price"] = float(catalog_target)
            counts["count_renamed"] += 1
            action = "renommage"
        changes.append({
            "group": repr(key),
            "action": action,
            "catalog_price": float(catalog_target),
            "discounted_item_price": float(discounted_item_target),
            "shipping_cost": float(shipping_cost),
            "delivered_total": float(target),
        })
    clean["products"] = [
        product for index, product in enumerate(clean["products"]) if index not in remove_indexes
    ]
    seen_plain = set()
    for product in clean["products"]:
        style_index, kind = _rotate_style_property(product)
        if kind == "strap":
            raise HTTPException(500, "Invariant interne : +Strap encore présent")
        if kind == "plain":
            group = _rotate_product_group(product, style_index)
            if group in seen_plain:
                raise HTTPException(422, "Doublon Rotate&Detach restant après fusion")
            seen_plain.add(group)
    return clean, changes, counts


def normalize_rotate_detach_listing(
    listing_id,
    apply=False,
    sale_discount_percent=None,
    delivered_target=29.99,
    promotion_source=None,
    expected_inventory_sha256=None,
    expected_pricing_context_sha256=None,
):
    """Aperçoit/applique atomiquement la migration +Strap d'un listing."""
    if sale_discount_percent is None or not promotion_source:
        raise HTTPException(422, "Promotion vérifiée et sa source obligatoires")
    shop_id = get_shop_id_for_user()
    listing_response, listing = etsy_request("GET", f"/listings/{listing_id}")
    require_etsy_success(listing_response, listing, "Récupération du listing")
    if listing.get("shop_id") and int(listing["shop_id"]) != int(shop_id):
        raise HTTPException(403, "Ce listing n'appartient pas à la boutique autorisée")
    inventory_response, inventory = etsy_request("GET", f"/listings/{listing_id}/inventory")
    require_etsy_success(inventory_response, inventory, "Récupération de l'inventaire")
    backup_payload, _ = _clean_inventory_payload(inventory, Decimal("0"))
    inventory_sha256 = _inventory_fingerprint(backup_payload)
    if apply and expected_inventory_sha256 != inventory_sha256:
        raise HTTPException(409, "L'inventaire Etsy a changé depuis l'aperçu")

    has_rotate = any(_rotate_style_property(product)[1] for product in backup_payload["products"])
    has_legacy = any(_rotate_style_property(product)[1] == "strap" for product in backup_payload["products"])
    shipping_profile = _get_listing_shipping_profile(listing_id) if has_rotate else None
    shipping_cost, shipping_source, shipping_error = _fr_primary_shipping(shipping_profile, "EUR") \
        if has_rotate else (None, None, None)
    if has_rotate and shipping_error:
        raise HTTPException(422, shipping_error)
    context = {
        "shipping_profile": shipping_profile,
        "sale_discount_percent": str(sale_discount_percent),
        "promotion_source": str(promotion_source),
        "delivered_target": str(delivered_target),
        "operation": "normalize_rotate_detach_v1",
    }
    pricing_context_sha256 = _inventory_fingerprint(context)
    if apply and expected_pricing_context_sha256 != pricing_context_sha256:
        raise HTTPException(409, "Le port, la promotion ou la cible ont changé depuis l'aperçu")
    payload, changes, counts = _normalize_rotate_inventory(
        inventory, shipping_cost, sale_discount_percent, delivered_target
    )
    audit = _audit_rotate_inventory(
        payload, shipping_cost, sale_discount_percent, delivered_target
    )
    result = {
        "success": True,
        "applied": False,
        "verified": False,
        "listing_id": listing_id,
        "title": listing.get("title"),
        "state": listing.get("state"),
        "currency": "EUR",
        "operation": "normalize_rotate_detach",
        "pricing_profile": "rotate_detach_normalization",
        "sale_discount_percent": float(Decimal(str(sale_discount_percent))),
        "promotion_source": promotion_source,
        "delivered_target": float(Decimal(str(delivered_target))),
        "inventory_sha256": inventory_sha256,
        "pricing_context_sha256": pricing_context_sha256,
        "shipping_profile": shipping_profile,
        "shipping_cost": float(shipping_cost) if shipping_cost is not None else None,
        "shipping_source": shipping_source,
        "count_prices": _count_inventory_offerings(backup_payload),
        "count_products_before": len(backup_payload["products"]),
        "count_products_after": len(payload["products"]),
        "changes": changes,
        "backup_payload": backup_payload,
        **counts,
        **audit,
    }
    if not apply or not counts["affected"]:
        return result
    expected_semantic = _semantic_inventory_fingerprint(payload)
    update_response, update_data = etsy_request(
        "PUT", f"/listings/{listing_id}/inventory",
        params={"max_variations_supported": "3"}, json_data=payload,
    )
    require_etsy_success(update_response, update_data, "Normalisation Rotate&Detach")
    _INVENTORY_CACHE.pop(listing_id, None)
    verify_response, verified_inventory = etsy_request("GET", f"/listings/{listing_id}/inventory")
    require_etsy_success(verify_response, verified_inventory, "Vérification de la normalisation")
    try:
        verified_clean, _ = _clean_inventory_payload(verified_inventory, Decimal("0"))
        _assert_attraction_anchor(
            verified_clean,
            (Decimal("100") - Decimal(str(sale_discount_percent))) / Decimal("100"),
        )
        if _semantic_inventory_fingerprint(verified_clean) != expected_semantic:
            raise ValueError("inventaire relu différent")
        if any(_rotate_style_property(product)[1] == "strap" for product in verified_clean["products"]):
            raise ValueError("ancien libellé encore présent")
        verified_audit = _audit_rotate_inventory(
            verified_clean, shipping_cost, sale_discount_percent, delivered_target
        )
        if any(verified_audit[key] for key in (
            "count_legacy_remaining", "count_duplicate_plain", "count_wrong_delivered_total"
        )):
            raise ValueError(f"audit final non conforme : {verified_audit}")
    except Exception as verification_error:
        rollback_response, rollback_data = etsy_request(
            "PUT", f"/listings/{listing_id}/inventory",
            params={"max_variations_supported": "3"}, json_data=backup_payload,
        )
        require_etsy_success(rollback_response, rollback_data, "Restauration automatique")
        rollback_verify_response, rollback_inventory = etsy_request(
            "GET", f"/listings/{listing_id}/inventory"
        )
        require_etsy_success(rollback_verify_response, rollback_inventory, "Vérification de la restauration")
        rollback_clean, _ = _clean_inventory_payload(rollback_inventory, Decimal("0"))
        if _semantic_inventory_fingerprint(rollback_clean) != _semantic_inventory_fingerprint(backup_payload):
            raise HTTPException(502, "ÉCHEC CRITIQUE : normalisation et restauration non vérifiées")
        raise HTTPException(
            502,
            f"Normalisation non vérifiée; inventaire initial restauré ({verification_error})",
        )
    result.update({"applied": True, "verified": True})
    return result


def add_device_option_listing(
    listing_id,
    source_device,
    new_device,
    included_styles=None,
    apply=False,
    expected_inventory_sha256=None,
    expected_operation_sha256=None,
):
    """Preview or atomically add a Device value by cloning a reference value."""
    source_device = str(source_device or "").strip()
    new_device = str(new_device or "").strip()
    included_styles = _parse_device_styles(included_styles)
    if not source_device or not new_device:
        raise HTTPException(422, "Le Device source et le nouveau Device sont obligatoires")

    shop_id = get_shop_id_for_user()
    listing_response, listing = etsy_request("GET", f"/listings/{listing_id}")
    require_etsy_success(listing_response, listing, "Récupération du listing")
    if listing.get("shop_id") and int(listing["shop_id"]) != int(shop_id):
        raise HTTPException(403, "Ce listing n'appartient pas à la boutique autorisée")
    inventory_response, inventory = etsy_request("GET", f"/listings/{listing_id}/inventory")
    require_etsy_success(inventory_response, inventory, "Récupération de l'inventaire")
    backup_payload, _ = _clean_inventory_payload(inventory, Decimal("0"))
    inventory_sha256 = _inventory_fingerprint(backup_payload)
    if apply and expected_inventory_sha256 != inventory_sha256:
        raise HTTPException(409, "L'inventaire Etsy a changé depuis l'aperçu")

    operation_context = {
        "operation": "add_device_option_v1",
        "source_device": source_device,
        "new_device": new_device,
        "included_styles": included_styles,
    }
    operation_sha256 = _inventory_fingerprint(operation_context)
    if apply and expected_operation_sha256 != operation_sha256:
        raise HTTPException(409, "Le Device source ou le nouveau Device a changé depuis l'aperçu")

    payload, changes, counts = _add_device_option_payload(
        inventory, source_device, new_device, included_styles
    )
    result = {
        "success": True,
        "applied": False,
        "verified": False,
        "listing_id": listing_id,
        "title": listing.get("title"),
        "state": listing.get("state"),
        "currency": "EUR",
        "operation": "add_device_option",
        "pricing_profile": "device_option_clone",
        "source_device": source_device,
        "new_device": new_device,
        "included_styles": included_styles,
        "inventory_sha256": inventory_sha256,
        "operation_sha256": operation_sha256,
        "pricing_context_sha256": operation_sha256,
        "count_prices": _count_inventory_offerings(backup_payload),
        "changes": changes,
        "backup_payload": backup_payload,
        **counts,
    }
    if not apply or not counts["affected"]:
        return result

    expected_semantic = _semantic_inventory_fingerprint(payload)
    update_response, update_data = etsy_request(
        "PUT", f"/listings/{listing_id}/inventory",
        params={"max_variations_supported": "3"}, json_data=payload,
    )
    require_etsy_success(update_response, update_data, "Ajout du nouveau Device")
    _INVENTORY_CACHE.pop(listing_id, None)
    verify_response, verified_inventory = etsy_request(
        "GET", f"/listings/{listing_id}/inventory"
    )
    require_etsy_success(verify_response, verified_inventory, "Vérification du nouveau Device")
    try:
        verified_clean, _ = _clean_inventory_payload(verified_inventory, Decimal("0"))
        if _semantic_inventory_fingerprint(verified_clean) != expected_semantic:
            raise ValueError("inventaire relu différent")
        _verified_payload, _verified_changes, verified_counts = _add_device_option_payload(
            verified_inventory, source_device, new_device, included_styles
        )
        if not verified_counts["already_exists"]:
            raise ValueError("le nouveau Device n'est pas complet après relecture")
    except Exception as verification_error:
        rollback_response, rollback_data = etsy_request(
            "PUT", f"/listings/{listing_id}/inventory",
            params={"max_variations_supported": "3"}, json_data=backup_payload,
        )
        require_etsy_success(rollback_response, rollback_data, "Restauration automatique")
        rollback_verify_response, rollback_inventory = etsy_request(
            "GET", f"/listings/{listing_id}/inventory"
        )
        require_etsy_success(
            rollback_verify_response, rollback_inventory, "Vérification de la restauration"
        )
        rollback_clean, _ = _clean_inventory_payload(rollback_inventory, Decimal("0"))
        if _semantic_inventory_fingerprint(rollback_clean) != _semantic_inventory_fingerprint(backup_payload):
            raise HTTPException(502, "ÉCHEC CRITIQUE : ajout et restauration non vérifiés")
        raise HTTPException(
            502,
            f"Ajout non vérifié; inventaire initial restauré ({verification_error})",
        )
    result.update({"applied": True, "verified": True})
    return result


def _ensure_attraction_anchor_payload(inventory, sale_discount_percent=40):
    """Réactive seulement SY69JL + No strap et garantit 13,33 EUR remisé."""
    clean, _changes = _clean_inventory_payload(inventory, Decimal("0"))
    try:
        discount = Decimal(str(sale_discount_percent))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(422, "Promotion invalide") from exc
    if discount < 0 or discount >= 100:
        raise HTTPException(422, "La promotion doit être comprise entre 0 et 99,99 %")
    multiplier = (Decimal("100") - discount) / Decimal("100")
    catalog_price = _base_price_for_discounted_target(
        Decimal("13.33"), multiplier, prefer_lowest=True
    )
    changes = []
    matches = 0
    for product_index, product in enumerate(clean.get("products") or []):
        model, style = _product_model_style(
            product.get("property_values") or [], product.get("sku")
        )
        if (
            _normalized_variant_name(model) != "sy69jl"
            or _normalized_variant_name(style) != "no strap"
        ):
            continue
        for offering_index, offering in enumerate(product.get("offerings") or []):
            matches += 1
            old_price = _decimal_price(offering.get("price")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            was_enabled = bool(offering.get("is_enabled", True))
            offering["price"] = float(catalog_price)
            offering["is_enabled"] = True
            changes.append({
                "product_index": product_index,
                "offering_index": offering_index,
                "sku": product.get("sku") or "",
                "old_price": float(old_price),
                "new_price": float(catalog_price),
                "was_enabled": was_enabled,
                "is_enabled": True,
                "discounted_price": 13.33,
                "changed": old_price != catalog_price or not was_enabled,
            })
    return clean, changes, {
        "anchor_found": matches > 0,
        "anchor_count": matches,
        "count_changed": sum(change["changed"] for change in changes),
        "count_reenabled": sum(not change["was_enabled"] for change in changes),
    }


def ensure_attraction_anchor_listing(
    listing_id,
    apply=False,
    sale_discount_percent=None,
    promotion_source=None,
    expected_inventory_sha256=None,
    expected_pricing_context_sha256=None,
):
    """Aperçoit/applique la disponibilité du prix d'appel sans autre changement."""
    if sale_discount_percent is None or not promotion_source:
        raise HTTPException(422, "Promotion vérifiée et sa source obligatoires")
    shop_id = get_shop_id_for_user()
    listing_response, listing = etsy_request("GET", f"/listings/{listing_id}")
    require_etsy_success(listing_response, listing, "Récupération du listing")
    if listing.get("shop_id") and int(listing["shop_id"]) != int(shop_id):
        raise HTTPException(403, "Ce listing n'appartient pas à la boutique autorisée")
    inventory_response, inventory = etsy_request("GET", f"/listings/{listing_id}/inventory")
    require_etsy_success(inventory_response, inventory, "Récupération de l'inventaire")
    backup_payload, _ = _clean_inventory_payload(inventory, Decimal("0"))
    inventory_sha256 = _inventory_fingerprint(backup_payload)
    if apply and expected_inventory_sha256 != inventory_sha256:
        raise HTTPException(409, "L'inventaire Etsy a changé depuis l'aperçu")
    context = {
        "sale_discount_percent": str(sale_discount_percent),
        "promotion_source": str(promotion_source),
        "model": "SY69JL",
        "style": "No strap",
        "discounted_price": "13.33",
        "operation": "ensure_attraction_anchor_v1",
    }
    pricing_context_sha256 = _inventory_fingerprint(context)
    if apply and expected_pricing_context_sha256 != pricing_context_sha256:
        raise HTTPException(409, "La promotion ou la règle d'attraction a changé depuis l'aperçu")
    payload, changes, counts = _ensure_attraction_anchor_payload(
        inventory, sale_discount_percent
    )
    result = {
        "success": True,
        "applied": False,
        "verified": False,
        "listing_id": listing_id,
        "title": listing.get("title"),
        "state": listing.get("state"),
        "currency": "EUR",
        "operation": "ensure_attraction_anchor",
        "pricing_profile": "attraction_anchor",
        "sale_discount_percent": float(Decimal(str(sale_discount_percent))),
        "promotion_source": promotion_source,
        "inventory_sha256": inventory_sha256,
        "pricing_context_sha256": pricing_context_sha256,
        "shipping_profile": None,
        "count_prices": _count_inventory_offerings(backup_payload),
        "changes": changes,
        "backup_payload": backup_payload,
        **counts,
    }
    if not apply or not counts["count_changed"]:
        return result
    expected_semantic = _semantic_inventory_fingerprint(payload)
    update_response, update_data = etsy_request(
        "PUT", f"/listings/{listing_id}/inventory",
        params={"max_variations_supported": "3"}, json_data=payload,
    )
    require_etsy_success(update_response, update_data, "Activation du prix d'attraction")
    _INVENTORY_CACHE.pop(listing_id, None)
    verify_response, verified_inventory = etsy_request(
        "GET", f"/listings/{listing_id}/inventory"
    )
    require_etsy_success(verify_response, verified_inventory, "Vérification du prix d'attraction")
    try:
        verified_clean, verified_changes, verified_counts = _ensure_attraction_anchor_payload(
            verified_inventory, sale_discount_percent
        )
        if _semantic_inventory_fingerprint(verified_clean) != expected_semantic:
            raise ValueError("inventaire relu différent")
        if not verified_counts["anchor_found"] or verified_counts["count_changed"]:
            raise ValueError("prix d'attraction absent, désactivé ou incorrect")
        if any(not change["is_enabled"] or change["discounted_price"] != 13.33 for change in verified_changes):
            raise ValueError("protection du prix d'attraction non vérifiée")
    except Exception as verification_error:
        rollback_response, rollback_data = etsy_request(
            "PUT", f"/listings/{listing_id}/inventory",
            params={"max_variations_supported": "3"}, json_data=backup_payload,
        )
        require_etsy_success(rollback_response, rollback_data, "Restauration automatique")
        rollback_verify_response, rollback_inventory = etsy_request(
            "GET", f"/listings/{listing_id}/inventory"
        )
        require_etsy_success(rollback_verify_response, rollback_inventory, "Vérification de la restauration")
        rollback_clean, _ = _clean_inventory_payload(rollback_inventory, Decimal("0"))
        if _semantic_inventory_fingerprint(rollback_clean) != _semantic_inventory_fingerprint(backup_payload):
            raise HTTPException(502, "ÉCHEC CRITIQUE : activation et restauration non vérifiées")
        raise HTTPException(
            502,
            f"Activation non vérifiée; inventaire initial restauré ({verification_error})",
        )
    result.update({"applied": True, "verified": True})
    return result


def listing_price_adjustment(
    listing_id,
    amount,
    apply=False,
    no_strap_policy="full",
    expected_inventory_sha256=None,
    pricing_profile="fixed",
    sale_discount_percent=None,
    delivered_targets_json=None,
    discounted_baselines_json=None,
    expected_pricing_context_sha256=None,
    promotion_source=None,
):
    """Prévisualise ou applique un montant fixe à chaque offering d'un listing."""
    try:
        adjustment = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(422, "Montant invalide") from exc
    if pricing_profile == "delivered_targets" and sale_discount_percent is None:
        raise HTTPException(422, "Le taux de promotion vérifié est obligatoire")
    if sale_discount_percent is None:
        sale_discount_percent = 40
    if pricing_profile == "fixed" and (adjustment == 0 or abs(adjustment) > Decimal("1000")):
        raise HTTPException(422, "Le montant doit être non nul et compris entre -1000 et 1000")
    if pricing_profile not in {"fixed", "kindle_sale_targets", "delivered_targets"}:
        raise HTTPException(422, "Profil de prix invalide")
    if pricing_profile == "delivered_targets" and not promotion_source:
        raise HTTPException(422, "La source du taux de promotion vérifié est obligatoire")
    if no_strap_policy not in {"full", "exclude", "half"}:
        raise HTTPException(422, "Politique No strap invalide : full, exclude ou half")

    shop_id = get_shop_id_for_user()
    listing_response, listing = etsy_request("GET", f"/listings/{listing_id}")
    require_etsy_success(listing_response, listing, "Récupération du listing")
    if listing.get("shop_id") and int(listing["shop_id"]) != int(shop_id):
        raise HTTPException(403, "Ce listing n'appartient pas à la boutique autorisée")

    inventory_response, inventory = etsy_request("GET", f"/listings/{listing_id}/inventory")
    require_etsy_success(inventory_response, inventory, "Récupération de l'inventaire")
    currency = next(
        (
            offering.get("price", {}).get("currency_code")
            for product in inventory.get("products") or []
            for offering in product.get("offerings") or []
            if isinstance(offering.get("price"), dict)
            and offering.get("price", {}).get("currency_code")
        ),
        None,
    )
    delivered_context = None
    pricing_context_sha256 = None
    shipping_profile = None
    if pricing_profile == "delivered_targets":
        delivered_config = _parse_delivered_targets(delivered_targets_json)
        if delivered_config["market"] != "FR" or delivered_config["currency"] != "EUR":
            raise HTTPException(422, "Ce mode est limité au marché FR en EUR")
        if delivered_config["quantity"] != 1:
            raise HTTPException(422, "Ce mode exige une quantité de référence égale à 1")
        if currency and str(currency).upper() != delivered_config["currency"]:
            raise HTTPException(422, f"Devise du listing incompatible : {currency}")
        baselines = _parse_discounted_baselines(discounted_baselines_json)
        shipping_profile = _get_listing_shipping_profile(listing_id)
        shipping_cost, shipping_source, shipping_error = _fr_primary_shipping(
            shipping_profile, delivered_config["currency"]
        )
        context_payload = {
            "shipping_profile": shipping_profile,
            "promotion_percent": str(sale_discount_percent),
            "promotion_source": str(promotion_source),
            "targets": json.loads(delivered_targets_json),
            "baselines": {key: str(value) for key, value in sorted(baselines.items())},
        }
        pricing_context_sha256 = _inventory_fingerprint(context_payload)
        if apply and expected_pricing_context_sha256 != pricing_context_sha256:
            raise HTTPException(
                409,
                "Le port, la promotion, les cibles ou la référence No strap ont changé depuis l’aperçu",
            )
        delivered_context = {
            "config": delivered_config,
            "shipping_cost": shipping_cost,
            "shipping_source": shipping_source,
            "shipping_error": shipping_error,
            "baselines": baselines,
            "promotion_source": promotion_source,
        }
    backup_payload, backup_changes = _clean_inventory_payload(inventory, Decimal("0"))
    inventory_sha256 = _inventory_fingerprint(backup_payload)
    if pricing_profile == "delivered_targets" and apply and not expected_inventory_sha256:
        raise HTTPException(422, "L’empreinte d’inventaire de l’aperçu est obligatoire")
    if apply and expected_inventory_sha256 and expected_inventory_sha256 != inventory_sha256:
        raise HTTPException(
            409,
            "L’inventaire Etsy a changé depuis l’aperçu; aucune modification n’a été appliquée",
        )
    payload, changes = _clean_inventory_payload(
        inventory,
        adjustment,
        no_strap_policy,
        pricing_profile,
        sale_discount_percent,
        delivered_context,
    )
    result = {
        "success": True,
        "applied": False,
        "listing_id": listing_id,
        "title": listing.get("title"),
        "state": listing.get("state"),
        "currency": currency,
        "adjustment": float(adjustment),
        "no_strap_policy": no_strap_policy,
        "pricing_profile": pricing_profile,
        "sale_discount_percent": float(Decimal(str(sale_discount_percent))),
        "count_prices": len(changes),
        "count_changed": sum(change["old_price"] != change["new_price"] for change in changes),
        "count_no_strap": sum(change["is_no_strap"] for change in changes),
        "count_unmatched": sum(not change["matched"] for change in changes),
        "count_review": sum(change.get("status") == "à vérifier" for change in changes),
        "count_above_target": sum(
            change.get("status") == "déjà au-dessus de la cible" for change in changes
        ),
        "inventory_sha256": inventory_sha256,
        "pricing_context_sha256": pricing_context_sha256,
        "shipping_profile": shipping_profile,
        "count_enabled": sum(1 for change in changes if change["enabled"]),
        "changes": changes,
        "backup_payload": backup_payload,
    }
    if not apply:
        return result
    if pricing_profile == "kindle_sale_targets" and result["count_unmatched"]:
        raise HTTPException(
            422,
            "Certaines variantes ne correspondent à aucune règle; aucune modification appliquée",
        )

    update_response, update_data = etsy_request(
        "PUT",
        f"/listings/{listing_id}/inventory",
        params={"max_variations_supported": "3"},
        json_data=payload,
    )
    require_etsy_success(update_response, update_data, "Mise à jour des prix")
    _INVENTORY_CACHE.pop(listing_id, None)
    verify_response, verified_inventory = etsy_request("GET", f"/listings/{listing_id}/inventory")
    require_etsy_success(verify_response, verified_inventory, "Vérification des nouveaux prix")
    _, verified_changes = _clean_inventory_payload(verified_inventory, Decimal("0"))
    actual_prices = [change["old_price"] for change in verified_changes]
    expected_prices = [change["new_price"] for change in changes]
    if actual_prices != expected_prices:
        rollback_response, rollback_data = etsy_request(
            "PUT",
            f"/listings/{listing_id}/inventory",
            params={"max_variations_supported": "3"},
            json_data=backup_payload,
        )
        require_etsy_success(
            rollback_response,
            rollback_data,
            "Restauration automatique après échec de vérification",
        )
        rollback_verify_response, rollback_inventory = etsy_request(
            "GET", f"/listings/{listing_id}/inventory"
        )
        require_etsy_success(
            rollback_verify_response,
            rollback_inventory,
            "Vérification de la restauration automatique",
        )
        _, rollback_changes = _clean_inventory_payload(rollback_inventory, Decimal("0"))
        if [change["old_price"] for change in rollback_changes] != [
            change["old_price"] for change in backup_changes
        ]:
            raise HTTPException(502, "ÉCHEC CRITIQUE : mise à jour et restauration non vérifiées")
        raise HTTPException(
            502,
            "La vérification a échoué; les prix d’origine ont été restaurés et vérifiés",
        )
    result.update({"applied": True, "verified": True})
    return result


def listing_price_catalog():
    """Liste les listings actifs et sauvegarde aussi leurs profils de livraison."""
    shop_id = get_shop_id_for_user()
    listings = []
    offset = 0
    page_size = 100
    while True:
        response, data = etsy_request(
            "GET",
            f"/shops/{shop_id}/listings",
            params={"state": "active", "limit": page_size, "offset": offset},
        )
        require_etsy_success(response, data, "Récupération des listings actifs")
        results = data.get("results") or []
        listings.extend({
            "listing_id": item.get("listing_id"),
            "title": item.get("title"),
            "state": item.get("state"),
        } for item in results if item.get("listing_id") is not None)
        if len(results) < page_size:
            break
        offset += page_size
    shipping_by_listing = {}
    listing_ids = [item["listing_id"] for item in listings]
    for start in range(0, len(listing_ids), 100):
        batch = listing_ids[start:start + 100]
        response, data = etsy_request(
            "GET",
            "/listings/batch/shipping",
            params={"listing_ids": ",".join(str(item) for item in batch)},
        )
        require_etsy_success(response, data, "Récupération des profils de livraison")
        for item in data.get("results") or []:
            if item.get("listing_id") is not None:
                shipping_by_listing[int(item["listing_id"])] = item.get("shipping_profile")
    for item in listings:
        item["shipping_profile"] = shipping_by_listing.get(int(item["listing_id"]))
    return {"success": True, "count": len(listings), "listings": listings}


def restore_listing_inventory(listing_id, backup_payload):
    """Restaure un inventaire sauvegardé puis vérifie chaque prix relu sur Etsy."""
    if not isinstance(backup_payload, dict):
        raise HTTPException(422, "Sauvegarde d’inventaire invalide")
    shop_id = get_shop_id_for_user()
    listing_response, listing = etsy_request("GET", f"/listings/{listing_id}")
    require_etsy_success(listing_response, listing, "Récupération du listing")
    if listing.get("shop_id") and int(listing["shop_id"]) != int(shop_id):
        raise HTTPException(403, "Ce listing n'appartient pas à la boutique autorisée")

    clean_payload, expected_changes = _clean_inventory_payload(
        backup_payload, Decimal("0")
    )
    update_response, update_data = etsy_request(
        "PUT",
        f"/listings/{listing_id}/inventory",
        params={"max_variations_supported": "3"},
        json_data=clean_payload,
    )
    require_etsy_success(update_response, update_data, "Restauration de l’inventaire")
    _INVENTORY_CACHE.pop(listing_id, None)
    verify_response, verified_inventory = etsy_request(
        "GET", f"/listings/{listing_id}/inventory"
    )
    require_etsy_success(verify_response, verified_inventory, "Vérification de la restauration")
    verified_payload, verified_changes = _clean_inventory_payload(verified_inventory, Decimal("0"))
    if (
        len(verified_changes) != len(expected_changes)
        or _semantic_inventory_fingerprint(verified_payload)
        != _semantic_inventory_fingerprint(clean_payload)
    ):
        raise HTTPException(502, "La restauration Etsy n’a pas pu être vérifiée")
    return {
        "success": True,
        "restored": True,
        "verified": True,
        "listing_id": listing_id,
        "count_prices": len(expected_changes),
        "inventory_sha256": _inventory_fingerprint(clean_payload),
    }


def _publish_sku(prefix, index):
    return f"{prefix[:3]}{chr(65 + (index // 26) % 26)}{chr(65 + index % 26)}"


def _publish_inventory_payload(inventory, quantity, sku_prefix):
    """Conserve options/prix/états et ne change que quantité et SKU."""
    sku_properties = {int(value) for value in inventory.get("sku_on_property") or []}
    sku_by_key = {}
    products = []
    for source_product in inventory.get("products") or []:
        key_parts = []
        if sku_properties:
            for prop in source_product.get("property_values") or []:
                if int(prop.get("property_id") or 0) in sku_properties:
                    key_parts.append((
                        int(prop.get("property_id") or 0),
                        tuple(int(value) for value in prop.get("value_ids") or []),
                        tuple(str(value) for value in prop.get("values") or []),
                    ))
        key = tuple(key_parts) if key_parts else ("listing",)
        if key not in sku_by_key:
            sku_by_key[key] = _publish_sku(sku_prefix, len(sku_by_key))
        product = {
            "sku": sku_by_key[key],
            "property_values": [
                {
                    field: prop[field]
                    for field in ("property_id", "property_name", "scale_id", "value_ids", "values")
                    if prop.get(field) is not None
                }
                for prop in source_product.get("property_values") or []
            ],
            "offerings": [],
        }
        for source_offering in source_product.get("offerings") or []:
            price = source_offering.get("price") or {}
            divisor = price.get("divisor") or 100
            product["offerings"].append({
                "price": (price.get("amount") or 0) / divisor,
                "quantity": quantity,
                "is_enabled": bool(source_offering.get("is_enabled")),
                "readiness_state_id": source_offering.get("readiness_state_id"),
            })
        products.append(product)
    payload = {"products": products}
    for field in (
        "price_on_property", "quantity_on_property", "sku_on_property",
        "readiness_state_on_property",
    ):
        payload[field] = inventory.get(field) or []
    return payload


def _normalized_publish_text(value):
    """Normalise uniquement les transformations de transport sans masquer un changement de contenu."""
    text = unicodedata.normalize("NFC", html.unescape(str(value or "")))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _publish_draft_mismatches(verified, expected_title, expected_description, uploaded_ids):
    ordered_images = sorted(
        verified.get("images") or [], key=lambda item: int(item.get("rank") or 0)
    )
    actual_front_ids = [
        int(item.get("listing_image_id") or 0)
        for item in ordered_images[:len(uploaded_ids)]
    ]
    mismatches = []
    if verified.get("state") != "draft":
        mismatches.append(f"état={verified.get('state') or 'absent'}")
    if _normalized_publish_text(verified.get("title")) != _normalized_publish_text(expected_title):
        mismatches.append("titre")
    if _normalized_publish_text(verified.get("description")) != _normalized_publish_text(expected_description):
        mismatches.append("description")
    if actual_front_ids != uploaded_ids:
        mismatches.append(
            f"ordre_images attendu={uploaded_ids} reçu={actual_front_ids}"
        )
    return mismatches


def _first_inventory_offering(inventory):
    for product in inventory.get("products") or []:
        for offering in product.get("offerings") or []:
            if offering.get("is_enabled"):
                return offering
    for product in inventory.get("products") or []:
        offerings = product.get("offerings") or []
        if offerings:
            return offerings[0]
    return {}


def _draft_clone_payload(listing, inventory, title, description):
    offering = _first_inventory_offering(inventory)
    money = offering.get("price") or listing.get("price") or {}
    divisor = int(money.get("divisor") or 100)
    payload = {
        "quantity": max(1, int(offering.get("quantity") or listing.get("quantity") or 1)),
        "title": title,
        "description": description,
        "price": (int(money.get("amount") or 0) / divisor),
        "who_made": listing.get("who_made") or "i_did",
        "when_made": listing.get("when_made") or "made_to_order",
        "taxonomy_id": int(listing.get("taxonomy_id") or 0),
        "is_supply": "true" if listing.get("is_supply") else "false",
        "is_customizable": "true" if listing.get("is_customizable") else "false",
        "should_auto_renew": "true" if listing.get("should_auto_renew", True) else "false",
        "is_taxable": "true" if listing.get("is_taxable", True) else "false",
        "type": listing.get("listing_type") or "physical",
    }
    readiness = offering.get("readiness_state_id") or listing.get("readiness_state_id")
    if readiness:
        payload["readiness_state_id"] = int(readiness)
    scalar_fields = (
        "shipping_profile_id", "return_policy_id", "shop_section_id",
        "item_weight", "item_weight_unit", "item_length", "item_width", "item_height",
        "item_dimensions_unit", "processing_min", "processing_max", "language",
    )
    for field in scalar_fields:
        value = listing.get(field)
        if value not in (None, "", 0, 0.0):
            payload[field] = value
    for field in ("tags", "materials", "style", "production_partner_ids"):
        values = listing.get(field) or []
        if values:
            payload[field] = ",".join(str(value) for value in values)
    if not payload["taxonomy_id"] or payload["price"] <= 0:
        raise HTTPException(422, "Le template ne fournit pas la taxonomie ou le prix requis pour sa copie")
    return payload


def _personalization_copy_payload(personalization):
    copied = []
    for source in personalization.get("personalization_questions") or []:
        question = {
            field: source[field]
            for field in (
                "question_type", "question_text", "instructions", "required",
                "max_allowed_characters", "max_allowed_files",
            )
            if source.get(field) is not None
        }
        if source.get("options"):
            question["options"] = [
                {"label": option.get("label")}
                for option in source["options"] if option.get("label")
            ]
        copied.append(question)
    return {"personalization_questions": copied}


def _download_template_image(image):
    url = image.get("url_fullxfull") or image.get("url_570xN")
    parsed = urlparse(str(url or ""))
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith("etsystatic.com"):
        raise HTTPException(502, "Etsy n'a pas fourni une URL d'image de template sûre")
    try:
        response = ETSY_SESSION.get(url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(502, f"Téléchargement d'une image du template impossible: {exc}") from exc
    if not response.content or len(response.content) > 20 * 1024 * 1024:
        raise HTTPException(502, "Une image du template est vide ou dépasse 20 Mo")
    content_type = response.headers.get("Content-Type") or "image/jpeg"
    return (f"template-{image.get('listing_image_id') or 'image'}.jpg", content_type, response.content)


def _copy_listing_properties(shop_id, source_properties, inventory, target_listing_id):
    variation_ids = {
        int(prop.get("property_id") or 0)
        for product in inventory.get("products") or []
        for prop in product.get("property_values") or []
    }
    properties = source_properties.get("results") if isinstance(source_properties, dict) else source_properties
    for prop in properties or []:
        property_id = int(prop.get("property_id") or 0)
        if not property_id or property_id in variation_ids:
            continue
        payload = {}
        if prop.get("value_ids"):
            payload["value_ids"] = ",".join(str(value) for value in prop["value_ids"])
        if prop.get("values"):
            payload["values"] = ",".join(str(value) for value in prop["values"])
        if prop.get("scale_id"):
            payload["scale_id"] = prop["scale_id"]
        if not payload:
            continue
        response, data = etsy_request(
            "PUT",
            f"/shops/{shop_id}/listings/{target_listing_id}/properties/{property_id}",
            data=payload,
        )
        require_etsy_success(response, data, f"Copie de l'attribut {property_id}")


def _upload_listing_image(shop_id, listing_id, filename, content_type, blob):
    response, data = etsy_request(
        "POST", f"/shops/{shop_id}/listings/{listing_id}/images",
        data={"rank": "1", "overwrite": "false"},
        files={"image": (filename, blob, content_type)},
    )
    require_etsy_success(response, data, "Ajout d'une image")
    image_id = int(data.get("listing_image_id") or 0)
    if not image_id:
        raise HTTPException(502, "Etsy n'a pas confirmé une image")
    return image_id


def _force_listing_image_order(shop_id, listing_id, desired_ids):
    # updateListing accepte image_ids dans l'ordre d'affichage voulu. Cette
    # opération atomique évite de détacher la dernière image, ce qu'Etsy refuse.
    ordered_ids = [int(image_id) for image_id in desired_ids]
    if not ordered_ids:
        raise HTTPException(422, "Au moins une image est requise pour ordonner le listing")
    response, data = etsy_request(
        "PATCH", f"/shops/{shop_id}/listings/{listing_id}",
        data={"image_ids": ",".join(str(image_id) for image_id in ordered_ids)},
    )
    require_etsy_success(response, data, "Réorganisation des images")
    return ordered_ids


def _validate_publish_inputs(title, description, quantity, sku_prefix, image_sha256s):
    title = str(title or "").strip()
    description = str(description or "").strip()
    sku_prefix = str(sku_prefix or "").strip().upper()
    if not title or len(title) > 140:
        raise HTTPException(422, "Le titre doit contenir entre 1 et 140 caractères")
    if not description:
        raise HTTPException(422, "La description est obligatoire")
    if not 50 <= int(quantity) <= 100:
        raise HTTPException(422, "La quantité doit être comprise entre 50 et 100")
    if not re.fullmatch(r"[A-Z]{3}", sku_prefix):
        raise HTTPException(422, "Le préfixe SKU doit contenir exactement 3 lettres majuscules")
    if not isinstance(image_sha256s, list) or not 1 <= len(image_sha256s) <= 13:
        raise HTTPException(422, "Entre 1 et 13 images finales sont requises")
    if any(not re.fullmatch(r"[0-9a-f]{64}", str(value or "")) for value in image_sha256s):
        raise HTTPException(422, "Empreinte d'image invalide")
    return title, description, int(quantity), sku_prefix


def _publish_context(listing_id, title, description, quantity, sku_prefix, image_sha256s):
    title, description, quantity, sku_prefix = _validate_publish_inputs(
        title, description, quantity, sku_prefix, image_sha256s
    )
    shop_id = get_shop_id_for_user()
    listing_response, listing = etsy_request(
        "GET", f"/listings/{listing_id}", params={"includes": "Images"}
    )
    require_etsy_success(listing_response, listing, "Récupération du draft")
    if int(listing.get("shop_id") or 0) != int(shop_id):
        raise HTTPException(403, "Ce draft n'appartient pas à la boutique autorisée")
    if listing.get("state") != "draft":
        raise HTTPException(409, "Le listing ciblé n'est plus un draft")
    existing_images = listing.get("images") or []
    if len(existing_images) + len(image_sha256s) > 20:
        raise HTTPException(422, "Le total dépasserait la limite de 20 images Etsy")
    inventory_response, inventory = etsy_request("GET", f"/listings/{listing_id}/inventory")
    require_etsy_success(inventory_response, inventory, "Récupération de l'inventaire")
    if not inventory.get("products"):
        raise HTTPException(422, "L'inventaire du draft est vide")
    personalization_response, personalization = etsy_request(
        "GET", f"/listings/{listing_id}/personalization"
    )
    require_etsy_success(personalization_response, personalization, "Récupération des personnalisations")
    properties_response, properties = etsy_request(
        "GET", f"/shops/{shop_id}/listings/{listing_id}/properties"
    )
    require_etsy_success(properties_response, properties, "Récupération des attributs")
    backup_inventory, _ = _clean_inventory_payload(inventory, Decimal("0"))
    desired_inventory = _publish_inventory_payload(inventory, quantity, sku_prefix)
    context = {
        "listing_id": int(listing_id),
        "shop_id": int(shop_id),
        "draft": {
            "state": listing.get("state"),
            "title": listing.get("title"),
            "description": listing.get("description"),
            "featured_rank": listing.get("featured_rank"),
            "images": [
                {"listing_image_id": image.get("listing_image_id"), "rank": image.get("rank")}
                for image in existing_images
            ],
        },
        "inventory": backup_inventory,
        "personalization": personalization,
        "properties": properties,
        "requested": {
            "title": title,
            "description": description,
            "quantity": quantity,
            "sku_prefix": sku_prefix,
            "image_sha256s": image_sha256s,
        },
    }
    return {
        "shop_id": int(shop_id),
        "listing": listing,
        "inventory": inventory,
        "backup_inventory": backup_inventory,
        "desired_inventory": desired_inventory,
        "existing_images": existing_images,
        "personalization": personalization,
        "properties": properties,
        "plan_sha256": _inventory_fingerprint(context),
        "title": title,
        "description": description,
        "quantity": quantity,
        "sku_prefix": sku_prefix,
    }


def preview_listing_publish(listing_id, payload):
    context = _publish_context(
        listing_id,
        payload.get("title"), payload.get("description"), payload.get("quantity"),
        payload.get("sku_prefix"), payload.get("image_sha256s"),
    )
    return {
        "success": True,
        "applied": False,
        "listing_id": int(listing_id),
        "shop_id": context["shop_id"],
        "plan_sha256": context["plan_sha256"],
        "existing_image_count": len(context["existing_images"]),
        "new_image_count": len(payload.get("image_sha256s") or []),
        "variant_count": len(context["inventory"].get("products") or []),
        # Etsy renvoie souvent featured_rank=0 sur un draft même lorsque le
        # commutateur est actif dans l'éditeur. Le backend préserve ce réglage
        # en ne l'envoyant jamais dans le PATCH, mais ne prétend pas le deviner.
        "featured": int(context["listing"].get("featured_rank") or 0) > 0,
        "state": "draft",
        "workflow": "clone_template_then_publish_copy",
        "template_preserved": True,
        "preserved": [
            "category", "variations", "prices", "custom_options", "tags",
            "attributes", "shipping", "processing", "existing_images",
        ],
    }


def apply_listing_publish(
    listing_id, title, description, quantity, sku_prefix, image_sha256s,
    expected_plan_sha256, confirmation, images,
):
    if confirmation != "PUBLISH":
        raise HTTPException(422, "Confirmation PUBLISH obligatoire")
    try:
        hashes = json.loads(image_sha256s)
    except (TypeError, json.JSONDecodeError):
        raise HTTPException(422, "Liste d'empreintes d'images invalide") from None
    if len(images) != len(hashes):
        raise HTTPException(422, "Le nombre de fichiers ne correspond pas au plan")
    image_blobs = []
    for upload, expected_hash in zip(images, hashes):
        blob = upload.file.read()
        if not blob or len(blob) > 20 * 1024 * 1024:
            raise HTTPException(422, "Une image est vide ou dépasse 20 Mo")
        actual_hash = hashlib.sha256(blob).hexdigest()
        if not secrets.compare_digest(actual_hash, expected_hash):
            raise HTTPException(409, "Une image a changé depuis l'aperçu")
        image_blobs.append((upload.filename or "mockup.png", upload.content_type or "image/png", blob))

    context = _publish_context(
        listing_id, title, description, quantity, sku_prefix, hashes
    )
    if not expected_plan_sha256 or not secrets.compare_digest(
        expected_plan_sha256, context["plan_sha256"]
    ):
        raise HTTPException(409, "Le draft ou l'inventaire a changé depuis l'aperçu")

    shop_id = context["shop_id"]
    template_images = sorted(
        context["existing_images"], key=lambda item: int(item.get("rank") or 0)
    )
    template_image_blobs = [_download_template_image(image) for image in template_images]
    clone_listing_id = None
    try:
        response, data = etsy_request(
            "POST", f"/shops/{shop_id}/listings",
            data=_draft_clone_payload(
                context["listing"], context["inventory"],
                context["title"], context["description"],
            ),
        )
        require_etsy_success(response, data, "Création de la copie du template")
        clone_listing_id = int(data.get("listing_id") or 0)
        if not clone_listing_id or clone_listing_id == int(listing_id):
            raise HTTPException(502, "Etsy n'a pas confirmé un nouvel identifiant pour la copie")

        response, data = etsy_request(
            "PUT", f"/listings/{clone_listing_id}/inventory",
            params={"max_variations_supported": "3"},
            json_data=context["desired_inventory"],
        )
        require_etsy_success(response, data, "Copie des variantes, prix, quantités et SKU")
        _copy_listing_properties(
            shop_id, context["properties"], context["inventory"], clone_listing_id
        )
        personalization_payload = _personalization_copy_payload(context["personalization"])
        if personalization_payload["personalization_questions"]:
            response, data = etsy_request(
                "POST", f"/shops/{shop_id}/listings/{clone_listing_id}/personalization",
                params={"supports_multiple_personalization_questions": "true"},
                json_data=personalization_payload,
            )
            require_etsy_success(response, data, "Copie des options personnalisées")

        copied_template_ids = [
            _upload_listing_image(shop_id, clone_listing_id, filename, content_type, blob)
            for filename, content_type, blob in template_image_blobs
        ]
        new_image_ids = [
            _upload_listing_image(shop_id, clone_listing_id, filename, content_type, blob)
            for filename, content_type, blob in image_blobs
        ]
        desired_image_ids = new_image_ids + copied_template_ids
        _force_listing_image_order(shop_id, clone_listing_id, desired_image_ids)

        mismatches = []
        for attempt in range(4):
            if attempt:
                time.sleep(attempt)
            verify_response, verified = etsy_request(
                "GET", f"/listings/{clone_listing_id}", params={"includes": "Images"}
            )
            require_etsy_success(verify_response, verified, "Vérification du draft")
            mismatches = _publish_draft_mismatches(
                verified, context["title"], context["description"], desired_image_ids
            )
            if not mismatches:
                break
        if mismatches:
            raise HTTPException(
                502,
                "Le contrôle final du draft a échoué après 4 vérifications : "
                + "; ".join(mismatches),
            )

        response, data = etsy_request(
            "PATCH", f"/shops/{shop_id}/listings/{clone_listing_id}", data={"state": "active"}
        )
        require_etsy_success(response, data, "Publication du listing")
        return {
            "success": True,
            "applied": True,
            "verified": True,
            "listing_id": clone_listing_id,
            "template_listing_id": int(listing_id),
            "template_preserved": True,
            "listing_url": data.get("url") or f"https://www.etsy.com/listing/{clone_listing_id}",
            "uploaded_image_ids": new_image_ids,
        }
    except Exception:
        if clone_listing_id:
            try:
                etsy_request("DELETE", f"/listings/{clone_listing_id}")
            except Exception:
                pass
        raise


def receipt_to_rows(receipt, include_thumbnails=True, now=None):
    """Return the stable superset consumed by every Orderify client."""
    now = now or time.time()
    created_ts = receipt.get("created_timestamp")
    days_since_order = round((now - created_ts) / 86400, 1) if created_ts else None
    rows = []
    for transaction in receipt.get("transactions", []):
        listing_id = transaction.get("listing_id")
        transaction_sku = str(transaction.get("sku") or "").strip()
        inventory_sku = None
        if not transaction_sku and listing_id:
            inventory_sku = get_listing_inventory_sku(
                listing_id,
                transaction.get("variations", []),
            )
        expected_ship_ts = transaction.get("expected_ship_date")
        days_until_deadline = round((expected_ship_ts - now) / 86400, 1) if expected_ship_ts else None
        variations = " | ".join(
            f"{variation.get('formatted_name')}: {variation.get('formatted_value')}"
            for variation in transaction.get("variations", [])
        )
        rows.append({
            "receipt_id": receipt.get("receipt_id"),
            "transaction_id": transaction.get("transaction_id"),
            "listing_id": listing_id,
            "buyer_name": receipt.get("name"),
            "buyer_email": receipt.get("buyer_email"),
            "buyer_phone": (
                receipt.get("buyer_phone")
                or receipt.get("recipient_phone")
                or receipt.get("phone")
            ),
            "formatted_address": receipt.get("formatted_address"),
            "address_line1": receipt.get("first_line"),
            "address_line2": receipt.get("second_line"),
            "city": receipt.get("city"),
            "state": receipt.get("state"),
            "zip": receipt.get("zip"),
            "country": receipt.get("country_iso"),
            "title": transaction.get("title"),
            "quantity": transaction.get("quantity"),
            "variations": variations,
            "sku": transaction_sku or inventory_sku,
            "sku_source": (
                "transaction" if transaction_sku
                else ("listing_inventory" if inventory_sku else None)
            ),
            "personalization": transaction.get("personalization") or "",
            "listing_url": f"https://www.etsy.com/listing/{listing_id}" if listing_id else None,
            "thumbnail_url": get_listing_thumbnail(listing_id) if include_thumbnails and listing_id else None,
            "is_gift": receipt.get("is_gift"),
            "gift_message": receipt.get("gift_message"),
            "message_from_buyer": receipt.get("message_from_buyer"),
            "message_from_seller": receipt.get("message_from_seller"),
            "price": money_value(transaction.get("price")),
            "currency": (transaction.get("price") or {}).get("currency_code"),
            "grandtotal": money_value(receipt.get("grandtotal")),
            "shipping_cost": money_value(receipt.get("total_shipping_cost")),
            "discount": money_value(receipt.get("discount_amt")),
            "status": receipt.get("status"),
            "is_paid": receipt.get("is_paid"),
            "is_shipped": receipt.get("is_shipped"),
            "created_timestamp": created_ts,
            "days_since_order": days_since_order,
            "expected_ship_date": expected_ship_ts,
            "days_until_ship_deadline": days_until_deadline,
            "is_late": days_until_deadline is not None and days_until_deadline < 0,
        })
    return rows


def get_receipts(*, limit, sort_order="desc", **filters):
    shop_id = get_shop_id_for_user()
    params = {"limit": limit, "sort_on": "created", "sort_order": sort_order, **filters}
    response, data = etsy_request("GET", f"/shops/{shop_id}/receipts", params=params)
    require_etsy_success(response, data, "Récupération des commandes")
    return shop_id, data


def get_all_receipts(*, page_size=100, sort_order="desc", **filters):
    """Fetch every receipt page while respecting Etsy's 100-item page limit."""
    shop_id = get_shop_id_for_user()
    page_size = max(1, min(int(page_size), 100))
    offset = 0
    combined = None
    results = []
    seen_ids = set()

    while True:
        params = {
            "limit": page_size,
            "offset": offset,
            "sort_on": "created",
            "sort_order": sort_order,
            **filters,
        }
        response, data = etsy_request("GET", f"/shops/{shop_id}/receipts", params=params)
        require_etsy_success(response, data, "Récupération des commandes")
        if combined is None:
            combined = dict(data)
        page = data.get("results", [])
        for receipt in page:
            receipt_id = receipt.get("receipt_id")
            if receipt_id is None or receipt_id not in seen_ids:
                results.append(receipt)
                if receipt_id is not None:
                    seen_ids.add(receipt_id)
        if len(page) < page_size:
            break
        offset += page_size
        if offset >= 10_000:
            raise HTTPException(502, "Pagination Etsy interrompue après 10 000 commandes")

    combined = combined or {}
    combined["results"] = results
    combined["count"] = len(results)
    return shop_id, combined


@app.get("/", response_class=FileResponse, include_in_schema=False)
def home():
    return FileResponse(INDEX_FILE)


@app.get("/health", tags=["service"])
def health():
    return {
        "status": "ok",
        "service": APP_NAME,
        "version": APP_VERSION,
        "uptime_seconds": round(time.time() - STARTED_AT),
        "etsy_configured": bool(CLIENT_ID and CLIENT_SECRET and REDIRECT_URI),
        "etsy_authorized": bool(STATE.get("access_token") or STATE.get("refresh_token")),
        "api_key_configured": bool(API_KEY),
    }


@app.get("/authorize", tags=["oauth"])
def authorize():
    if not CLIENT_ID or not REDIRECT_URI:
        raise HTTPException(503, "ETSY_API_KEY ou REDIRECT_URI manque sur le serveur")
    verifier, challenge = generate_pkce_pair()
    oauth_state = secrets.token_urlsafe(24)
    STATE.update({
        "code_verifier": verifier,
        "oauth_state": oauth_state,
        "oauth_started_at": time.time(),
    })
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": oauth_state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    query = "&".join(f"{key}={requests.utils.quote(str(value))}" for key, value in params.items())
    return RedirectResponse(f"{AUTH_URL}?{query}")


def oauth_result_page(title, message, success):
    color = "#36d399" if success else "#fb7185"
    return HTMLResponse(
        f"""<!doctype html><html lang='fr'><meta charset='utf-8'><meta name='viewport' content='width=device-width'>
        <title>{title} · Orderify</title><style>body{{margin:0;background:#0d1020;color:#f7f7fb;font:16px system-ui;display:grid;place-items:center;min-height:100vh}}
        main{{max-width:620px;padding:42px;border:1px solid #2d3350;border-radius:24px;background:#15192c;box-shadow:0 24px 80px #0008}}h1{{color:{color}}}p{{line-height:1.6;color:#b8bfd7}}a{{color:#9c8cff}}</style>
        <main><h1>{title}</h1><p>{message}</p><a href='/'>Retour à Orderify</a></main></html>""",
        status_code=200 if success else 400,
    )


@app.get("/callback", tags=["oauth"])
def callback(code: str = None, state: str = None, error: str = None, error_description: str = None):
    if error:
        return oauth_result_page("Autorisation refusée", error_description or error, False)
    started_at = STATE.get("oauth_started_at") or 0
    state_valid = state and STATE.get("oauth_state") and secrets.compare_digest(state, STATE["oauth_state"])
    if not code or not STATE.get("code_verifier") or not state_valid or time.time() - started_at > 600:
        return oauth_result_page("Autorisation invalide", "La session OAuth est absente, expirée ou ne correspond pas. Recommence depuis /authorize dans AdsPower.", False)

    response = ETSY_SESSION.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "code": code,
            "code_verifier": STATE["code_verifier"],
        },
        timeout=REQUEST_TIMEOUT,
    )
    data = _safe_json(response)
    STATE.update({"code_verifier": None, "oauth_state": None, "oauth_started_at": None})
    if response.status_code != 200:
        return oauth_result_page("Connexion impossible", "Etsy n’a pas accepté l’autorisation. Recommence depuis /authorize.", False)
    STATE["access_token"] = data.get("access_token")
    STATE["refresh_token"] = data.get("refresh_token")
    STATE["expires_at"] = time.time() + data.get("expires_in", 3600) - 60
    STATE["shop_id"] = None
    save_tokens_to_disk()
    return oauth_result_page("Orderify est connecté", "L’autorisation Etsy est active. Tu peux fermer cette page et utiliser l’application locale.", True)


@app.get("/status/config", tags=["service"], dependencies=PROTECTED)
@app.get("/debug-env", include_in_schema=False, dependencies=PROTECTED)
def config_status():
    expires_in = round(STATE["expires_at"] - time.time()) if STATE.get("expires_at") else None
    return {
        "etsy_api_key_configured": bool(CLIENT_ID),
        "etsy_secret_configured": bool(CLIENT_SECRET),
        "redirect_uri_configured": bool(REDIRECT_URI),
        "api_key_configured": bool(API_KEY),
        "access_token_in_memory": bool(STATE.get("access_token")),
        "refresh_token_available": bool(STATE.get("refresh_token")),
        "token_expires_in_seconds": expires_in,
    }


@app.get("/admin/refresh-token", tags=["admin"], dependencies=PROTECTED)
@app.get("/refresh-token", include_in_schema=False, dependencies=PROTECTED)
def manual_refresh():
    refresh_access_token()
    return {"success": True, "message": "Autorisation Etsy renouvelée", "expires_at": STATE["expires_at"]}


@app.get("/orders", tags=["orders"], dependencies=PROTECTED)
@app.get("/test-orders", include_in_schema=False, dependencies=PROTECTED)
def orders(limit: int = 10):
    shop_id, data = get_receipts(limit=limit)
    return {"shop_id": shop_id, "status_code": 200, "data": data}


@app.get("/orders-full", tags=["orders"], dependencies=PROTECTED)
def orders_full(limit: int = 10, include_thumbnails: bool = True):
    shop_id, data = get_receipts(limit=limit)
    rows = [row for receipt in data.get("results", []) for row in receipt_to_rows(receipt, include_thumbnails)]
    return {"shop_id": shop_id, "count_receipts": len(data.get("results", [])), "count_rows": len(rows), "rows": rows}


@app.get("/to-ship", tags=["orders"], dependencies=PROTECTED)
def to_ship(limit: int = 50, include_thumbnails: bool = True, fetch_all: bool = False):
    filters = {"was_shipped": "false", "was_paid": "true"}
    if fetch_all:
        shop_id, data = get_all_receipts(
            page_size=limit,
            sort_order="asc",
            **filters,
        )
    else:
        shop_id, data = get_receipts(limit=limit, sort_order="asc", **filters)
    now = time.time()
    rows = [row for receipt in data.get("results", []) for row in receipt_to_rows(receipt, include_thumbnails, now)]
    return {"shop_id": shop_id, "count_receipts_to_ship": len(data.get("results", [])), "count_rows": len(rows), "rows": rows}


@app.get("/receipt/{receipt_id}", tags=["orders"], dependencies=PROTECTED)
def receipt_details(receipt_id: int, include_thumbnails: bool = True):
    shop_id = get_shop_id_for_user()
    response, receipt = etsy_request("GET", f"/shops/{shop_id}/receipts/{receipt_id}")
    require_etsy_success(response, receipt, "Récupération de la commande")
    rows = receipt_to_rows(receipt, include_thumbnails)
    return {"shop_id": shop_id, "receipt_id": receipt.get("receipt_id"), "count_rows": len(rows), "rows": rows}


@app.get("/receipt-status/{receipt_id}", tags=["orders"], dependencies=PROTECTED)
def receipt_status(receipt_id: int):
    shop_id = get_shop_id_for_user()
    response, data = etsy_request("GET", f"/shops/{shop_id}/receipts/{receipt_id}")
    if response.status_code != 200:
        return {"success": False, "status_code": response.status_code, "error": data}
    return {"success": True, "receipt_id": data.get("receipt_id"), "is_paid": data.get("is_paid"), "is_shipped": data.get("is_shipped"), "status": data.get("status")}


@app.post("/ship/{receipt_id}", tags=["shipping"], dependencies=PROTECTED)
def mark_as_shipped(receipt_id: int, tracking_code: str, carrier_name: str, note_to_buyer: str = None):
    shop_id = get_shop_id_for_user()
    payload = {"tracking_code": tracking_code, "carrier_name": carrier_name}
    if note_to_buyer:
        payload["note_to_buyer"] = note_to_buyer
    response, data = etsy_request("POST", f"/shops/{shop_id}/receipts/{receipt_id}/tracking", data=payload)
    if response.status_code != 200:
        return {"success": False, "status_code": response.status_code, "error": data}
    return {"success": True, "message": f"✅ Commande #{receipt_id} marquée comme expédiée", "raw": data}


@app.get("/carriers", tags=["shipping"], dependencies=PROTECTED)
def list_carriers():
    response, data = etsy_request("GET", "/shipping-carriers", params={"origin_country_iso": "FR"})
    require_etsy_success(response, data, "Récupération des transporteurs")
    return data


@app.post("/listing-prices/{listing_id}/adjust", tags=["pricing"], dependencies=PROTECTED)
def adjust_listing_prices(
    listing_id: int,
    amount: float,
    apply: bool = False,
    no_strap_policy: str = "full",
    expected_inventory_sha256: str = None,
    pricing_profile: str = "fixed",
    sale_discount_percent: float = None,
    delivered_targets_json: str = None,
    discounted_baselines_json: str = None,
    expected_pricing_context_sha256: str = None,
    promotion_source: str = None,
):
    """Ajoute un montant fixe à toutes les options, avec aperçu par défaut."""
    return listing_price_adjustment(
        listing_id,
        amount,
        apply,
        no_strap_policy,
        expected_inventory_sha256,
        pricing_profile,
        sale_discount_percent,
        delivered_targets_json,
        discounted_baselines_json,
        expected_pricing_context_sha256,
        promotion_source,
    )


@app.get("/listing-prices/catalog", tags=["pricing"], dependencies=PROTECTED)
def get_listing_price_catalog():
    return listing_price_catalog()


@app.post("/listing-prices/{listing_id}/restore", tags=["pricing"], dependencies=PROTECTED)
def restore_listing_prices(listing_id: int, backup_payload: dict = Body(...)):
    return restore_listing_inventory(listing_id, backup_payload)


app.include_router(make_extractor_router(
    etsy_request=lambda *args, **kwargs: etsy_request(*args, allow_redirects=False, **kwargs),
    shop_id=lambda: get_shop_id_for_user(),
    api_key=lambda: os.getenv("ORDERIFY_EXTRACTOR_API_KEY", "").strip() or API_KEY,
    invalidate_inventory=lambda listing_id: _INVENTORY_CACHE.pop(listing_id, None),
    app_secret=lambda: CLIENT_SECRET,
))


@app.post("/listing-publish/{listing_id}/preview", tags=["listings"], dependencies=PROTECTED)
def listing_publish_preview(listing_id: int, payload: dict = Body(...)):
    """Aperçu immuable : aucune écriture Etsy."""
    return preview_listing_publish(listing_id, payload)


@app.post("/listing-publish/{listing_id}/apply", tags=["listings"], dependencies=PROTECTED)
def listing_publish_apply(
    listing_id: int,
    title: str = Form(...),
    description: str = Form(...),
    quantity: int = Form(...),
    sku_prefix: str = Form(...),
    image_sha256s: str = Form(...),
    expected_plan_sha256: str = Form(...),
    confirmation: str = Form(...),
    images: list[UploadFile] = File(...),
):
    """Publie seulement après empreinte d'aperçu et confirmation explicite."""
    return apply_listing_publish(
        listing_id, title, description, quantity, sku_prefix, image_sha256s,
        expected_plan_sha256, confirmation, images,
    )


@app.post(
    "/listing-variations/{listing_id}/normalize-rotate-detach",
    tags=["pricing"],
    dependencies=PROTECTED,
)
def normalize_rotate_detach_variations(
    listing_id: int,
    apply: bool = False,
    sale_discount_percent: float = None,
    delivered_target: float = 29.99,
    promotion_source: str = None,
    expected_inventory_sha256: str = None,
    expected_pricing_context_sha256: str = None,
):
    return normalize_rotate_detach_listing(
        listing_id,
        apply,
        sale_discount_percent,
        delivered_target,
        promotion_source,
        expected_inventory_sha256,
        expected_pricing_context_sha256,
    )


@app.post(
    "/listing-variations/{listing_id}/ensure-attraction-anchor",
    tags=["pricing"],
    dependencies=PROTECTED,
)
def ensure_attraction_anchor_variation(
    listing_id: int,
    apply: bool = False,
    sale_discount_percent: float = None,
    promotion_source: str = None,
    expected_inventory_sha256: str = None,
    expected_pricing_context_sha256: str = None,
):
    return ensure_attraction_anchor_listing(
        listing_id,
        apply,
        sale_discount_percent,
        promotion_source,
        expected_inventory_sha256,
        expected_pricing_context_sha256,
    )


@app.post(
    "/listing-variations/{listing_id}/add-device-option",
    tags=["pricing"],
    dependencies=PROTECTED,
)
def add_device_option(
    listing_id: int,
    source_device: str,
    new_device: str,
    included_styles_json: str = None,
    apply: bool = False,
    expected_inventory_sha256: str = None,
    expected_operation_sha256: str = None,
):
    return add_device_option_listing(
        listing_id,
        source_device,
        new_device,
        included_styles_json,
        apply=apply,
        expected_inventory_sha256=expected_inventory_sha256,
        expected_operation_sha256=expected_operation_sha256,
    )


@app.get("/listings-stats", tags=["analytics"], dependencies=PROTECTED)
def listings_stats(days: str = "lifetime"):
    if days not in ("30", "90", "lifetime"):
        raise HTTPException(400, "Paramètre 'days' invalide : utilise 30, 90 ou lifetime")
    shop_id = get_shop_id_for_user()

    all_listings = []
    offset = 0
    page_size = 100
    while True:
        response, data = etsy_request(
            "GET",
            f"/shops/{shop_id}/listings",
            params={"state": "active", "limit": page_size, "offset": offset, "includes": "images"},
        )
        require_etsy_success(response, data, "Récupération des listings")
        results = data.get("results", [])
        all_listings.extend(results)
        if len(results) < page_size:
            break
        offset += page_size

    sales_by_listing = {}
    receipt_params = {"limit": 100, "was_paid": "true", "sort_on": "created", "sort_order": "desc"}
    if days != "lifetime":
        receipt_params["min_created"] = int(time.time() - int(days) * 86400)
    receipt_offset = 0
    while True:
        receipt_params["offset"] = receipt_offset
        response, data = etsy_request("GET", f"/shops/{shop_id}/receipts", params=receipt_params)
        require_etsy_success(response, data, "Récupération des ventes")
        results = data.get("results", [])
        for receipt in results:
            for transaction in receipt.get("transactions", []):
                listing_id = transaction.get("listing_id")
                if listing_id is None:
                    continue
                quantity = transaction.get("quantity", 0) or 0
                sales = sales_by_listing.setdefault(listing_id, {"quantity": 0, "revenue": 0.0, "orders": 0})
                sales["quantity"] += quantity
                sales["revenue"] += money_value(transaction.get("price")) * quantity
                sales["orders"] += 1
        if len(results) < receipt_params["limit"] or receipt_offset >= 4900:
            break
        receipt_offset += receipt_params["limit"]

    rows = []
    for listing in all_listings:
        listing_id = listing.get("listing_id")
        images = listing.get("images") or []
        first_image = images[0] if images else {}
        price_info = listing.get("price") or {}
        created_ts = listing.get("original_creation_timestamp")
        updated_ts = listing.get("last_modified_timestamp")
        sales = sales_by_listing.get(listing_id, {"quantity": 0, "revenue": 0.0, "orders": 0})
        rows.append({
            "listing_id": listing_id,
            "listing_url": listing.get("url") or (f"https://www.etsy.com/listing/{listing_id}" if listing_id else None),
            "title": listing.get("title"),
            "description": listing.get("description"),
            "tags": listing.get("tags") or [],
            "materials": listing.get("materials") or [],
            "category_path": listing.get("taxonomy_id"),
            "thumbnail_url": first_image.get("url_fullxfull") or first_image.get("url_570xN") or first_image.get("url_170x135"),
            "price": money_value(price_info),
            "currency": price_info.get("currency_code"),
            "quantity_available": listing.get("quantity"),
            "who_made": listing.get("who_made"),
            "when_made": listing.get("when_made"),
            "is_customizable": listing.get("is_customizable"),
            "is_personalizable": listing.get("is_personalizable"),
            "views_lifetime": listing.get("views"),
            "num_favorers": listing.get("num_favorers"),
            "sales_quantity": sales["quantity"],
            "sales_revenue": round(sales["revenue"], 2),
            "sales_orders_count": sales["orders"],
            "sales_period_days": days,
            "created_timestamp": created_ts,
            "created_date": datetime.fromtimestamp(created_ts).strftime("%Y-%m-%d") if created_ts else None,
            "last_modified_timestamp": updated_ts,
            "last_modified_date": datetime.fromtimestamp(updated_ts).strftime("%Y-%m-%d") if updated_ts else None,
            "state": listing.get("state"),
        })
    return {
        "shop_id": shop_id,
        "sales_period_days": days,
        "count_listings": len(rows),
        "note": "views_lifetime est un total depuis toujours. Les ventes sont calculées sur la période demandée.",
        "rows": rows,
    }
