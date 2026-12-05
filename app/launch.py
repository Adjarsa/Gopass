"""Pré-lancement : liste d'attente et annonce de l'ouverture.

Tant que le pré-lancement est activé, les visiteurs non connectés voient une page « Bientôt disponible » avec un
formulaire d'inscription ; les comptes existants (administration, studios, comptes de démonstration) se connectent
et voient le site complet. La création de compte membre est fermée. Le jour de l'ouverture, l'administration
envoie un e-mail à tous les inscrits, puis désactive le pré-lancement.
"""
import csv, io

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import logic
from .api import LANGS, _allowed, admin_user, clean_phone, log
from .core import AppSetting, LaunchBonus, LaunchSignup, SessionLocal, User, get_db, now_local, settings

router = APIRouter(prefix="/api")
KINDS = ("member", "studio")


def wa_number(text, code="+213"):
    """Numéro WhatsApp au format international (+213550123456), ou None.

    Accepte l'indicatif écrit (+213…, 00213…, +213 (0)550…) ; sans indicatif, le numéro local
    (0550…) prend celui choisi dans la liste, l'Algérie par défaut."""
    raw = str(text or "").replace("(0)", " ").strip()
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    phone = clean_phone(raw)
    if not phone:
        return None
    if not phone.startswith("+"):
        code = "+" + "".join(ch for ch in str(code) if ch.isdigit())
        if len(code) < 2:
            return None
        phone = code + phone.lstrip("0")
    digits = len(phone) - 1
    return phone if 8 <= digits <= 15 else None


def prelaunch_on(db):
    row = db.get(AppSetting, "prelaunch")
    return bool(row and row.value == "1")


class SignupIn(BaseModel):
    email: EmailStr
    city: str = Field(min_length=2, max_length=60)
    kind: str = "member"
    phone: str = Field(default="", max_length=30)       # WhatsApp, facultatif
    code: str = Field(default="+213", max_length=5)     # indicatif choisi, si le numéro n'en a pas
    lang: str = "fr"
    consent: bool


@router.post("/launch/signup")
def signup(data: SignupIn, request: Request, db: Session = Depends(get_db)):
    """Inscription à la liste d'attente. Une adresse déjà inscrite est mise à jour, sans erreur."""
    if not data.consent or data.kind not in KINDS:
        raise HTTPException(422, "required")
    ip = request.client.host if request.client else "?"
    if not _allowed("launch-ip:" + ip, 30):
        raise HTTPException(429, "eTooMany")
    email, city = data.email.lower(), " ".join(data.city.split())[:60]
    phone = None
    if data.phone.strip():
        phone = wa_number(data.phone, data.code)
        if not phone:
            raise HTTPException(422, "badPhone")
    row = db.scalar(select(LaunchSignup).where(LaunchSignup.email == email))
    if row:
        row.city, row.kind, row.lang = city, data.kind, data.lang if data.lang in LANGS else "fr"
        if phone:
            row.phone = phone
    else:
        db.add(LaunchSignup(email=email, city=city, kind=data.kind, phone=phone, lang=data.lang if data.lang in LANGS else "fr"))
    try:
        db.commit()
    except IntegrityError:          # deux envois simultanés de la même adresse
        db.rollback()
    return {"ok": True}


def _summary(db):
    rows = db.execute(select(LaunchSignup.city, LaunchSignup.kind, func.count()).group_by(LaunchSignup.city, LaunchSignup.kind)).all()
    cities = {}
    for city, kind, n in rows:
        key = city.casefold()
        c = cities.setdefault(key, {"city": city, "member": 0, "studio": 0})
        c[kind] = c.get(kind, 0) + n
    out = sorted(cities.values(), key=lambda c: -(c["member"] + c["studio"]))
    with_phone = db.scalar(select(func.count()).select_from(LaunchSignup).where(LaunchSignup.phone.is_not(None)))
    return {"total": sum(c["member"] + c["studio"] for c in out), "members": sum(c["member"] for c in out), "with_phone": with_phone,
            "studios": sum(c["studio"] for c in out), "cities": out,
            "to_notify": db.scalar(select(func.count()).select_from(LaunchSignup).where(LaunchSignup.notified_at.is_(None)))}


@router.get("/admin/launch")
def admin_launch(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    recent = db.scalars(select(LaunchSignup).order_by(LaunchSignup.created_at.desc()).limit(300)).all()
    first = db.scalars(select(LaunchSignup.id).order_by(LaunchSignup.created_at, LaunchSignup.id).limit(max(0, settings.launch_bonus_slots))).all()
    rank = {sid: i + 1 for i, sid in enumerate(first)}
    used = {b.signup_id: b.credits for b in db.scalars(select(LaunchBonus)).all()}
    return {"prelaunch": prelaunch_on(db), "mail": settings.mail_enabled, **_summary(db),
            "bonus": {"slots": settings.launch_bonus_slots, "rate": settings.launch_bonus_rate, "used": len(used)},
            "list": [{"id": r.id, "email": r.email, "phone": r.phone or "", "city": r.city, "kind": r.kind, "lang": r.lang,
                      "bonus_rank": rank.get(r.id), "bonus_credits": used.get(r.id),
                      "created_at": r.created_at.isoformat(timespec="minutes"),
                      "notified_at": r.notified_at.isoformat(timespec="minutes") if r.notified_at else None} for r in recent]}


class ToggleIn(BaseModel):
    on: bool


@router.put("/admin/launch/prelaunch")
def toggle(data: ToggleIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    row = db.get(AppSetting, "prelaunch") or AppSetting(key="prelaunch")
    row.value = "1" if data.on else "0"
    db.merge(row)
    log(db, admin, "launch.on" if data.on else "launch.off")
    db.commit()
    return {"prelaunch": data.on}


@router.get("/admin/launch.csv")
def export(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["email", "whatsapp", "ville", "profil", "langue", "inscrit le", "prevenu le"])
    for r in db.scalars(select(LaunchSignup).order_by(LaunchSignup.created_at)).all():
        w.writerow([r.email, r.phone or "", r.city, "studio" if r.kind == "studio" else "membre", r.lang, r.created_at.strftime("%Y-%m-%d %H:%M"),
                    r.notified_at.strftime("%Y-%m-%d %H:%M") if r.notified_at else ""])
    return RawResponse("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                       headers={"Content-Disposition": 'attachment; filename="gopass-liste-attente.csv"', "Cache-Control": "no-store"})


@router.delete("/admin/launch/{signup_id}")
def remove(signup_id: int, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    row = db.get(LaunchSignup, signup_id)
    if not row:
        raise HTTPException(404, "eGone")
    db.delete(row)
    log(db, admin, "launch.remove")          # jamais l'adresse dans le journal
    db.commit()
    return {"ok": True}


def send_announce(link):
    """Envoie l'annonce aux inscrits qui ne l'ont pas encore reçue. Une adresse n'est marquée prévenue que si l'envoi a réussi."""
    with SessionLocal() as db:
        ids = db.scalars(select(LaunchSignup.id).where(LaunchSignup.notified_at.is_(None)).order_by(LaunchSignup.id)).all()
        for sid in ids:
            row = db.get(LaunchSignup, sid)
            if row and row.notified_at is None and logic.send_mail(row.email, "launch", row.lang, link=link):
                row.notified_at = now_local()
                db.commit()


@router.post("/admin/launch/announce")
def announce(request: Request, tasks: BackgroundTasks, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    if not settings.mail_enabled:
        raise HTTPException(503, "eMailOff")
    n = db.scalar(select(func.count()).select_from(LaunchSignup).where(LaunchSignup.notified_at.is_(None)))
    link = (settings.public_url or str(request.base_url).rstrip("/")) + "/#compte"
    log(db, admin, "launch.announce", f"{n} inscrits à prévenir")
    db.commit()
    tasks.add_task(send_announce, link)
    return {"queued": n}
