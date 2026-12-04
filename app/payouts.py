"""Reversements aux studios par périodes de 30 jours.

Chaque studio a son propre calendrier : la période 1 commence le jour de sa création sur Gopass (sa date de début),
la période 2 trente jours plus tard, et ainsi de suite. Une période terminée qui contient des réservations dues
(présences, absences, annulations tardives) donne lieu à un virement, à faire à la date d'échéance :
fin de période + PAYOUT_DELAY_DAYS. Une période sans rien de dû ne demande aucune action.
"""
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import logic
from .core import (Booking, ClassSession, PushSent, SessionLocal, Settlement, Studio, StudioBank, StudioContact,
                   StudioDocument, now_local, settings)

PERIOD_DAYS = 30
DOC_KINDS = ("rc", "nif", "rib")
DOC_REQUIRED = "rc"     # aucun virement tant que ce justificatif n'est pas vérifié


def docs_of(db, studio_ids=None):
    """État des justificatifs par studio, sans le contenu des fichiers."""
    q = select(StudioDocument.studio_id, StudioDocument.kind, StudioDocument.status, StudioDocument.note,
               StudioDocument.content_type, StudioDocument.size, StudioDocument.uploaded_at, StudioDocument.reviewed_at)
    if studio_ids is not None:
        q = q.where(StudioDocument.studio_id.in_(studio_ids))
    out = {}
    for sid, kind, status, note, ctype, size, up, rev in db.execute(q).all():
        out.setdefault(sid, {})[kind] = {"status": status, "note": note, "pdf": ctype == "application/pdf", "size": size,
                                         "uploaded_at": up.isoformat(timespec="minutes"),
                                         "reviewed_at": rev.isoformat(timespec="minutes") if rev else None}
    return out


def docs_out(found):
    return {k: (found or {}).get(k) for k in DOC_KINDS}


def verified(found):
    return bool((found or {}).get(DOC_REQUIRED) and found[DOC_REQUIRED]["status"] == "verified")
SOON_DAYS = 7


def start_of(studio):
    return studio.created_at.replace(hour=0, minute=0, second=0, microsecond=0)


def bounds(studio, period):
    start = start_of(studio) + timedelta(days=PERIOD_DAYS * period)
    return start, start + timedelta(days=PERIOD_DAYS)


def period_at(studio, moment):
    return max(0, (moment - start_of(studio)).days // PERIOD_DAYS)


def due_date(end):
    return end + timedelta(days=settings.payout_delay_days)


def clean_rib(text):
    """20 chiffres, espaces, points et tirets retirés. None si ce n'est pas un RIB."""
    digits = "".join(ch for ch in (text or "") if ch not in " .- ")
    return digits if len(digits) == 20 and digits.isascii() and digits.isdigit() else None


def out_bank(bank):
    return {"holder": bank.holder, "bank": bank.bank, "rib": bank.rib, "updated_at": bank.updated_at.isoformat(timespec="minutes")} if bank else None


def _period_out(studio, period, count, amount, now):
    start, end = bounds(studio, period)
    due = due_date(end)
    return {"period": period + 1, "from": start.strftime("%Y-%m-%d"), "to": (end - timedelta(days=1)).strftime("%Y-%m-%d"),
            "due_date": due.strftime("%Y-%m-%d"), "late_days": max(0, (now.date() - due.date()).days),
            "days_left": max(0, (due.date() - now.date()).days), "count": count, "amount": amount}


def overview(db, now=None):
    """Tout ce que l'administration doit savoir : virements à faire, prochains virements, virements faits, RIB.
    Deux requêtes sur les réservations et les règlements, quel que soit le nombre de studios."""
    now = now or now_local()
    studios = db.scalars(select(Studio).order_by(Studio.name)).all()
    banks = {b.studio_id: b for b in db.scalars(select(StudioBank)).all()}
    phones = {c.studio_id: c.phone for c in db.scalars(select(StudioContact)).all()}
    docs = docs_of(db)
    paid = {}
    for s in db.scalars(select(Settlement)).all():
        paid.setdefault(s.studio_id, {})[s.period] = s
    current = {s.id: period_at(s, now) for s in studios}
    # Première période non réglée de chaque studio : on ne relit pas les réservations déjà réglées avant elle.
    first_open = {}
    for s in studios:
        done = paid.get(s.id, {})
        first_open[s.id] = next(p for p in range(current[s.id] + 1) if p not in done)
    by_id = {s.id: s for s in studios}
    totals = {}
    if studios:
        lower = min(bounds(s, first_open[s.id])[0] for s in studios)
        rows = db.execute(select(ClassSession.studio_id, ClassSession.starts_at, ClassSession.reference_price, Booking.status, Booking.refunded)
                          .join(ClassSession, ClassSession.id == Booking.session_id)
                          .where(ClassSession.starts_at >= lower, Booking.status.in_(("attended", "booked", "cancelled")))).all()
        for studio_id, starts_at, ref, status, refunded in rows:
            s = by_id.get(studio_id)
            if not s or (status == "booked" and starts_at >= now) or (status == "cancelled" and refunded):
                continue
            period = (starts_at - start_of(s)).days // PERIOD_DAYS
            if period < first_open[studio_id] or period > current[studio_id] or period in paid.get(studio_id, {}):
                continue
            t = totals.setdefault((studio_id, period), [0, 0])
            t[0] += 1
            t[1] += round(ref * s.payout_rate)

    out, due_all, next_all = [], [], []
    for s in studios:
        cur = current[s.id]
        due = [_period_out(s, p, *totals[(s.id, p)], now) for p in range(first_open[s.id], cur) if totals.get((s.id, p), [0, 0])[1] > 0]
        now_p = _period_out(s, cur, *totals.get((s.id, cur), [0, 0]), now)
        bank = out_bank(banks.get(s.id))
        row = {"studio_id": s.id, "studio": s.name, "city": s.city, "active": s.is_active, "rate": s.payout_rate,
               "start": start_of(s).strftime("%Y-%m-%d"), "bank": bank, "phone": phones.get(s.id, ""), "docs": docs_out(docs.get(s.id)),
               "verified": verified(docs.get(s.id)), "due": due, "current": now_p}
        out.append(row)
        for d in due:
            due_all.append(dict(d, studio_id=s.id, studio=s.name, bank=bank, phone=phones.get(s.id, ""), verified=row["verified"]))
        if now_p["amount"] > 0:
            next_all.append(dict(now_p, studio_id=s.id, studio=s.name, has_bank=bool(bank)))
    due_all.sort(key=lambda d: (d["due_date"], d["studio"].casefold()))
    next_all.sort(key=lambda d: (d["due_date"], d["studio"].casefold()))
    history = db.scalars(select(Settlement).order_by(Settlement.paid_at.desc()).limit(60)).all()
    done = [{"studio_id": h.studio_id, "studio": by_id[h.studio_id].name if h.studio_id in by_id else "", "period": h.period + 1,
             "from": h.period_start.strftime("%Y-%m-%d"), "to": (h.period_end - timedelta(days=1)).strftime("%Y-%m-%d"),
             "amount": h.amount, "count": h.count, "reference": h.reference, "paid_at": h.paid_at.isoformat(timespec="minutes")} for h in history]
    return {"as_of": now.isoformat(timespec="seconds"), "period_days": PERIOD_DAYS, "delay_days": settings.payout_delay_days,
            "studios": out, "due": due_all, "next": next_all, "paid": done,
            "summary": {"due_count": len(due_all), "due_total": sum(d["amount"] for d in due_all),
                        "late_count": sum(1 for d in due_all if d["late_days"] > 0),
                        "no_bank": sum(1 for d in due_all if not d["bank"]),
                        "soon_count": sum(1 for d in next_all if d["days_left"] <= SOON_DAYS),
                        "soon_total": sum(d["amount"] for d in next_all if d["days_left"] <= SOON_DAYS),
                        "missing_bank": [s["studio"] for s in out if s["active"] and not s["bank"]],
                        "missing_phone": [s["studio"] for s in out if s["active"] and not s["phone"]],
                        "to_review": sum(1 for s in out for d in s["docs"].values() if d and d["status"] == "received"),
                        "blocked": sum(1 for d in due_all if not d["verified"])}}


def pay(db, studio, period, admin_id, reference=""):
    """Valide le virement d'une période terminée. Le montant est recalculé et figé. Renvoie le règlement."""
    now = now_local()
    if period < 0 or period >= period_at(studio, now):
        raise logic.RuleError("ePeriodOpen", 422)
    if db.scalar(select(Settlement.id).where(Settlement.studio_id == studio.id, Settlement.period == period)):
        raise logic.RuleError("ePaidAlready", 409)
    start, end = bounds(studio, period)
    st = logic.statement_range(db, studio, start, end)
    if st["total"] <= 0:
        raise logic.RuleError("eNothingDue", 422)
    if not verified(docs_of(db, [studio.id]).get(studio.id)):
        raise logic.RuleError("eDocMissing", 422)
    row = Settlement(studio_id=studio.id, period=period, period_start=start, period_end=end, amount=st["total"],
                     count=len(st["lines"]), reference=" ".join((reference or "").split())[:80], paid_by=admin_id, paid_at=now)
    db.add(row)
    return row


def studio_view(db, studio):
    """Ce que voit le studio : sa période en cours, puis ses périodes terminées et leur règlement."""
    now = now_local()
    cur = period_at(studio, now)
    paid = {s.period: s for s in db.scalars(select(Settlement).where(Settlement.studio_id == studio.id)).all()}
    start, end = bounds(studio, cur)
    st = logic.statement_range(db, studio, start, end)
    st.update(_period_out(studio, cur, len(st["lines"]), st["total"], now), paid_at=None)
    history = []
    for p in range(cur - 1, max(-1, cur - 13), -1):
        if p in paid:
            row = _period_out(studio, p, paid[p].count, paid[p].amount, now)
            row.update(paid_at=paid[p].paid_at.isoformat(timespec="minutes"), reference=paid[p].reference)
        else:
            s, e = bounds(studio, p)
            past = logic.statement_range(db, studio, s, e)
            row = dict(_period_out(studio, p, len(past["lines"]), past["total"], now), paid_at=None, reference="")
        if row["amount"] > 0:
            history.append(row)
    st["history"] = history
    return st


def notify_due():
    """E-mail à l'administration quand un virement devient à faire. Une seule fois par période, et seulement si l'envoi a marché."""
    if not (settings.mail_enabled and settings.admin_email):
        return 0
    with SessionLocal() as db:
        today = now_local().strftime("%Y-%m-%d")
        fresh = []
        for d in overview(db)["due"]:
            ref = f"{d['studio_id']}:{d['period']}"
            if d["due_date"] <= today and not db.scalar(select(PushSent.id).where(PushSent.kind == "payout_due", PushSent.ref == ref)):
                fresh.append((ref, d))
        if not fresh:
            return 0
        lines = "\n".join(f"- {d['studio']} : {d['amount']} DA, période du {d['from']} au {d['to']}, à virer le {d['due_date']}"
                          + ("" if d["bank"] else " (RIB manquant)") for _, d in fresh)
        link = (settings.public_url or "") + "/#admin"
        if not logic.send_mail(settings.admin_email, "payout_due", "fr", lines=lines, link=link):
            return 0
        try:
            for ref, _ in fresh:
                db.add(PushSent(kind="payout_due", ref=ref))
            db.commit()
        except IntegrityError:      # un autre serveur vient de l'envoyer aussi
            db.rollback()
        return len(fresh)


def save_bank(db, studio_id, holder, bank, rib):
    """Enregistre ou remplace les coordonnées bancaires d'un studio. Renvoie None si le RIB n'a pas 20 chiffres."""
    digits = clean_rib(rib)
    holder, bank = " ".join((holder or "").split())[:120], " ".join((bank or "").split())[:80]
    if not digits or len(holder) < 2 or len(bank) < 2:
        return None
    row = db.get(StudioBank, studio_id)
    if row:
        row.holder, row.bank, row.rib, row.updated_at = holder, bank, digits, now_local()
    else:
        row = StudioBank(studio_id=studio_id, holder=holder, bank=bank, rib=digits)
        db.add(row)
    return row
