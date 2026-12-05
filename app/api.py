"""Routes de l'API Gopass."""
import csv
import hashlib
import hmac
import io
import json
import re
import secrets
import time
from datetime import datetime, timedelta

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import logic, push, whatsapp
from .core import (COOKIE, IS_SQLITE, PLACE_KINDS, AppSetting, MemberPhone, TOKEN_DAYS, AdminLog, ApplicationDetail, Booking, ClassSession, ContactMessage, StudioClosure, StudioContact, StudioPlace,
                   CreditEntry, Favorite, Payment, Payout, Plan, PriceGuide, Review, Series, Waitlist, Studio, StudioApplication, User, check_password, get_db,
                   hash_password, make_reset_token, make_token, now_local, read_reset_token, read_token, settings, RESET_MINUTES)

router = APIRouter(prefix="/api")
LANGS = ("fr", "en", "ar")


# ---------------------------------------------------------------- accès
def current_user(request: Request, db: Session = Depends(get_db)):
    uid = read_token(request.cookies.get(COOKIE, ""))
    user = db.get(User, uid) if uid else None
    if not user or not user.is_active:
        raise HTTPException(401, "auth")
    logic.expire_plan(db, user)
    return user


def optional_user(request: Request, db: Session = Depends(get_db)):
    uid = read_token(request.cookies.get(COOKIE, ""))
    user = db.get(User, uid) if uid else None
    return user if user and user.is_active else None


def studio_user(user: User = Depends(current_user)):
    if user.role != "studio" or not user.studio_id:
        raise HTTPException(403, "forbidden")
    return user


def admin_user(user: User = Depends(current_user)):
    if user.role != "admin":
        raise HTTPException(403, "forbidden")
    return user


def rule(fn, *args):
    try:
        return fn(*args)
    except logic.RuleError as exc:
        raise HTTPException(exc.status, exc.code)


def log(db, actor, action, detail=""):
    db.add(AdminLog(actor_id=actor.id, action=action, detail=detail))


def set_cookie(response, user):
    response.set_cookie(COOKIE, make_token(user.id), max_age=TOKEN_DAYS * 86400, httponly=True,
                        samesite="lax", secure=not IS_SQLITE, path="/")


# ---------------------------------------------------------------- formats de sortie
def out_plan(p):
    return {"id": p.id, "name": [p.name_fr, p.name_en, p.name_ar], "desc": [p.desc_fr, p.desc_en, p.desc_ar],
            "credits": p.credits, "price": p.price_dzd, "active": p.is_active, "sort": p.sort}


def out_studio(s, disciplines=()):
    return {"id": s.id, "name": s.name, "city": s.city, "area": s.area, "desc": s.description,
            "disciplines": sorted(disciplines), "active": s.is_active, "payout_rate": s.payout_rate}


def out_session(s, taken=0, mine=False, full=False):
    data = {"id": s.id, "studio_id": s.studio_id, "studio": s.studio.name, "city": s.studio.city,
            "area": s.studio.area, "discipline": s.discipline, "title": s.title, "coach": s.coach or "",
            "start": s.starts_at.isoformat(),
            "duration": s.duration, "credits": s.credits, "spots": s.gopass_spots,
            "left": max(0, s.gopass_spots - taken), "mine": mine,
            # False : la séance commence dans moins de 12 h, une réservation ne serait plus remboursable
            "refundable": logic.refundable(s)}
    if full:
        data.update({"taken": taken, "capacity": s.capacity, "status": s.status, "recurring": s.series_id is not None})
    return data


def out_booking(b):
    s, now = b.session, now_local()
    status = b.status
    if status == "booked" and s.starts_at < now:
        status = "past"
    return {"id": b.id, "code": b.code, "status": status, "credits": b.credits, "refunded": b.refunded,
            "upcoming": b.status == "booked" and s.starts_at > now, "refundable": logic.refundable(s),
            "title": s.title, "coach": s.coach or "", "discipline": s.discipline, "start": s.starts_at.isoformat(),
            "duration": s.duration, "studio": s.studio.name, "studio_id": s.studio_id}


def out_me(db, user):
    bookings = db.scalars(select(Booking).where(Booking.user_id == user.id).order_by(Booking.id.desc()).limit(100)).all()
    data = {"id": user.id, "name": user.name, "email": user.email, "role": user.role, "lang": user.lang,
            "credits": user.credits, "plan": out_plan(user.plan) if user.plan else None,
            "plan_expires": user.plan_expires_at.isoformat() if user.plan_expires_at else None,
            "studio_id": user.studio_id, "bookings": [out_booking(b) for b in bookings]}
    if user.role == "member":
        phone = db.get(MemberPhone, user.id)
        data["whatsapp"] = {"phone": phone.phone if phone else "", "ok": bool(phone and phone.whatsapp_ok)}
        reviewed = set(db.scalars(select(Review.booking_id).where(Review.user_id == user.id)).all())
        for b in data["bookings"]:
            b["can_review"] = b["status"] == "attended" and b["id"] not in reviewed
        positions = logic.wait_positions(db, user.id)
        now = now_local()
        waits = db.scalars(select(Waitlist).where(Waitlist.user_id == user.id).order_by(Waitlist.id)).all()
        data["waitlist"] = [{"session_id": w.session_id, "position": positions.get(w.session_id, 1), "title": w.session.title,
                             "start": w.session.starts_at.isoformat(), "studio": w.session.studio.name,
                             "credits": w.session.credits}
                            for w in waits if w.session.status == "open" and w.session.starts_at > now]
        data["favorites"] = list(db.scalars(select(Favorite.studio_id).where(Favorite.user_id == user.id)).all())
        if settings.referral_credits > 0:
            data["referral"] = {"code": logic.referral_code(db, user), "credits": settings.referral_credits}
        if logic.launch_bonus_signup(db, user) and not db.scalar(select(Payment.id).where(Payment.user_id == user.id, Payment.status == "paid").limit(1)):
            data["launch_bonus"] = {"rate": settings.launch_bonus_rate}
    return data


def notify_promoted(tasks, promoted):
    """Prévient les membres passés de la liste d'attente à une réservation."""
    for u, b in promoted:
        s = b.session
        tasks.add_task(logic.send_mail, u.email, "wait_ok", u.lang, title=s.title,
                       when=s.starts_at.strftime("%d/%m/%Y %H:%M"), studio=s.studio.name, code=b.code)
        tasks.add_task(push.notify, u.id, "wait_ok", title=s.title, when=s.starts_at.strftime("%d/%m %H:%M"))


# ---------------------------------------------------------------- public
@router.get("/config")
def config(db: Session = Depends(get_db)):
    guides = {g.discipline: {"min": g.min_price, "max": g.max_price} for g in db.scalars(select(PriceGuide)).all()}
    return {"credit_value": settings.credit_value, "price_guides": guides, "cancel_hours": settings.cancel_hours, "online_payment": bool(settings.chargily_secret_key),
            "window_days": settings.window_days, "disciplines": logic.all_disciplines(db), "mail": settings.mail_enabled,
            "referral_credits": settings.referral_credits, "push": push.enabled(), "whatsapp": whatsapp.enabled(),
            "prelaunch": bool((p := db.get(AppSetting, "prelaunch")) and p.value == "1")}


@router.get("/plans")
def plans(db: Session = Depends(get_db)):
    return [out_plan(p) for p in db.scalars(select(Plan).where(Plan.is_active).order_by(Plan.sort, Plan.id)).all()]


@router.get("/studios")
def studios(db: Session = Depends(get_db)):
    discs = {}
    for sid, d in db.execute(select(Series.studio_id, Series.discipline).where(Series.is_active)).all():
        discs.setdefault(sid, set()).add(d)
    rows = db.scalars(select(Studio).where(Studio.is_active).order_by(Studio.city, Studio.name)).all()
    extras = logic.studio_extras(db, [s.id for s in rows])
    return [dict(out_studio(s, discs.get(s.id, ())), **extras[s.id]) for s in rows]


@router.get("/sessions")
def sessions(db: Session = Depends(get_db), user: User | None = Depends(optional_user)):
    logic.ensure_sessions(db)
    now = now_local()
    rows = db.scalars(select(ClassSession).join(Studio, Studio.id == ClassSession.studio_id).where(
        ClassSession.status == "open", Studio.is_active, ClassSession.starts_at > now,
        ClassSession.starts_at < now + timedelta(days=settings.window_days)).order_by(ClassSession.starts_at)).all()
    taken = logic.taken_map(db, [s.id for s in rows])
    mine, waits = set(), {}
    if user:
        mine = set(db.scalars(select(Booking.session_id).where(
            Booking.user_id == user.id, Booking.status.in_(logic.ACTIVE))).all())
        waits = logic.wait_positions(db, user.id)
    out = []
    for s in rows:
        item = out_session(s, taken.get(s.id, 0), s.id in mine)
        item["wait"] = waits.get(s.id, 0)                # mon rang dans la liste d'attente, 0 si je n'y suis pas
        item["wait_open"] = logic.refundable(s)          # la liste d'attente ferme quand l'annulation n'est plus gratuite
        out.append(item)
    return out


class ApplicationIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    city: str = Field(min_length=2, max_length=80)
    email: EmailStr
    disciplines: str = Field(min_length=2, max_length=300)
    kind: str = "studio"
    contact_name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=8, max_length=24)
    address: str = Field(min_length=5, max_length=200)
    area: str = Field(default="", max_length=120)
    lat: float | None = Field(default=None, ge=18, le=38)      # l'Algérie tient dans ce cadre
    lng: float | None = Field(default=None, ge=-9, le=12)
    link: str = Field(default="", max_length=200)
    message: str = Field(default="", max_length=1000)


def clean_phone(text):
    """Rend le numéro tel qu'il sera composé (chiffres, + en tête possible), ou None s'il ne ressemble pas à un numéro."""
    raw = str(text).strip()
    if not re.fullmatch(r"\+?[0-9 ().-]+", raw):
        return None
    digits = re.sub(r"\D", "", raw)
    if not 8 <= len(digits) <= 15:
        return None
    return ("+" if raw.startswith("+") else "") + digits


@router.post("/applications")
def apply(data: ApplicationIn, db: Session = Depends(get_db)):
    phone = clean_phone(data.phone)
    if not phone:
        raise HTTPException(422, "badPhone")
    if data.kind not in PLACE_KINDS or (data.lat is None) != (data.lng is None):
        raise HTTPException(422, "required")
    application = StudioApplication(name=data.name.strip(), city=data.city.strip(), email=data.email.lower(),
                                    disciplines=data.disciplines.strip())
    db.add(application)
    db.flush()
    db.add(ApplicationDetail(application_id=application.id, kind=data.kind, contact_name=data.contact_name.strip(),
                             phone=phone, area=data.area.strip(), address=data.address.strip(), lat=data.lat, lng=data.lng,
                             link=data.link.strip(), message=data.message.strip()))
    db.commit()
    return {"ok": True}


class ContactIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    email: EmailStr
    message: str = Field(min_length=2, max_length=4000)


@router.post("/contact")
def contact(data: ContactIn, db: Session = Depends(get_db)):
    db.add(ContactMessage(name=data.name.strip(), email=data.email.lower(), message=data.message.strip()))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- comptes
class RegisterIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    lang: str = "fr"
    ref: str = Field(default="", max_length=12)  # code de parrainage, facultatif


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


@router.post("/auth/register")
def register(data: RegisterIn, response: Response, db: Session = Depends(get_db)):
    p = db.get(AppSetting, "prelaunch")
    if p and p.value == "1":        # avant l'ouverture : liste d'attente seulement
        raise HTTPException(403, "ePrelaunch")
    email = data.email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(409, "eEmailUsed")
    user = User(name=data.name.strip(), email=email, password_hash=hash_password(data.password),
                lang=data.lang if data.lang in LANGS else "fr")
    db.add(user)
    db.flush()
    logic.link_referral(db, user, data.ref)
    db.commit()
    set_cookie(response, user)
    return out_me(db, user)


@router.post("/auth/login")
def login(data: LoginIn, response: Response, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.lower()))
    if not user or not user.is_active or not check_password(data.password, user.password_hash):
        raise HTTPException(401, "eLogin")
    set_cookie(response, user)
    logic.expire_plan(db, user)
    return out_me(db, user)


@router.post("/auth/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return out_me(db, user)


class WhatsappIn(BaseModel):
    phone: str = Field(default="", max_length=24)
    ok: bool = False


@router.put("/me/whatsapp")
def set_whatsapp(data: WhatsappIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Le membre donne son numéro et accepte, ou refuse, d'être prévenu sur WhatsApp. Refuser efface le numéro."""
    if user.role != "member":
        raise HTTPException(403, "eForbidden")
    row = db.get(MemberPhone, user.id)
    if not data.ok:
        if row:
            db.delete(row)
        db.commit()
        return out_me(db, user)
    number = whatsapp.clean_number(data.phone)
    if not number:
        raise HTTPException(422, "badPhone")
    if not row:
        row = MemberPhone(user_id=user.id)
        db.add(row)
    row.phone, row.whatsapp_ok, row.updated_at = number, True, now_local()
    db.commit()
    return out_me(db, user)


class PasswordIn(BaseModel):
    current: str = Field(min_length=1, max_length=128)
    new: str = Field(min_length=8, max_length=128)


@router.post("/auth/password")
def change_password(data: PasswordIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Changement de mot de passe par la personne connectée (membre, gérant ou administrateur)."""
    if not check_password(data.current, user.password_hash):
        raise HTTPException(403, "ePwWrong")
    user.password_hash = hash_password(data.new)
    db.commit()
    return {"ok": True}


class ForgotIn(BaseModel):
    email: EmailStr


class ResetIn(BaseModel):
    token: str = Field(min_length=20, max_length=600)
    new: str = Field(min_length=8, max_length=128)


# Frein aux abus : 3 demandes par adresse e-mail et 10 par adresse IP, par heure (en mémoire, un seul serveur).
_forgot_hits = {}


def _allowed(key, limit, window=3600):
    now = time.time()
    hits = [t for t in _forgot_hits.get(key, []) if now - t < window]
    ok = len(hits) < limit
    if ok:
        hits.append(now)
    _forgot_hits[key] = hits
    if len(_forgot_hits) > 5000:  # la mémoire ne grossit pas sans fin
        for k in [k for k, v in _forgot_hits.items() if not v or now - v[-1] > window]:
            _forgot_hits.pop(k, None)
    return ok


@router.post("/auth/forgot")
def forgot_password(data: ForgotIn, request: Request, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Envoie un lien de réinitialisation. La réponse est la même que le compte existe ou non."""
    if not settings.mail_enabled:
        raise HTTPException(503, "eMailOff")
    email = data.email.lower()
    ip = request.client.host if request.client else "?"
    if not _allowed("ip:" + ip, 10) or not _allowed("mail:" + email, 3):
        raise HTTPException(429, "eTooMany")
    user = db.scalar(select(User).where(User.email == email, User.is_active))
    if user:
        base = settings.public_url or str(request.base_url).rstrip("/")
        tasks.add_task(logic.send_mail, user.email, "reset", user.lang, minutes=RESET_MINUTES,
                       link=f"{base}/#reinit={make_reset_token(user)}")
    return {"ok": True}


@router.post("/auth/reset")
def reset_password(data: ResetIn, db: Session = Depends(get_db)):
    user = read_reset_token(data.token, db)
    if not user:
        raise HTTPException(400, "eResetLink")
    user.password_hash = hash_password(data.new)
    db.commit()
    return {"ok": True, "email": user.email}


class LangIn(BaseModel):
    lang: str


@router.patch("/me")
def set_lang(data: LangIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if data.lang in LANGS:
        user.lang = data.lang
        db.commit()
    return {"ok": True}


@router.delete("/me")
def delete_me(response: Response, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Suppression du compte : réservations à venir annulées, données personnelles effacées."""
    if user.role != "member":
        raise HTTPException(403, "forbidden")
    now = now_local()
    for b in db.scalars(select(Booking).where(Booking.user_id == user.id, Booking.status == "booked")).all():
        if b.session.starts_at > now:
            b.status = "cancelled"
    user.name, user.email = "Compte supprimé", f"deleted-{user.id}@invalid"
    user.password_hash, user.is_active, user.credits, user.plan_id = "", False, 0, None
    db.commit()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


# ---------------------------------------------------------------- réservations
class BookIn(BaseModel):
    session_id: int


@router.post("/bookings")
def create_booking(data: BookIn, tasks: BackgroundTasks, user: User = Depends(current_user),
                   db: Session = Depends(get_db)):
    booking = rule(logic.book, db, user.id, data.session_id)
    s = booking.session
    tasks.add_task(logic.send_mail, user.email, "booked", user.lang, title=s.title,
                   when=s.starts_at.strftime("%d/%m/%Y %H:%M"), studio=s.studio.name, code=booking.code)
    tasks.add_task(push.notify, user.id, "booked", title=s.title, when=s.starts_at.strftime("%d/%m %H:%M"), studio=s.studio.name)
    db.refresh(user)
    return out_me(db, user)


@router.post("/bookings/{booking_id}/cancel")
def cancel(booking_id: int, tasks: BackgroundTasks, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _, promoted = rule(logic.cancel_booking, db, user.id, booking_id)
    notify_promoted(tasks, promoted)
    db.refresh(user)
    return out_me(db, user)


# ---------------------------------------------------------------- paiement en ligne (Chargily Pay)
class CheckoutIn(BaseModel):
    plan_id: int


@router.post("/payments/checkout")
def checkout(data: CheckoutIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role != "member":       # un studio ou l'administration n'achète pas de formule
        raise HTTPException(403, "forbidden")
    plan = db.get(Plan, data.plan_id)
    if not plan or not plan.is_active:
        raise HTTPException(404, "eGone")
    if not settings.chargily_secret_key:
        raise HTTPException(503, "ePayOff")
    base = settings.public_url or str(request.base_url).rstrip("/")
    payment = Payment(user_id=user.id, plan_id=plan.id, amount=plan.price_dzd, credits=plan.credits, method="online")
    db.add(payment)
    db.commit()
    try:
        r = httpx.post(settings.chargily_base_url + "/checkouts", timeout=20,
                       headers={"Authorization": "Bearer " + settings.chargily_secret_key},
                       json={"amount": plan.price_dzd, "currency": "dzd",
                             "success_url": base + "/?paiement=ok#compte",
                             "failure_url": base + "/?paiement=echec#formules",
                             # l'adresse de notification voyage avec chaque paiement : rien à déclarer chez Chargily
                             "webhook_endpoint": base + "/api/webhooks/chargily",
                             "description": f"Gopass - {plan.name_fr}",
                             "locale": user.lang if user.lang in ("ar", "en", "fr") else "fr"})
        r.raise_for_status()
        body = r.json()
        payment.provider_ref = body["id"]
        db.commit()
        return {"url": body["checkout_url"]}
    except Exception as exc:
        payment.status = "failed"
        db.commit()
        print("chargily error:", exc)
        raise HTTPException(502, "ePayFail")


@router.post("/webhooks/chargily")
async def chargily_webhook(request: Request, db: Session = Depends(get_db)):
    """Chargily signe chaque notification : HMAC-SHA256 du corps brut avec la clé secrète."""
    raw = await request.body()
    signature = request.headers.get("signature", "")
    if not signature or not settings.chargily_secret_key:
        raise HTTPException(400, "signature")
    expected = hmac.new(settings.chargily_secret_key.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(403, "signature")
    event = json.loads(raw)
    ref = (event.get("data") or {}).get("id")
    payment = db.scalar(select(Payment).where(Payment.provider_ref == ref)) if ref else None
    if payment:
        if event.get("type") == "checkout.paid":
            if logic.apply_payment(db, payment):
                u = payment.user
                logic.send_mail(u.email, "paid", u.lang, plan=payment.plan.name_fr, credits=payment.credits)
        elif event.get("type") in ("checkout.failed", "checkout.canceled", "checkout.expired") and payment.status == "pending":
            payment.status = "failed"
            db.commit()
    return {}


# ---------------------------------------------------------------- espace studio
def own_session(db, user, session_id, lock=False):
    q = select(ClassSession).where(ClassSession.id == session_id, ClassSession.studio_id == user.studio_id)
    sess = db.scalar(q.with_for_update() if lock else q)
    if not sess:
        raise HTTPException(404, "eGone")
    return sess


def notify_cancelled(tasks, affected):
    for u, s in affected:
        tasks.add_task(logic.send_mail, u.email, "studio_cancelled", u.lang, title=s.title,
                       when=s.starts_at.strftime("%d/%m/%Y %H:%M"), studio=s.studio.name)
        tasks.add_task(push.notify, u.id, "studio_cancelled", title=s.title, when=s.starts_at.strftime("%d/%m %H:%M"),
                       studio=s.studio.name)


class CloseIn(BaseModel):
    password: str = Field(min_length=1, max_length=128)


@router.post("/studio/close")
def close_studio(data: CloseIn, response: Response, tasks: BackgroundTasks, user: User = Depends(studio_user),
                 db: Session = Depends(get_db)):
    """Fermeture du compte par le gérant du studio.

    Le studio disparaît pour les membres. Ses séances à venir sont annulées : les membres inscrits sont remboursés et
    prévenus. Ses cours récurrents s'arrêtent. Les comptes des gérants sont effacés (nom, e-mail, mot de passe).
    Ce qui est déjà dû au studio reste dû : la période en cours est payée à son échéance, sur le RIB enregistré.
    Le nom du studio, son RIB et ses justificatifs sont gardés pour ce paiement et pour la comptabilité."""
    if not check_password(data.password, user.password_hash):
        raise HTTPException(403, "ePwWrong")
    studio = db.scalar(select(Studio).where(Studio.id == user.studio_id).with_for_update())
    now = now_local()
    affected, n_sessions = [], 0
    for sess in db.scalars(select(ClassSession).where(ClassSession.studio_id == studio.id, ClassSession.status == "open",
                                                     ClassSession.starts_at > now).with_for_update()).all():
        affected += logic.cancel_session(db, sess)
        n_sessions += 1
    for series in db.scalars(select(Series).where(Series.studio_id == studio.id, Series.is_active)).all():
        series.is_active = False
    studio.is_active = False
    contact = db.get(StudioContact, studio.id)
    if contact:
        contact.contact_name = ""          # nom du gérant : donnée personnelle, effacée ; le téléphone du studio reste
    for m in db.scalars(select(User).where(User.role == "studio", User.studio_id == studio.id)).all():
        m.name, m.email = "Compte supprimé", f"deleted-{m.id}@invalid"
        m.password_hash, m.is_active = "", False
    closure = db.get(StudioClosure, studio.id) or StudioClosure(studio_id=studio.id)
    closure.closed_at, closure.sessions_cancelled, closure.bookings_refunded = now, n_sessions, len(affected)
    db.merge(closure)
    log(db, user, "studio.closed", f"{studio.name} : {n_sessions} séances annulées, {len(affected)} réservations remboursées")
    db.commit()
    notify_cancelled(tasks, affected)
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True, "sessions": n_sessions, "refunded": len(affected)}


@router.get("/studio/dashboard")
def dashboard(user: User = Depends(studio_user), db: Session = Depends(get_db)):
    logic.ensure_sessions(db)
    now = now_local()
    studio = db.get(Studio, user.studio_id)
    rows = db.scalars(select(ClassSession).where(ClassSession.studio_id == studio.id, ClassSession.starts_at > now)
                      .order_by(ClassSession.starts_at)).all()
    taken = logic.taken_map(db, [s.id for s in rows])
    series = db.scalars(select(Series).where(Series.studio_id == studio.id, Series.is_active).order_by(Series.time)).all()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    counts = dict(db.execute(select(Booking.status, func.count()).join(ClassSession, ClassSession.id == Booking.session_id)
                             .where(ClassSession.studio_id == studio.id, ClassSession.starts_at >= month_start)
                             .group_by(Booking.status)).all())
    ids = [s.id for s in rows]
    people, waiting = {}, {}
    if ids:
        for sid, name, status in db.execute(select(Booking.session_id, User.name, Booking.status)
                                            .join(User, User.id == Booking.user_id)
                                            .where(Booking.session_id.in_(ids), Booking.status.in_(logic.ACTIVE))
                                            .order_by(Booking.id)).all():
            people.setdefault(sid, []).append({"name": name, "here": status == "attended"})
        waiting = dict(db.execute(select(Waitlist.session_id, func.count()).where(Waitlist.session_id.in_(ids))
                                  .group_by(Waitlist.session_id)).all())
    sessions_out = []
    for s in rows:
        item = out_session(s, taken.get(s.id, 0), full=True)
        item["people"], item["waiting"] = people.get(s.id, []), waiting.get(s.id, 0)
        sessions_out.append(item)
    return {"studio": dict(out_studio(studio, {s.discipline for s in series}), **logic.studio_extras(db, [studio.id])[studio.id]),
            "sessions": sessions_out,
            "series": [{"id": s.id, "discipline": s.discipline, "title": s.title, "coach": s.coach or "",
                        "days": [int(x) for x in s.days.split(",") if x != ""], "time": s.time, "duration": s.duration,
                        "capacity": s.capacity, "spots": s.gopass_spots, "credits": s.credits,
                        "reference_price": s.reference_price} for s in series],
            "stats": {"upcoming": sum(1 for s in rows if s.status == "open"),
                      "bookings": counts.get("booked", 0) + counts.get("attended", 0),
                      "attended": counts.get("attended", 0)}}


class ClassIn(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    discipline: str = Field(min_length=2, max_length=80)
    time: str
    duration: int = Field(ge=15, le=180)
    capacity: int = Field(ge=1, le=60)
    spots: int = Field(ge=1, le=60)
    reference_price: int = Field(ge=100, le=50000)
    days: list[int] = []
    date: str | None = None
    coach: str | None = Field(default=None, max_length=60)


def check_class(db, data):
    """Vérifie le cours et rend la discipline à enregistrer : le studio l'écrit lui-même."""
    discipline = logic.clean_discipline(db, data.discipline)
    if not discipline:
        raise HTTPException(422, "badDisc")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", data.time):
        raise HTTPException(422, "badClass")
    if data.spots > data.capacity:
        raise HTTPException(422, "badCap")
    return discipline


@router.post("/studio/series")
def create_series(data: ClassIn, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    discipline = check_class(db, data)
    days = sorted({d for d in data.days if 0 <= d <= 6})
    if not days:
        raise HTTPException(422, "badDays")
    db.add(Series(studio_id=user.studio_id, discipline=discipline, title=data.title.strip(),
                  coach=logic.clean_coach(data.coach), days=",".join(str(d) for d in days), time=data.time, duration=data.duration,
                  capacity=data.capacity, gopass_spots=data.spots, reference_price=data.reference_price,
                  credits=logic.credits_for(data.reference_price)))
    db.commit()
    logic.ensure_sessions(db)
    return {"ok": True}


class CoachIn(BaseModel):
    coach: str = Field(default="", max_length=60)


@router.put("/studio/series/{series_id}/coach")
def set_series_coach(series_id: int, data: CoachIn, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    """Change le coach d'un cours récurrent et de toutes ses séances à venir. Vide : plus de coach affiché."""
    series = db.scalar(select(Series).where(Series.id == series_id, Series.studio_id == user.studio_id, Series.is_active))
    if not series:
        raise HTTPException(404, "eGone")
    series.coach = logic.clean_coach(data.coach)
    for sess in db.scalars(select(ClassSession).where(ClassSession.series_id == series.id, ClassSession.starts_at > now_local())).all():
        sess.coach = series.coach
    db.commit()
    return {"ok": True, "coach": series.coach or ""}


@router.delete("/studio/series/{series_id}")
def delete_series(series_id: int, tasks: BackgroundTasks, user: User = Depends(studio_user),
                  db: Session = Depends(get_db)):
    series = db.scalar(select(Series).where(Series.id == series_id, Series.studio_id == user.studio_id))
    if not series:
        raise HTTPException(404, "eGone")
    series.is_active = False
    affected = []
    for sess in db.scalars(select(ClassSession).where(ClassSession.series_id == series.id, ClassSession.status == "open",
                                                      ClassSession.starts_at > now_local())).all():
        affected += logic.cancel_session(db, sess)
    db.commit()
    notify_cancelled(tasks, affected)
    return {"ok": True}


@router.post("/studio/sessions")
def create_session(data: ClassIn, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    discipline = check_class(db, data)
    try:
        start = datetime.strptime(f"{data.date} {data.time}", "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        raise HTTPException(422, "badClass")
    if start <= now_local() or start > now_local() + timedelta(days=60):
        raise HTTPException(422, "badClass")
    db.add(ClassSession(studio_id=user.studio_id, discipline=discipline, title=data.title.strip(),
                        coach=logic.clean_coach(data.coach), starts_at=start,
                        duration=data.duration, capacity=data.capacity, gopass_spots=data.spots,
                        reference_price=data.reference_price, credits=logic.credits_for(data.reference_price)))
    db.commit()
    return {"ok": True}


class SpotsIn(BaseModel):
    spots: int = Field(ge=1, le=60)
    coach: str | None = Field(default=None, max_length=60)   # absent : inchangé ; vide : retiré, pour cette séance seulement


@router.patch("/studio/sessions/{session_id}")
def edit_session(session_id: int, data: SpotsIn, tasks: BackgroundTasks, user: User = Depends(studio_user),
                 db: Session = Depends(get_db)):
    sess = own_session(db, user, session_id, lock=True)
    taken = logic.taken_map(db, [sess.id]).get(sess.id, 0)
    if data.spots < taken or data.spots > sess.capacity:
        raise HTTPException(422, "badSlot")
    sess.gopass_spots = data.spots
    if data.coach is not None:
        sess.coach = logic.clean_coach(data.coach)
    db.flush()
    promoted = logic.promote_waitlist(db, sess)  # des places en plus : la liste d'attente passe d'abord
    db.commit()
    notify_promoted(tasks, promoted)
    return {"ok": True}


@router.post("/studio/sessions/{session_id}/cancel")
def cancel_session(session_id: int, tasks: BackgroundTasks, user: User = Depends(studio_user),
                   db: Session = Depends(get_db)):
    sess = own_session(db, user, session_id, lock=True)
    if sess.status != "open" or sess.starts_at <= now_local():
        raise HTTPException(404, "eGone")
    affected = logic.cancel_session(db, sess)
    db.commit()
    notify_cancelled(tasks, affected)
    return {"ok": True}


@router.post("/studio/sessions/{session_id}/restore")
def restore_session(session_id: int, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    sess = own_session(db, user, session_id)
    if sess.status != "cancelled" or sess.starts_at <= now_local():
        raise HTTPException(404, "eGone")
    sess.status = "open"
    db.commit()
    return {"ok": True}


class CodeIn(BaseModel):
    code: str = Field(min_length=3, max_length=20)


@router.post("/studio/checkin")
def checkin(data: CodeIn, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    booking = rule(logic.check_in, db, user.studio_id, data.code)
    return {"name": booking.user.name, "title": booking.session.title}


@router.get("/studio/statement")
def studio_statement(month: str | None = None, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    if month is None:       # relevé de la période de 30 jours en cours, et règlement des périodes terminées
        from . import payouts
        return payouts.studio_view(db, db.get(Studio, user.studio_id))
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise HTTPException(422, "month")
    st = logic.statement(db, db.get(Studio, user.studio_id), month)
    payout = db.scalar(select(Payout).where(Payout.studio_id == user.studio_id, Payout.month == month))
    st["paid_at"] = payout.paid_at.isoformat() if payout else None
    return st


# ---------------------------------------------------------------- administration
@router.get("/admin/overview")
def overview(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    def count(model, *where):
        return db.scalar(select(func.count()).select_from(model).where(*where))
    studios_ = db.scalars(select(Studio).order_by(Studio.city, Studio.name)).all()
    closed = {c.studio_id: c.closed_at.isoformat(timespec="minutes") for c in db.scalars(select(StudioClosure)).all()}
    series = db.scalars(select(Series).where(Series.is_active).order_by(Series.studio_id, Series.time)).all()
    names = {s.id: s.name for s in studios_}
    return {
        "counts": {"members": count(User, User.role == "member", User.is_active), "studios": count(Studio, Studio.is_active),
                   "bookings": count(Booking, Booking.status.in_(logic.ACTIVE)), "paid": count(Payment, Payment.status == "paid")},
        "studios": [dict(out_studio(s), **studio_contact(db, s.id), closed_at=closed.get(s.id)) for s in studios_],
        "plans": [out_plan(p) for p in db.scalars(select(Plan).order_by(Plan.sort, Plan.id)).all()],
        "series": [{"id": s.id, "studio": names.get(s.studio_id, ""), "title": s.title, "discipline": s.discipline,
                    "reference_price": s.reference_price, "credits": s.credits} for s in series],
        "applications": [dict({"id": a.id, "name": a.name, "city": a.city, "email": a.email, "disciplines": a.disciplines,
                               "handled": a.handled, "at": a.created_at.isoformat()}, **application_detail(db, a.id))
                         for a in db.scalars(select(StudioApplication).order_by(StudioApplication.id.desc()).limit(100)).all()],
        "messages": [{"id": m.id, "name": m.name, "email": m.email, "message": m.message, "handled": m.handled,
                      "at": m.created_at.isoformat()}
                     for m in db.scalars(select(ContactMessage).order_by(ContactMessage.id.desc()).limit(100)).all()],
        "payments": [{"id": p.id, "email": p.user.email, "plan": p.plan.name_fr, "amount": p.amount, "method": p.method,
                      "status": p.status, "at": p.created_at.isoformat()}
                     for p in db.scalars(select(Payment).order_by(Payment.id.desc()).limit(100)).all()],
    }


class StudioIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    city: str = Field(min_length=2, max_length=80)
    area: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=2000)
    manager_name: str = Field(min_length=1, max_length=80)
    manager_email: EmailStr
    manager_password: str = Field(min_length=8, max_length=128)
    phone: str = Field(default="", max_length=24)


def set_phone(db, studio_id, text, contact_name=None):
    """Téléphone du studio, réservé à l'administration. Renvoie le numéro nettoyé ; refuse un numéro invalide."""
    phone = clean_phone(text)
    if not phone:
        raise HTTPException(422, "badPhone")
    c = db.get(StudioContact, studio_id)
    if not c:
        c = StudioContact(studio_id=studio_id)
        db.add(c)
    c.phone = phone
    if contact_name:
        c.contact_name = contact_name.strip()[:80]
    return phone


@router.post("/admin/studios")
def add_studio(data: StudioIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    email = data.manager_email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(409, "eEmailUsed")
    studio = Studio(name=data.name.strip(), city=data.city.strip(), area=data.area.strip(),
                    description=data.description.strip(), payout_rate=settings.payout_rate)
    db.add(studio)
    db.flush()
    db.add(User(name=data.manager_name.strip(), email=email, password_hash=hash_password(data.manager_password),
                role="studio", studio_id=studio.id))
    if data.phone.strip():
        set_phone(db, studio.id, data.phone, data.manager_name)
    log(db, admin, "studio.create", studio.name)
    db.commit()
    return {"ok": True}


class ApproveIn(BaseModel):
    manager_name: str = Field(default="", max_length=80)
    area: str = Field(default="", max_length=120)


def studio_contact(db, studio_id):
    c = db.get(StudioContact, studio_id)
    managers = db.scalars(select(User.email).where(User.role == "studio", User.studio_id == studio_id).order_by(User.id)).all()
    return {"contact_name": c.contact_name if c else "", "phone": c.phone if c else "", "link": c.link if c else "",
            "managers": list(managers)}


class ManagerPasswordIn(BaseModel):
    password: str = Field(min_length=8, max_length=128)


@router.put("/admin/studios/{studio_id}/manager-password")
def set_manager_password(studio_id: int, data: ManagerPasswordIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """L'administration donne un nouveau mot de passe au gérant d'un studio qui a perdu le sien.

    Les liens de réinitialisation déjà envoyés au gérant cessent de fonctionner, puisqu'ils dépendent de l'ancien."""
    studio = db.get(Studio, studio_id)
    managers = db.scalars(select(User).where(User.role == "studio", User.studio_id == studio_id)).all()
    if not studio or not managers:
        raise HTTPException(404, "eGone")
    for user in managers:
        user.password_hash = hash_password(data.password)
    log(db, admin, "studio.password", studio.name)     # le mot de passe lui-même n'est jamais consigné
    db.commit()
    return {"ok": True, "managers": [u.email for u in managers]}


def application_detail(db, application_id):
    d = db.get(ApplicationDetail, application_id)
    if not d:   # demande reçue avant que le formulaire ne soit complété
        return {"kind": "studio", "contact_name": "", "phone": "", "area": "", "address": "", "lat": None, "lng": None,
                "link": "", "message": ""}
    return {"kind": d.kind, "contact_name": d.contact_name, "phone": d.phone, "area": d.area, "address": d.address,
            "lat": d.lat, "lng": d.lng, "link": d.link, "message": d.message}


@router.post("/admin/applications/{application_id}/approve")
def approve_application(application_id: int, data: ApproveIn, admin: User = Depends(admin_user),
                        db: Session = Depends(get_db)):
    """Valide une demande : crée le studio et le compte de son gérant avec un mot de passe provisoire.

    Le mot de passe n'est renvoyé qu'ici, une seule fois, pour être transmis au gérant."""
    application = db.get(StudioApplication, application_id)
    if not application or application.handled:
        raise HTTPException(404, "eGone")
    email = application.email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(409, "eEmailUsed")
    detail = db.get(ApplicationDetail, application_id)
    studio = Studio(name=application.name, city=application.city, area=data.area.strip() or (detail.area if detail else ""),
                    description="", payout_rate=settings.payout_rate)
    db.add(studio)
    db.flush()
    if detail:   # l'adresse, la position et le contact donnés dans la demande suivent le studio
        db.add(StudioPlace(studio_id=studio.id, address=detail.address, lat=detail.lat, lng=detail.lng))
        db.add(StudioContact(studio_id=studio.id, kind=detail.kind, contact_name=detail.contact_name, phone=detail.phone,
                             link=detail.link))
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    password = "".join(secrets.choice(alphabet) for _ in range(12))
    db.add(User(name=data.manager_name.strip() or (detail.contact_name if detail else "") or application.name, email=email, role="studio",
                studio_id=studio.id, password_hash=hash_password(password)))
    application.handled = True
    log(db, admin, "application.approve", f"{studio.name} ({email})")
    db.commit()
    return {"email": email, "password": password, "studio": studio.name}


class StudioPatch(BaseModel):
    active: bool | None = None
    payout_rate: float | None = Field(default=None, ge=0, le=1)


@router.patch("/admin/studios/{studio_id}")
def edit_studio(studio_id: int, data: StudioPatch, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    studio = db.get(Studio, studio_id)
    if not studio:
        raise HTTPException(404, "eGone")
    if data.active is not None:
        studio.is_active = data.active
    if data.payout_rate is not None:
        studio.payout_rate = data.payout_rate
    log(db, admin, "studio.edit", f"{studio.name} {data.model_dump(exclude_none=True)}")
    db.commit()
    return {"ok": True}


class CreditsIn(BaseModel):
    credits: int = Field(ge=1, le=100)


@router.patch("/admin/series/{series_id}")
def edit_series_credits(series_id: int, data: CreditsIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Gopass fixe le prix en crédits. Les réservations déjà faites gardent leur prix."""
    series = db.get(Series, series_id)
    if not series:
        raise HTTPException(404, "eGone")
    series.credits = data.credits
    for sess in db.scalars(select(ClassSession).where(ClassSession.series_id == series.id,
                                                      ClassSession.starts_at > now_local())).all():
        sess.credits = data.credits
    log(db, admin, "series.credits", f"{series.title} -> {data.credits}")
    db.commit()
    return {"ok": True}


class PlanIn(BaseModel):
    name_fr: str = Field(min_length=1, max_length=60)
    name_en: str = Field(min_length=1, max_length=60)
    name_ar: str = Field(min_length=1, max_length=60)
    desc_fr: str = Field(default="", max_length=200)
    desc_en: str = Field(default="", max_length=200)
    desc_ar: str = Field(default="", max_length=200)
    credits: int = Field(ge=1, le=1000)
    price_dzd: int = Field(ge=100, le=1000000)
    is_active: bool = True
    sort: int = 0


@router.post("/admin/plans")
def add_plan(data: PlanIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    db.add(Plan(**data.model_dump()))
    log(db, admin, "plan.create", data.name_fr)
    db.commit()
    return {"ok": True}


@router.put("/admin/plans/{plan_id}")
def edit_plan(plan_id: int, data: PlanIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    plan = db.get(Plan, plan_id)
    if not plan:
        raise HTTPException(404, "eGone")
    for key, value in data.model_dump().items():
        setattr(plan, key, value)
    log(db, admin, "plan.edit", f"{plan.name_fr} {plan.credits} cr / {plan.price_dzd} DA")
    db.commit()
    return {"ok": True}


@router.get("/admin/members")
def members(q: str = "", admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    query = select(User).where(User.role == "member", User.is_active)
    if q.strip():
        like = f"%{q.strip().lower()}%"
        query = query.where(or_(func.lower(User.email).like(like), func.lower(User.name).like(like)))
    rows = db.scalars(query.order_by(User.id.desc()).limit(50)).all()
    return [{"id": u.id, "name": u.name, "email": u.email, "credits": u.credits,
             "plan": u.plan.name_fr if u.plan else None} for u in rows]


class AdjustIn(BaseModel):
    delta: int = Field(ge=-1000, le=1000)
    reason: str = Field(min_length=3, max_length=200)


@router.post("/admin/members/{user_id}/credits")
def adjust(user_id: int, data: AdjustIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.id == user_id, User.role == "member").with_for_update())
    if not user or data.delta == 0 or user.credits + data.delta < 0:
        raise HTTPException(422, "badAdjust")
    logic.move_credits(db, user, data.delta, "Ajustement : " + data.reason.strip(), admin.id)
    log(db, admin, "credits.adjust", f"{user.email} {data.delta:+d} : {data.reason.strip()}")
    db.commit()
    return {"ok": True}


class CashIn(BaseModel):
    email: EmailStr
    plan_id: int


@router.post("/admin/payments/cash")
def cash(data: CashIn, tasks: BackgroundTasks, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.lower(), User.role == "member", User.is_active))
    plan = db.get(Plan, data.plan_id)
    if not user or not plan:
        raise HTTPException(404, "eNoMember")
    payment = Payment(user_id=user.id, plan_id=plan.id, amount=plan.price_dzd, credits=plan.credits, method="cash")
    db.add(payment)
    db.flush()
    logic.apply_payment(db, payment, admin.id)
    log(db, admin, "payment.cash", f"{user.email} {plan.name_fr} {plan.price_dzd} DA")
    db.commit()
    tasks.add_task(logic.send_mail, user.email, "paid", user.lang, plan=plan.name_fr, credits=plan.credits)
    return {"ok": True}


MONTH_RE = r"\d{4}-(0[1-9]|1[0-2])"


def all_statements(db, month):
    paid = {p.studio_id: p for p in db.scalars(select(Payout).where(Payout.month == month)).all()}
    out = []
    for studio in db.scalars(select(Studio).order_by(Studio.name)).all():
        st = logic.statement(db, studio, month)
        payout = paid.get(studio.id)
        out.append({"studio_id": studio.id, "studio": studio.name, "count": len(st["lines"]), "total": st["total"],
                    "paid_at": payout.paid_at.isoformat() if payout else None,
                    "paid_amount": payout.amount if payout else None})
    return out


@router.get("/admin/statements")
def statements(month: str, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    if not re.fullmatch(MONTH_RE, month):
        raise HTTPException(422, "month")
    return all_statements(db, month)


class PayoutIn(BaseModel):
    studio_id: int
    month: str


@router.post("/admin/payouts")
def mark_paid(data: PayoutIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Marque le reversement d'un mois comme réglé. Le montant est figé à ce moment-là."""
    studio = db.get(Studio, data.studio_id)
    if not studio or not re.fullmatch(MONTH_RE, data.month):
        raise HTTPException(404, "eGone")
    if db.scalar(select(Payout.id).where(Payout.studio_id == studio.id, Payout.month == data.month)):
        raise HTTPException(409, "ePaidAlready")
    total = logic.statement(db, studio, data.month)["total"]
    if total <= 0:
        raise HTTPException(422, "eNothingDue")
    db.add(Payout(studio_id=studio.id, month=data.month, amount=total, paid_by=admin.id))
    log(db, admin, "payout.paid", f"{studio.name} {data.month} {total} DA")
    db.commit()
    return {"ok": True}


@router.post("/admin/payouts/undo")
def unmark_paid(data: PayoutIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    payout = db.scalar(select(Payout).where(Payout.studio_id == data.studio_id, Payout.month == data.month))
    if not payout:
        raise HTTPException(404, "eGone")
    log(db, admin, "payout.undo", f"studio {data.studio_id} {data.month} {payout.amount} DA")
    db.delete(payout)
    db.commit()
    return {"ok": True}


class StudioEdit(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    city: str = Field(min_length=2, max_length=80)
    area: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=2000)
    payout_rate: float = Field(ge=0, le=1)
    phone: str | None = Field(default=None, max_length=24)     # absent ou vide : inchangé


@router.put("/admin/studios/{studio_id}")
def update_studio(studio_id: int, data: StudioEdit, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    studio = db.get(Studio, studio_id)
    if not studio:
        raise HTTPException(404, "eGone")
    studio.name, studio.city, studio.area = data.name.strip(), data.city.strip(), data.area.strip()
    studio.description, studio.payout_rate = data.description.strip(), data.payout_rate
    if data.phone and data.phone.strip():
        set_phone(db, studio.id, data.phone)
    log(db, admin, "studio.update", f"{studio.name} ({studio.city}) reversement {data.payout_rate:.0%}")
    db.commit()
    return {"ok": True}


@router.get("/admin/members/{user_id}")
def member_detail(user_id: int, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.id == user_id, User.role == "member"))
    if not user:
        raise HTTPException(404, "eGone")
    bookings = db.scalars(select(Booking).where(Booking.user_id == user.id).order_by(Booking.id.desc()).limit(100)).all()
    entries = db.scalars(select(CreditEntry).where(CreditEntry.user_id == user.id).order_by(CreditEntry.id.desc()).limit(100)).all()
    payments = db.scalars(select(Payment).where(Payment.user_id == user.id).order_by(Payment.id.desc()).limit(50)).all()
    return {"id": user.id, "name": user.name, "email": user.email, "credits": user.credits, "active": user.is_active,
            "plan": user.plan.name_fr if user.plan else None,
            "plan_expires": user.plan_expires_at.isoformat() if user.plan_expires_at else None,
            "since": user.created_at.isoformat(),
            "bookings": [out_booking(b) for b in bookings],
            "ledger": [{"delta": e.delta, "reason": e.reason, "at": e.created_at.isoformat()} for e in entries],
            "payments": [{"plan": p.plan.name_fr, "amount": p.amount, "method": p.method, "status": p.status,
                          "at": p.created_at.isoformat()} for p in payments]}


@router.get("/admin/logs")
def logs(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(AdminLog).order_by(AdminLog.id.desc()).limit(200)).all()
    return [{"at": r.created_at.isoformat(), "action": r.action, "detail": r.detail} for r in rows]


def csv_response(filename, header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(header)
    writer.writerows(rows)
    # BOM UTF-8 et point-virgule : le fichier s'ouvre correctement dans Excel en français.
    return RawResponse("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                       headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def safe_cell(value):
    """Neutralise les cellules qui commenceraient par un signe de formule dans un tableur."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


@router.get("/admin/export/members.csv")
def export_members(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(User).where(User.role == "member", User.is_active).order_by(User.id)).all()
    return csv_response("gopass-membres.csv", ["Nom", "E-mail", "Crédits", "Formule", "Fin de formule", "Inscrit le"],
                        [[safe_cell(u.name), safe_cell(u.email), u.credits, u.plan.name_fr if u.plan else "",
                          u.plan_expires_at.strftime("%Y-%m-%d") if u.plan_expires_at else "",
                          u.created_at.strftime("%Y-%m-%d")] for u in rows])


@router.get("/admin/export/payments.csv")
def export_payments(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Payment).order_by(Payment.id)).all()
    return csv_response("gopass-paiements.csv", ["Date", "Membre", "Formule", "Montant (DA)", "Crédits", "Moyen", "État"],
                        [[p.created_at.strftime("%Y-%m-%d %H:%M"), safe_cell(p.user.email), p.plan.name_fr, p.amount, p.credits,
                          "Espèces" if p.method == "cash" else "En ligne",
                          {"paid": "Payé", "pending": "En attente", "failed": "Échoué"}.get(p.status, p.status)] for p in rows])


@router.get("/admin/export/statements.csv")
def export_statements(month: str, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    if not re.fullmatch(MONTH_RE, month):
        raise HTTPException(422, "month")
    return csv_response(f"gopass-releves-{month}.csv", ["Studio", "Réservations dues", "Montant à reverser (DA)", "Réglé le"],
                        [[safe_cell(s["studio"]), s["count"], s["total"], (s["paid_at"] or "")[:10]] for s in all_statements(db, month)])


class HandledIn(BaseModel):
    kind: str
    id: int


@router.post("/admin/handled")
def handled(data: HandledIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    model = {"application": StudioApplication, "message": ContactMessage}.get(data.kind)
    row = db.get(model, data.id) if model else None
    if not row:
        raise HTTPException(404, "eGone")
    row.handled = True
    db.commit()
    return {"ok": True}


@router.get("/admin/ledger/{user_id}")
def ledger(user_id: int, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(CreditEntry).where(CreditEntry.user_id == user_id).order_by(CreditEntry.id.desc()).limit(100)).all()
    return [{"delta": e.delta, "reason": e.reason, "at": e.created_at.isoformat()} for e in rows]
