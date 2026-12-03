"""Notifications WhatsApp, envoyées par l'API officielle de Meta (WhatsApp Cloud API).

Sans WHATSAPP_TOKEN et WHATSAPP_PHONE_ID, rien n'est envoyé et le reste du site fonctionne normalement.
Un message n'est envoyé qu'aux membres qui ont donné leur numéro et leur accord dans leur compte.

Hors d'une conversation ouverte par le client, WhatsApp n'accepte que des modèles de message approuvés par Meta.
Les modèles ci-dessous sont à créer dans WhatsApp Manager, sous ces noms exacts, en français, anglais et arabe
(catégorie « Utilitaire »). L'ordre des valeurs est celui des variables {{1}}, {{2}}… du modèle.
"""
import re

import httpx

from .core import MemberPhone, settings

TEMPLATES = {
    "booked": ("gopass_reservation", ("title", "when", "studio")),
    "wait_ok": ("gopass_place_liberee", ("title", "when")),
    "studio_cancelled": ("gopass_seance_annulee", ("studio", "title", "when")),
    "reminder": ("gopass_rappel", ("title", "time", "studio")),
    "plan_soon": ("gopass_credits_expirent", ("credits", "date")),
}
LANGS = ("fr", "en", "ar")


def enabled():
    return bool(settings.whatsapp_token and settings.whatsapp_phone_id)


def clean_number(text):
    """Rend le numéro au format international (+213…), ou None. Un numéro algérien écrit 05…, 06… ou 07… est complété."""
    raw = str(text or "").strip()
    if not re.fullmatch(r"\+?[0-9 ().-]+", raw):
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        pass
    elif digits.startswith("00"):
        digits = digits[2:]
    elif re.fullmatch(r"0[567]\d{8}", digits):
        digits = "213" + digits[1:]
    elif not digits.startswith("213"):
        return None
    if digits.startswith("2130"):      # +213 (0)5… : le zéro ne se compose pas
        digits = "213" + digits[4:]
    return "+" + digits if 9 <= len(digits) <= 15 else None


def send(number, kind, lang, values):
    """Envoie un modèle à un numéro. Renvoie "ok" ou "error" ; ne lève jamais d'exception."""
    name, order = TEMPLATES[kind]
    body = {"messaging_product": "whatsapp", "to": number.lstrip("+"), "type": "template",
            "template": {"name": name, "language": {"code": lang if lang in LANGS else "fr"},
                         "components": [{"type": "body",
                                         "parameters": [{"type": "text", "text": str(values.get(k, ""))[:200]} for k in order]}]}}
    try:
        r = httpx.post(f"https://graph.facebook.com/{settings.whatsapp_api_version}/{settings.whatsapp_phone_id}/messages",
                       timeout=15, headers={"Authorization": "Bearer " + settings.whatsapp_token}, json=body)
    except Exception as exc:
        print("whatsapp error:", type(exc).__name__)
        return "error"
    if r.status_code < 300:
        return "ok"
    print("whatsapp error:", r.status_code, r.text[:200])   # ni le numéro ni le jeton n'apparaissent dans la réponse de Meta
    return "error"


def notify(db, user, kind, values):
    """Envoie au membre s'il a donné son numéro et son accord. Renvoie 1 si le message est parti."""
    if not enabled() or kind not in TEMPLATES:
        return 0
    row = db.get(MemberPhone, user.id)
    if not row or not row.whatsapp_ok or not row.phone:
        return 0
    return 1 if send(row.phone, kind, user.lang, values) == "ok" else 0
