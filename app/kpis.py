"""Indicateurs de l'administration : activité, argent et qualité sur une période, comparés à la période précédente."""
from datetime import timedelta

from sqlalchemy import func, select

from .core import Booking, ClassSession, Payment, Review, Studio, User, Waitlist, now_local, settings
from .logic import ACTIVE

PERIODS = (7, 30, 90)


def _rate(part, whole):
    return round(100 * part / whole) if whole else None


def _period(db, start, end, now, rates):
    """Chiffres d'une période [start, end). Les séances comptées sont celles qui ont déjà eu lieu."""
    paid = db.execute(select(func.count(), func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.status == "paid", Payment.paid_at >= start, Payment.paid_at < end)).one()
    new_members = db.scalar(select(func.count()).select_from(User).where(
        User.role == "member", User.created_at >= start, User.created_at < end))
    made = db.execute(select(Booking.status, func.count()).where(
        Booking.created_at >= start, Booking.created_at < end).group_by(Booking.status)).all()
    made = dict(made)
    bookings = sum(made.values())
    # --- séances passées de la période : présences, absences, annulations tardives, remplissage
    held_until = min(end, now)
    sessions = db.execute(select(ClassSession.id, ClassSession.studio_id, ClassSession.reference_price,
                                 ClassSession.gopass_spots).where(
        ClassSession.status == "open", ClassSession.starts_at >= start, ClassSession.starts_at < held_until)).all()
    by_id = {s.id: s for s in sessions}
    attended = no_show = late = taken = due = 0
    if by_id:
        rows = db.execute(select(Booking.session_id, Booking.status, Booking.refunded).where(
            Booking.session_id.in_(by_id))).all()
        for session_id, status, refunded in rows:
            s = by_id[session_id]
            owed = round(s.reference_price * rates.get(s.studio_id, settings.payout_rate))
            if status == "attended":
                attended += 1; taken += 1; due += owed
            elif status == "booked":
                no_show += 1; taken += 1; due += owed
            elif status == "cancelled" and not refunded:
                late += 1; due += owed
    spots = sum(s.gopass_spots for s in sessions)
    return {
        "revenue": int(paid[1]), "payments": paid[0], "due": due, "margin": int(paid[1]) - due,
        "new_members": new_members, "bookings": bookings, "cancelled": made.get("cancelled", 0),
        "cancel_rate": _rate(made.get("cancelled", 0), bookings),
        "sessions": len(sessions), "attended": attended, "no_show": no_show, "late_cancel": late,
        "attendance_rate": _rate(attended, attended + no_show), "fill_rate": _rate(taken, spots),
    }


def kpis(db, days):
    now = now_local()
    end = now
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    prev_start = start - timedelta(days=days)
    studios = db.execute(select(Studio.id, Studio.name, Studio.payout_rate, Studio.is_active)).all()
    rates = {s.id: s.payout_rate for s in studios}
    names = {s.id: s.name for s in studios}

    # --- réservations par jour (par semaine au-delà de 31 jours) et classements
    rows = db.execute(select(Booking.created_at, ClassSession.studio_id, ClassSession.discipline)
                      .join(ClassSession, ClassSession.id == Booking.session_id)
                      .where(Booking.created_at >= start, Booking.created_at < end)).all()
    step = 7 if days > 31 else 1
    buckets = []
    day = start
    while day < end:
        last = min(day + timedelta(days=step - 1), now)
        buckets.append({"from": day.strftime("%Y-%m-%d"), "to": last.strftime("%Y-%m-%d"), "bookings": 0})
        day += timedelta(days=step)
    by_studio, by_disc = {}, {}
    for created, studio_id, discipline in rows:
        i = min((created - start).days // step, len(buckets) - 1)
        buckets[i]["bookings"] += 1
        by_studio[studio_id] = by_studio.get(studio_id, 0) + 1
        by_disc[discipline] = by_disc.get(discipline, 0) + 1

    def top(counts, label):
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], str(label(kv[0]))))[:5]
        return [{"name": label(k), "bookings": n} for k, n in ranked]

    # --- par établissement : présence, note et montant à reverser sur la période
    held = db.execute(select(ClassSession.id, ClassSession.studio_id, ClassSession.reference_price).where(
        ClassSession.status == "open", ClassSession.starts_at >= start, ClassSession.starts_at < now)).all()
    per = {}
    if held:
        info = {h.id: h for h in held}
        for session_id, status, refunded in db.execute(select(Booking.session_id, Booking.status, Booking.refunded).where(
                Booking.session_id.in_(info))).all():
            h = info[session_id]
            row = per.setdefault(h.studio_id, {"attended": 0, "no_show": 0, "due": 0})
            owed = round(h.reference_price * rates.get(h.studio_id, settings.payout_rate))
            if status == "attended":
                row["attended"] += 1; row["due"] += owed
            elif status == "booked":
                row["no_show"] += 1; row["due"] += owed
            elif status == "cancelled" and not refunded:
                row["due"] += owed
    notes = {sid: round(float(avg), 1) for sid, avg in db.execute(select(Review.studio_id, func.avg(Review.rating)).group_by(Review.studio_id)).all()}
    areas = dict(db.execute(select(Studio.id, Studio.area)).all())
    ranked = sorted(set(by_studio) | set(per), key=lambda k: (-by_studio.get(k, 0), names.get(k, "")))[:8]
    studio_table = [{"name": names.get(k, ""), "area": areas.get(k) or "", "bookings": by_studio.get(k, 0),
                     "attendance_rate": _rate(per.get(k, {}).get("attended", 0), per.get(k, {}).get("attended", 0) + per.get(k, {}).get("no_show", 0)),
                     "rating": notes.get(k), "due": per.get(k, {}).get("due", 0)} for k in ranked]

    # --- situation à l'instant
    credits = db.scalar(select(func.coalesce(func.sum(User.credits), 0)).where(User.role == "member", User.is_active))
    upcoming = db.execute(select(func.count(), func.coalesce(func.sum(ClassSession.gopass_spots), 0)).where(
        ClassSession.status == "open", ClassSession.starts_at > now)).one()
    booked_ahead = db.scalar(select(func.count()).select_from(Booking).join(ClassSession, ClassSession.id == Booking.session_id)
                             .where(Booking.status.in_(ACTIVE), ClassSession.status == "open", ClassSession.starts_at > now))
    rating = db.execute(select(func.count(), func.avg(Review.rating))).one()
    now_state = {
        "members": db.scalar(select(func.count()).select_from(User).where(User.role == "member", User.is_active)),
        "subscribers": db.scalar(select(func.count()).select_from(User).where(
            User.role == "member", User.is_active, User.plan_expires_at > now)),
        "studios": sum(1 for s in studios if s.is_active),
        "credits": int(credits), "credits_value": int(credits) * settings.credit_value,
        # ce que Gopass reverserait au plus aux studios si tous ces crédits étaient utilisés
        "credits_payout": round(int(credits) * settings.credit_value * settings.payout_rate),
        "upcoming_sessions": upcoming[0], "upcoming_spots": int(upcoming[1]), "upcoming_booked": booked_ahead,
        "waiting": db.scalar(select(func.count()).select_from(Waitlist).join(ClassSession, ClassSession.id == Waitlist.session_id)
                             .where(ClassSession.starts_at > now)),
        "reviews": rating[0], "rating": round(float(rating[1]), 1) if rating[1] is not None else None,
    }
    return {"days": days, "from": start.strftime("%Y-%m-%d"), "to": now.strftime("%Y-%m-%d"), "step": step,
            "period": _period(db, start, end, now, rates), "previous": _period(db, prev_start, start, now, rates),
            "now": now_state, "series": buckets,
            "top_studios": top(by_studio, lambda k: names.get(k, "")), "studio_table": studio_table, "top_disciplines": top(by_disc, lambda k: k)}
