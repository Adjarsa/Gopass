"""Fonctions ajoutées après la première mise en ligne : liste d'attente, favoris, avis, photos,
position des studios, calendrier. Les règles sont dans logic.py."""
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import kpis as kpi_rules
from . import live as live_rules
from . import payouts as payout_rules
from . import demo as demo_rules
from . import logic
from .api import admin_user, current_user, log, out_me, out_studio, rule, set_phone, studio_user
from .core import (Booking, DeviceToken, Favorite, PriceGuide, Review, Series, Settlement, Studio, StudioBank, StudioContact, StudioDocument,
                   StudioMedia,
                   StudioPlace, User, get_db, now_local, settings)

router = APIRouter(prefix="/api")


def member(user: User = Depends(current_user)):
    if user.role != "member":
        raise HTTPException(403, "forbidden")
    return user


# ---------------------------------------------------------------- liste d'attente
@router.post("/sessions/{session_id}/waitlist")
def join_waitlist(session_id: int, user: User = Depends(member), db: Session = Depends(get_db)):
    rule(logic.join_waitlist, db, user.id, session_id)
    db.refresh(user)
    return out_me(db, user)


@router.delete("/sessions/{session_id}/waitlist")
def leave_waitlist(session_id: int, user: User = Depends(member), db: Session = Depends(get_db)):
    logic.leave_waitlist(db, user.id, session_id)
    return out_me(db, user)


# ---------------------------------------------------------------- favoris
class FavoriteIn(BaseModel):
    on: bool


@router.post("/studios/{studio_id}/favorite")
def favorite(studio_id: int, data: FavoriteIn, user: User = Depends(member), db: Session = Depends(get_db)):
    if not db.get(Studio, studio_id):
        raise HTTPException(404, "eGone")
    row = db.scalar(select(Favorite).where(Favorite.user_id == user.id, Favorite.studio_id == studio_id))
    if data.on and not row:
        db.add(Favorite(user_id=user.id, studio_id=studio_id))
    elif not data.on and row:
        db.delete(row)
    db.commit()
    return out_me(db, user)


# ---------------------------------------------------------------- fiche publique d'un studio et avis
def out_review(r, admin=False):
    data = {"id": r.id, "rating": r.rating, "comment": r.comment, "name": r.user.name.split(" ")[0], "at": r.created_at.isoformat()}
    if admin:
        data.update(studio=r.studio.name, email=r.user.email)
    return data


@router.get("/studios/{studio_id}")
def studio_detail(studio_id: int, db: Session = Depends(get_db)):
    studio = db.scalar(select(Studio).where(Studio.id == studio_id, Studio.is_active))
    if not studio:
        raise HTTPException(404, "eGone")
    discs = set(db.scalars(select(Series.discipline).where(Series.studio_id == studio.id, Series.is_active)).all())
    reviews = db.scalars(select(Review).where(Review.studio_id == studio.id).order_by(Review.id.desc()).limit(30)).all()
    return dict(out_studio(studio, discs), **logic.studio_extras(db, [studio.id])[studio.id],
                review_list=[out_review(r) for r in reviews])


class ReviewIn(BaseModel):
    booking_id: int
    rating: int = Field(ge=1, le=5)
    comment: str = Field(default="", max_length=600)


@router.post("/reviews")
def add_review(data: ReviewIn, user: User = Depends(member), db: Session = Depends(get_db)):
    rule(logic.add_review, db, user.id, data.booking_id, data.rating, data.comment)
    return out_me(db, user)


@router.get("/admin/reviews")
def admin_reviews(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Review).order_by(Review.id.desc()).limit(100)).all()
    return [out_review(r, admin=True) for r in rows]


@router.delete("/admin/reviews/{review_id}")
def delete_review(review_id: int, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    review = db.get(Review, review_id)
    if not review:
        raise HTTPException(404, "eGone")
    log(db, admin, "review.delete", f"{review.studio.name} {review.rating}/5 par {review.user.email}")
    db.delete(review)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- photo du studio
MAX_PHOTO = 700_000
SIGNATURES = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",), "image/webp": (b"RIFF",)}


async def save_photo(request: Request, db, studio_id):
    kind = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    declared = request.headers.get("content-length", "")
    if kind not in SIGNATURES or (declared.isdigit() and int(declared) > MAX_PHOTO):
        raise HTTPException(422, "ePhoto")
    data = b""
    async for chunk in request.stream():  # on arrête de lire dès que la limite est dépassée
        data += chunk
        if len(data) > MAX_PHOTO:
            raise HTTPException(422, "ePhoto")
    if not data.startswith(SIGNATURES[kind]) or (kind == "image/webp" and data[8:12] != b"WEBP"):
        raise HTTPException(422, "ePhoto")
    row = db.get(StudioMedia, studio_id)
    if row:
        row.content_type, row.data, row.updated_at = kind, data, now_local()
    else:
        db.add(StudioMedia(studio_id=studio_id, content_type=kind, data=data))
    db.commit()
    return {"ok": True}


@router.put("/studio/photo")
async def put_photo(request: Request, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    return await save_photo(request, db, user.studio_id)


@router.put("/admin/studios/{studio_id}/photo")
async def admin_put_photo(studio_id: int, request: Request, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    if not db.get(Studio, studio_id):
        raise HTTPException(404, "eGone")
    return await save_photo(request, db, studio_id)


@router.get("/studios/{studio_id}/photo")
def get_photo(studio_id: int, db: Session = Depends(get_db)):
    row = db.get(StudioMedia, studio_id)
    if not row:
        raise HTTPException(404, "eGone")
    # L'adresse de la photo change à chaque nouvel envoi (?v=…) : elle peut rester longtemps en cache.
    return RawResponse(row.data, media_type=row.content_type,
                       headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"})


# ---------------------------------------------------------------- fiche du studio : description, adresse, position
class ProfileIn(BaseModel):
    area: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=2000)
    address: str = Field(default="", max_length=200)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)


def save_profile(db, studio, data):
    studio.area, studio.description = data.area.strip(), data.description.strip()
    place = db.get(StudioPlace, studio.id)
    if not place:
        place = StudioPlace(studio_id=studio.id)
        db.add(place)
    both = data.lat is not None and data.lng is not None
    place.address, place.lat, place.lng = data.address.strip(), data.lat if both else None, data.lng if both else None


@router.put("/studio/profile")
def put_profile(data: ProfileIn, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    save_profile(db, db.get(Studio, user.studio_id), data)
    db.commit()
    return {"ok": True}


@router.put("/admin/studios/{studio_id}/profile")
def admin_put_profile(studio_id: int, data: ProfileIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    studio = db.get(Studio, studio_id)
    if not studio:
        raise HTTPException(404, "eGone")
    save_profile(db, studio, data)
    log(db, admin, "studio.profile", studio.name)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- fourchettes de prix conseillées
class GuideIn(BaseModel):
    discipline: str = Field(min_length=2, max_length=80)
    min: int = Field(ge=0, le=50000)
    max: int = Field(ge=0, le=50000)


@router.put("/admin/price-guides")
def set_price_guide(data: GuideIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Fourchette conseillée aux studios pour une discipline. 0 et 0 : pas de conseil. Elle informe, elle ne bloque pas.

    La discipline est un texte libre, comme côté studio : la fourchette vaut pour les cours qui portent ce nom.
    """
    discipline = logic.clean_discipline(db, data.discipline)
    if not discipline:
        raise HTTPException(422, "badDisc")
    row = db.get(PriceGuide, discipline)
    if data.min == 0 and data.max == 0:
        if row:
            db.delete(row)
        log(db, admin, "guide.remove", discipline)
    else:
        if data.min < 100 or data.max < data.min:
            raise HTTPException(422, "badGuide")
        if row:
            row.min_price, row.max_price = data.min, data.max
        else:
            db.add(PriceGuide(discipline=discipline, min_price=data.min, max_price=data.max))
        log(db, admin, "guide.set", f"{discipline} {data.min}-{data.max} DA")
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- indicateurs
@router.get("/admin/kpis")
def admin_kpis(days: int = 30, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    if days not in kpi_rules.PERIODS:
        raise HTTPException(422, "badPeriod")
    return kpi_rules.kpis(db, days)


@router.get("/admin/live")
def admin_live(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Situation à l'instant : interrogée toutes les 15 secondes par l'onglet « En direct »."""
    return live_rules.live(db)


# ---------------------------------------------------------------- disciplines écrites par les studios
class RenameIn(BaseModel):
    old: str = Field(min_length=1, max_length=80)
    new: str = Field(min_length=2, max_length=80)


@router.get("/admin/disciplines")
def studio_disciplines(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    return logic.studio_disciplines(db)


@router.put("/admin/disciplines")
def rename_discipline(data: RenameIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Renomme une discipline écrite par un studio. Si le nouveau nom existe déjà, les deux sont fusionnées."""
    new, merged = rule(logic.rename_discipline, db, data.old, data.new)
    log(db, admin, "discipline.merge" if merged else "discipline.rename", f"{data.old} → {new}")
    db.commit()
    return {"ok": True, "discipline": new, "merged": merged}


# ---------------------------------------------------------------- notifications push (applications)
class TokenIn(BaseModel):
    token: str = Field(min_length=20, max_length=400)
    platform: str = Field(default="", max_length=10)


@router.post("/push/token")
def save_token(data: TokenIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Rattache l'appareil à la personne connectée. Un appareil ne reçoit que pour un seul compte."""
    row = db.scalar(select(DeviceToken).where(DeviceToken.token == data.token))
    if row:
        row.user_id, row.platform, row.updated_at = user.id, data.platform, now_local()
    else:
        db.add(DeviceToken(user_id=user.id, token=data.token, platform=data.platform))
    db.commit()
    return {"ok": True}


@router.delete("/push/token")
def drop_token(data: TokenIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.scalar(select(DeviceToken).where(DeviceToken.token == data.token, DeviceToken.user_id == user.id))
    if row:
        db.delete(row)
        db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- calendrier
def ics_text(value):
    out = value.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
    return out.replace("\r", "").replace("\n", "\\n")


def ics_utc(local):
    return local.replace(tzinfo=ZoneInfo(settings.timezone)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@router.get("/bookings/{booking_id}/calendar.ics")
def calendar(booking_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    booking = db.scalar(select(Booking).where(Booking.id == booking_id, Booking.user_id == user.id))
    if not booking:
        raise HTTPException(404, "eGone")
    s = booking.session
    place = db.get(StudioPlace, s.studio_id)
    where = ", ".join(x for x in [s.studio.name, place.address if place else "", s.studio.area, s.studio.city] if x)
    end = s.starts_at + timedelta(minutes=s.duration)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Gopass//FR", "CALSCALE:GREGORIAN", "BEGIN:VEVENT",
             f"UID:gopass-{booking.id}@gopass", f"DTSTAMP:{ics_utc(now_local())}",
             f"DTSTART:{ics_utc(s.starts_at)}", f"DTEND:{ics_utc(end)}",
             f"SUMMARY:{ics_text(s.title)}", f"LOCATION:{ics_text(where)}",
             f"DESCRIPTION:{ics_text('Gopass ' + booking.code)}", "END:VEVENT", "END:VCALENDAR"]
    return RawResponse("\r\n".join(lines) + "\r\n", media_type="text/calendar; charset=utf-8",
                       headers={"Content-Disposition": f'attachment; filename="gopass-{booking.code}.ics"'})


# ---------------------------------------------------------------- virements aux studios, par périodes de 30 jours
@router.get("/admin/settlements")
def admin_settlements(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Virements à faire, prochains virements, virements faits et RIB de chaque studio."""
    return payout_rules.overview(db)


class SettleIn(BaseModel):
    studio_id: int
    period: int = Field(ge=1)                       # 1 = les 30 premiers jours du studio
    reference: str = Field(default="", max_length=80)


@router.post("/admin/settlements")
def settle(data: SettleIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Valide qu'un studio a été payé pour une période terminée. Le montant est figé à ce moment-là."""
    studio = db.get(Studio, data.studio_id)
    if not studio:
        raise HTTPException(404, "eGone")
    row = rule(payout_rules.pay, db, studio, data.period - 1, admin.id, data.reference)
    log(db, admin, "settlement.paid", f"{studio.name} période {data.period} {row.amount} DA")
    try:
        db.commit()
    except IntegrityError:                          # deux validations en même temps
        db.rollback()
        raise HTTPException(409, "ePaidAlready")
    return {"ok": True, "amount": row.amount}


class SettleUndoIn(BaseModel):
    studio_id: int
    period: int = Field(ge=1)


@router.post("/admin/settlements/undo")
def unsettle(data: SettleUndoIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    row = db.scalar(select(Settlement).where(Settlement.studio_id == data.studio_id, Settlement.period == data.period - 1))
    if not row:
        raise HTTPException(404, "eGone")
    log(db, admin, "settlement.undo", f"studio {data.studio_id} période {data.period} {row.amount} DA")
    db.delete(row)
    db.commit()
    return {"ok": True}


class BankIn(BaseModel):
    holder: str = Field(min_length=2, max_length=120)
    bank: str = Field(min_length=2, max_length=80)
    rib: str = Field(min_length=20, max_length=40)


@router.put("/admin/studios/{studio_id}/bank")
def admin_bank(studio_id: int, data: BankIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    studio = db.get(Studio, studio_id)
    if not studio:
        raise HTTPException(404, "eGone")
    row = payout_rules.save_bank(db, studio.id, data.holder, data.bank, data.rib)
    if not row:
        raise HTTPException(422, "badRib")
    log(db, admin, "studio.bank", studio.name)       # jamais le numéro dans le journal
    db.commit()
    return payout_rules.out_bank(row)


@router.get("/studio/bank")
def studio_bank(user: User = Depends(studio_user), db: Session = Depends(get_db)):
    return {"bank": payout_rules.out_bank(db.get(StudioBank, user.studio_id))}


@router.put("/studio/bank")
def studio_bank_save(data: BankIn, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    row = payout_rules.save_bank(db, user.studio_id, data.holder, data.bank, data.rib)
    if not row:
        raise HTTPException(422, "badRib")
    db.commit()
    return {"bank": payout_rules.out_bank(row)}


# ---------------------------------------------------------------- téléphone du studio (pour l'administration)
class PhoneIn(BaseModel):
    phone: str = Field(min_length=8, max_length=24)


@router.get("/studio/phone")
def studio_phone(user: User = Depends(studio_user), db: Session = Depends(get_db)):
    c = db.get(StudioContact, user.studio_id)
    return {"phone": c.phone if c else ""}


@router.put("/studio/phone")
def studio_phone_save(data: PhoneIn, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    phone = set_phone(db, user.studio_id, data.phone)
    db.commit()
    return {"phone": phone}


# ---------------------------------------------------------------- justificatifs du studio (registre de commerce, carte fiscale, RIB)
MAX_DOC = 5_000_000
DOC_SIGNATURES = dict(SIGNATURES, **{"application/pdf": (b"%PDF-",)})


async def save_document(request: Request, db, studio_id, kind):
    if kind not in payout_rules.DOC_KINDS:
        raise HTTPException(404, "eGone")
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    declared = request.headers.get("content-length", "")
    if ctype not in DOC_SIGNATURES or (declared.isdigit() and int(declared) > MAX_DOC):
        raise HTTPException(422, "eDoc")
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_DOC:
            raise HTTPException(422, "eDoc")
    if not data.startswith(DOC_SIGNATURES[ctype]) or (ctype == "image/webp" and data[8:12] != b"WEBP"):
        raise HTTPException(422, "eDoc")
    row = db.scalar(select(StudioDocument).where(StudioDocument.studio_id == studio_id, StudioDocument.kind == kind))
    if not row:
        row = StudioDocument(studio_id=studio_id, kind=kind)
        db.add(row)
    # un nouveau dépôt repart toujours en vérification
    row.content_type, row.data, row.size, row.status, row.note = ctype, data, len(data), "received", ""
    row.uploaded_at, row.reviewed_at, row.reviewed_by = now_local(), None, None
    db.commit()
    return {"documents": payout_rules.docs_out(payout_rules.docs_of(db, [studio_id]).get(studio_id))}


def send_document(db, studio_id, kind):
    row = db.scalar(select(StudioDocument).where(StudioDocument.studio_id == studio_id, StudioDocument.kind == kind))
    if not row:
        raise HTTPException(404, "eGone")
    # Fichier fourni par un tiers : jamais mis en cache, jamais interprété comme une page, aucun script.
    return RawResponse(row.data, media_type=row.content_type, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox", "Content-Disposition": f'inline; filename="gopass-{kind}-{studio_id}"'})


@router.get("/studio/documents")
def studio_documents(user: User = Depends(studio_user), db: Session = Depends(get_db)):
    return {"documents": payout_rules.docs_out(payout_rules.docs_of(db, [user.studio_id]).get(user.studio_id))}


@router.put("/studio/documents/{kind}")
async def studio_document_put(kind: str, request: Request, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    return await save_document(request, db, user.studio_id, kind)


@router.get("/studio/documents/{kind}/file")
def studio_document_file(kind: str, user: User = Depends(studio_user), db: Session = Depends(get_db)):
    return send_document(db, user.studio_id, kind)


@router.put("/admin/studios/{studio_id}/documents/{kind}")
async def admin_document_put(studio_id: int, kind: str, request: Request, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    if not db.get(Studio, studio_id):
        raise HTTPException(404, "eGone")
    return await save_document(request, db, studio_id, kind)


@router.get("/admin/studios/{studio_id}/documents/{kind}/file")
def admin_document_file(studio_id: int, kind: str, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    return send_document(db, studio_id, kind)


class ReviewDocIn(BaseModel):
    status: str
    note: str = Field(default="", max_length=200)


@router.post("/admin/studios/{studio_id}/documents/{kind}/review")
def admin_document_review(studio_id: int, kind: str, data: ReviewDocIn, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Vérifie ou refuse un justificatif. Un refus demande un motif, montré au studio."""
    row = db.scalar(select(StudioDocument).where(StudioDocument.studio_id == studio_id, StudioDocument.kind == kind))
    studio = db.get(Studio, studio_id)
    if not row or not studio:
        raise HTTPException(404, "eGone")
    note = " ".join(data.note.split())
    if data.status not in ("verified", "rejected") or (data.status == "rejected" and len(note) < 3):
        raise HTTPException(422, "eDocReview")
    row.status, row.note, row.reviewed_at, row.reviewed_by = data.status, note if data.status == "rejected" else "", now_local(), admin.id
    log(db, admin, "document." + data.status, f"{studio.name} {kind}")
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- comptes de démonstration
@router.post("/admin/demo")
def admin_demo(admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Crée ou remet à neuf les comptes de démonstration. Les mots de passe ne sont montrés qu'une fois."""
    accounts = demo_rules.create(db)
    log(db, admin, "demo.accounts", ", ".join(a["email"] for a in accounts))     # jamais les mots de passe
    db.commit()
    return {"accounts": accounts}
