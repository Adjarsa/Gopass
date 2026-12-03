"""Notifications push des applications iOS et Android, envoyées par Firebase Cloud Messaging (API HTTP v1).

Sans la variable FIREBASE_SERVICE_ACCOUNT, rien n'est envoyé et le reste du site fonctionne normalement."""
import json
import time
from datetime import timedelta

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import whatsapp
from .core import Booking, ClassSession, DeviceToken, PushSent, SessionLocal, User, now_local, settings

TEXT = {
    "wait_ok": {"fr": ("Une place s'est libérée", "Vous êtes inscrit : {title}, {when}."),
                "en": ("A spot opened up", "You are booked: {title}, {when}."),
                "ar": ("توفّر مكان", "تم تسجيلك: {title}، {when}.")},
    "studio_cancelled": {"fr": ("Séance annulée", "{studio} a annulé {title} du {when}. Vos crédits sont rendus."),
                         "en": ("Class cancelled", "{studio} cancelled {title} on {when}. Your credits are refunded."),
                         "ar": ("أُلغيت الحصة", "ألغى {studio} حصة {title} بتاريخ {when}. أُعيدت أرصدتك.")},
    "reminder": {"fr": ("C'est bientôt l'heure", "{title} à {time}, {studio}. Pensez à votre QR code."),
                 "en": ("Almost time", "{title} at {time}, {studio}. Have your QR code ready."),
                 "ar": ("اقترب الموعد", "{title} على الساعة {time}، {studio}. جهّز رمز QR.")},
    "plan_soon": {"fr": ("Vos crédits expirent bientôt", "Il vous reste {credits} crédits jusqu'au {date}."),
                  "en": ("Your credits expire soon", "You have {credits} credits left until {date}."),
                  "ar": ("أرصدتك تنتهي قريبًا", "بقي لديك {credits} رصيدًا حتى {date}.")},
}

_account = None
_access = {"token": "", "until": 0.0}


def enabled():
    return bool(settings.firebase_service_account)


def account():
    global _account
    if _account is None:
        _account = json.loads(settings.firebase_service_account)
    return _account


def access_token():
    """Jeton d'accès Google, obtenu avec la clé du compte de service et gardé jusqu'à son expiration."""
    if _access["token"] and time.time() < _access["until"] - 60:
        return _access["token"]
    acc, now = account(), int(time.time())
    assertion = jwt.encode({"iss": acc["client_email"], "scope": "https://www.googleapis.com/auth/firebase.messaging",
                            "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600},
                           acc["private_key"], algorithm="RS256")
    r = httpx.post("https://oauth2.googleapis.com/token", timeout=15,
                   data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
    r.raise_for_status()
    data = r.json()
    _access.update(token=data["access_token"], until=time.time() + int(data.get("expires_in", 3600)))
    return _access["token"]


def deliver(token, title, body, route):
    """Envoie une notification à un appareil. Renvoie "ok", "gone" (jeton à supprimer) ou "error"."""
    message = {"token": token, "notification": {"title": title, "body": body}, "data": {"route": route},
               "android": {"priority": "high"}, "apns": {"payload": {"aps": {"sound": "default"}}}}
    r = httpx.post(f"https://fcm.googleapis.com/v1/projects/{account()['project_id']}/messages:send", timeout=15,
                   headers={"Authorization": "Bearer " + access_token()}, json={"message": message})
    if r.status_code < 300:
        return "ok"
    if r.status_code == 404 or "UNREGISTERED" in r.text:
        return "gone"
    print("push error:", r.status_code, r.text[:200])
    return "error"


def any_enabled():
    """Vrai si au moins un canal de notification est branché : applications (Firebase) ou WhatsApp."""
    return enabled() or whatsapp.enabled()


def notify(user_id, kind, route="compte", **values):
    """Notifie un utilisateur sur ses appareils et, s'il l'a accepté, sur WhatsApp. Ne fait jamais échouer l'action en cours."""
    if not any_enabled():
        return 0
    sent = 0
    try:
        with SessionLocal() as db:
            user = db.get(User, user_id)
            if not user or not user.is_active:
                return 0
            if enabled() and kind in TEXT:
                title, body = TEXT[kind].get(user.lang, TEXT[kind]["fr"])
                for row in db.scalars(select(DeviceToken).where(DeviceToken.user_id == user_id)).all():
                    result = deliver(row.token, title, body.format(**values), route)
                    if result == "ok":
                        sent += 1
                    elif result == "gone":
                        db.delete(row)
                db.commit()
            sent += whatsapp.notify(db, user, kind, values)
    except Exception as exc:
        print("push error:", type(exc).__name__)
    return sent


def once(db, kind, ref):
    """Vrai la première fois seulement, même si deux serveurs tournent en même temps."""
    try:
        db.add(PushSent(kind=kind, ref=ref))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def send_due():
    """Rappels à envoyer maintenant : cours dans moins de deux heures, formule qui expire dans trois jours."""
    if not any_enabled():
        return 0
    now, sent = now_local(), 0
    with SessionLocal() as db:
        soon = db.execute(select(Booking.id, Booking.user_id, ClassSession).join(ClassSession, ClassSession.id == Booking.session_id)
                          .where(Booking.status == "booked", ClassSession.status == "open",
                                 ClassSession.starts_at > now + timedelta(minutes=15),
                                 ClassSession.starts_at <= now + timedelta(hours=2))).all()
        for booking_id, user_id, sess in soon:
            if once(db, "reminder", str(booking_id)):
                sent += notify(user_id, "reminder", title=sess.title, time=sess.starts_at.strftime("%H:%M"), studio=sess.studio.name)
        ending = db.scalars(select(User).where(User.role == "member", User.is_active, User.credits > 0,
                                               User.plan_expires_at > now, User.plan_expires_at <= now + timedelta(days=3))).all()
        for user in ending:
            if once(db, "plan_soon", f"{user.id}:{user.plan_expires_at:%Y-%m-%d}"):
                sent += notify(user.id, "plan_soon", route="formules", credits=user.credits, date=user.plan_expires_at.strftime("%d/%m"))
    return sent
