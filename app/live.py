"""Situation en direct pour l'administration : l'argent acquis, les séances du jour, les taux et le fil d'activité.

Règle d'encaissement : une réservation est acquise dès que la séance commence dans moins de 12 h
(CANCEL_HOURS). À partir de là, le membre ne peut plus être remboursé et le studio sera payé,
que le membre vienne ou non. Restent « en attente » les réservations encore annulables gratuitement.

La valeur d'une réservation est le nombre de crédits dépensés multiplié par le prix moyen du crédit
vendu (encaissements payés ÷ crédits achetés). Le reversement au studio est son taux × le tarif de
référence de la séance. La marge Gopass est la différence.
"""
from datetime import timedelta

from sqlalchemy import func, select

from .core import (Booking, Cancellation, ClassSession, Payment, Plan, Studio, StudioApplication, User, now_local,
                   settings)

BUCKETS = ("free", "locked", "live", "no_show", "attended", "late")
EARNED = ("locked", "live", "no_show", "attended", "late")
FEED_HOURS = 48
FEED_SIZE = 50


def _rate(part, whole):
    return round(100 * part / whole) if whole else None


def city_key(name):
    """« Alger », « alger » et « Alger  » sont la même ville."""
    return " ".join((name or "").split()).casefold()


def credit_price(db):
    """Prix moyen payé pour un crédit, toutes formules confondues. Tarif de base tant que rien n'est vendu."""
    amount, credits = db.execute(select(func.coalesce(func.sum(Payment.amount), 0), func.coalesce(func.sum(Payment.credits), 0))
                                 .where(Payment.status == "paid")).one()
    return amount / credits if credits else float(settings.credit_value)


def state(status, refunded, starts_at, duration, now):
    """Où en est une réservation par rapport à l'encaissement. None : ne compte plus (remboursée)."""
    if status == "attended":
        return "attended"
    if status == "cancelled":
        return None if refunded else "late"
    if status != "booked":
        return None
    if starts_at - now > timedelta(hours=settings.cancel_hours):
        return "free"
    if starts_at > now:
        return "locked"
    if starts_at + timedelta(minutes=duration) > now:
        return "live"
    return "no_show"


class Tally:
    """Additionne des réservations par état, avec leur valeur, le reversement et le nombre de crédits."""

    def __init__(self):
        self.b = {k: {"n": 0, "credits": 0, "revenue": 0.0, "payout": 0} for k in BUCKETS}
        self.cancel_free = 0
        self.spots = 0
        self.sessions = set()

    def add(self, st, credits, revenue, payout):
        row = self.b[st]
        row["n"] += 1; row["credits"] += credits; row["revenue"] += revenue; row["payout"] += payout

    def merge(self, other):
        for k in BUCKETS:
            for f in ("n", "credits", "revenue", "payout"):
                self.b[k][f] += other.b[k][f]
        self.cancel_free += other.cancel_free
        self.spots += other.spots
        self.sessions |= other.sessions

    def out(self):
        b = {k: {"n": v["n"], "credits": v["credits"], "revenue": round(v["revenue"]), "payout": v["payout"],
                 "margin": round(v["revenue"]) - v["payout"]} for k, v in self.b.items()}
        earned = {f: sum(b[k][f] for k in EARNED) for f in ("n", "credits", "revenue", "payout")}
        earned["margin"] = earned["revenue"] - earned["payout"]
        earned["margin_rate"] = _rate(earned["margin"], earned["revenue"])
        done = b["attended"]["n"] + b["no_show"]["n"]
        made = sum(b[k]["n"] for k in BUCKETS) + self.cancel_free
        taken = sum(b[k]["n"] for k in ("free", "locked", "live", "no_show", "attended"))
        return {"buckets": b, "earned": earned, "pending": b["free"], "sessions": len(self.sessions), "spots": self.spots,
                "taken": taken, "cancel_free": self.cancel_free, "bookings": made,
                "rates": {"fill": _rate(taken, self.spots), "attendance": _rate(b["attended"]["n"], done),
                          "no_show": _rate(b["no_show"]["n"], done), "late_cancel": _rate(b["late"]["n"], made),
                          "free_cancel": _rate(self.cancel_free, made), "margin": earned["margin_rate"]}}


def _geo_row(tally):
    o = tally.out()
    b, e = o["buckets"], o["earned"]
    return {"sessions": o["sessions"], "spots": o["spots"], "taken": o["taken"], "fill": o["rates"]["fill"],
            "attendance": o["rates"]["attendance"], "attended": b["attended"]["n"], "no_show": b["no_show"]["n"],
            "late": b["late"]["n"], "revenue": e["revenue"], "payout": e["payout"], "margin": e["margin"],
            "margin_rate": e["margin_rate"], "pending": o["pending"]["revenue"]}


def breakdown(groups, studios):
    """Par studio puis par ville, pour chaque période : mêmes règles que les totaux."""
    out = {}
    order = lambda r: (-r["revenue"], -r["taken"], r["name"].casefold())
    for scope, per in groups.items():
        rows, cities = [], {}
        for studio_id, tally in per.items():
            s = studios.get(studio_id)
            city = " ".join((s.city if s else "").split()) or "Ville non indiquée"
            key = city_key(city)
            rows.append(dict(_geo_row(tally), id=studio_id, name=s.name if s else "", city=city, key=key))
            c = cities.setdefault(key, {"name": city, "tally": Tally(), "studios": 0})
            c["tally"].merge(tally)
            c["studios"] += 1
        out[scope] = {"studios": sorted(rows, key=order),
                      "cities": sorted((dict(_geo_row(c["tally"]), name=c["name"], key=k, studios=c["studios"])
                                        for k, c in cities.items()), key=order)}
    return out


def live(db):
    now = now_local()
    lock = timedelta(hours=settings.cancel_hours)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)
    month = today.replace(day=1)
    next_month = (month + timedelta(days=32)).replace(day=1)
    horizon = max(next_month, now + timedelta(days=settings.window_days + 1))
    price = credit_price(db)
    studios = {s.id: s for s in db.execute(select(Studio.id, Studio.name, Studio.payout_rate, Studio.city, Studio.is_active)).all()}

    def payout_of(studio_id, ref):
        s = studios.get(studio_id)
        return round(ref * (s.payout_rate if s else settings.payout_rate))

    # Toutes les séances ouvertes du mois et de la semaine à venir, puis leurs réservations : deux requêtes.
    sessions = db.execute(select(ClassSession.id, ClassSession.studio_id, ClassSession.title, ClassSession.discipline,
                                 ClassSession.starts_at, ClassSession.duration, ClassSession.gopass_spots,
                                 ClassSession.reference_price)
                          .where(ClassSession.status == "open", ClassSession.starts_at >= month,
                                 ClassSession.starts_at < horizon)).all()
    by_id = {s.id: s for s in sessions}
    bookings = db.execute(select(Booking.session_id, Booking.status, Booking.refunded, Booking.credits)
                          .where(Booking.session_id.in_(by_id))).all() if by_id else []

    scopes = {"today": Tally(), "month": Tally(), "week": Tally()}
    groups = {"today": {}, "month": {}}     # période -> studio -> Tally
    def scopes_of(s):
        out = []
        if today <= s.starts_at < tomorrow:
            out.append("today")
        if s.starts_at < next_month:
            out.append("month")
        if now <= s.starts_at < now + timedelta(days=settings.window_days):
            out.append("week")
        return out

    for s in sessions:
        for name in scopes_of(s):
            targets = [scopes[name]] + ([groups[name].setdefault(s.studio_id, Tally())] if name in groups else [])
            for t in targets:
                t.spots += s.gopass_spots
                t.sessions.add(s.id)

    per_session = {}
    for session_id, status, refunded, credits in bookings:
        s = by_id[session_id]
        st = state(status, refunded, s.starts_at, s.duration, now)
        targets = []
        for name in scopes_of(s):
            targets.append(scopes[name])
            if name in groups:
                targets.append(groups[name][s.studio_id])
        if status == "cancelled" and refunded:
            for t in targets:
                t.cancel_free += 1
        if not st:
            continue
        revenue, payout = credits * price, payout_of(s.studio_id, s.reference_price)
        for t in targets:
            t.add(st, credits, revenue, payout)
        row = per_session.setdefault(session_id, Tally())
        row.add(st, credits, revenue, payout)

    # --- séances d'aujourd'hui et des prochaines 24 h
    board = []
    for s in sorted((s for s in sessions if today <= s.starts_at < now + timedelta(hours=24)), key=lambda s: (s.starts_at, s.id)):
        t = per_session.get(s.id) or Tally()
        o = t.out()["buckets"]
        end = s.starts_at + timedelta(minutes=s.duration)
        phase = "free" if s.starts_at - now > lock else "locked" if s.starts_at > now else "live" if end > now else "done"
        earned = sum(o[k]["revenue"] for k in EARNED)
        due = sum(o[k]["payout"] for k in EARNED)
        board.append({"id": s.id, "at": s.starts_at.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes"),
                      "lock_at": (s.starts_at - lock).isoformat(timespec="minutes"), "phase": phase,
                      "title": s.title, "studio": studios[s.studio_id].name if s.studio_id in studios else "",
                      "spots": s.gopass_spots, "taken": sum(o[k]["n"] for k in ("free", "locked", "live", "no_show", "attended")),
                      "attended": o["attended"]["n"], "no_show": o["no_show"]["n"], "late": o["late"]["n"],
                      "waiting_check": o["live"]["n"] + o["locked"]["n"], "free": o["free"]["n"],
                      "revenue": earned, "payout": due, "margin": earned - due,
                      "pending": o["free"]["revenue"]})

    # --- trésorerie et membres
    def paid_since(start):
        n, amount, credits = db.execute(select(func.count(), func.coalesce(func.sum(Payment.amount), 0),
                                               func.coalesce(func.sum(Payment.credits), 0))
                                        .where(Payment.status == "paid", Payment.paid_at >= start)).one()
        return {"n": n, "amount": int(amount), "credits": int(credits)}

    cash_today, cash_month = paid_since(today), paid_since(month)
    outstanding = int(db.scalar(select(func.coalesce(func.sum(User.credits), 0)).where(User.role == "member", User.is_active)))
    members = {
        "active": db.scalar(select(func.count()).select_from(User).where(User.role == "member", User.is_active)),
        "subscribers": db.scalar(select(func.count()).select_from(User).where(
            User.role == "member", User.is_active, User.plan_expires_at > now)),
        "expiring": db.scalar(select(func.count()).select_from(User).where(
            User.role == "member", User.is_active, User.plan_expires_at > now, User.plan_expires_at <= now + timedelta(days=7))),
        "new_today": db.scalar(select(func.count()).select_from(User).where(User.role == "member", User.created_at >= today)),
        "new_month": db.scalar(select(func.count()).select_from(User).where(User.role == "member", User.created_at >= month)),
    }
    month_out = scopes["month"].out()
    money = {
        "credit_price": round(price), "credit_base": settings.credit_value,
        "cash_today": cash_today, "cash_month": cash_month,
        "credits_out": outstanding, "credits_out_value": round(outstanding * price),
        "credits_out_payout": round(outstanding * settings.credit_value * settings.payout_rate),
        # part des crédits vendus ce mois-ci déjà dépensés dans des réservations acquises du mois
        "credit_use": _rate(month_out["earned"]["credits"], cash_month["credits"]),
    }

    return {"as_of": now.isoformat(timespec="seconds"), "cancel_hours": settings.cancel_hours,
            "payout_rate": settings.payout_rate, "today": scopes["today"].out(), "month": month_out,
            "week": scopes["week"].out(), "sessions": board, "money": money, "members": members,
            "geo": breakdown(groups, studios),
            "idle_studios": sorted((s.name for s in studios.values() if s.is_active and s.id not in groups["month"]), key=str.casefold),
            "studio_cancelled": db.scalar(select(func.count()).select_from(ClassSession).where(
                ClassSession.status == "cancelled", ClassSession.starts_at >= month, ClassSession.starts_at < next_month)),
            "feed": feed(db, now, price, studios, payout_of)}


def feed(db, now, price, studios, payout_of):
    """Les derniers événements des 48 dernières heures, du plus récent au plus ancien."""
    since = now - timedelta(hours=FEED_HOURS)
    lock = timedelta(hours=settings.cancel_hours)
    items = []
    studio_name = lambda sid: studios[sid].name if sid in studios else ""

    rows = db.execute(select(Booking.created_at, User.name, ClassSession.title, ClassSession.studio_id, ClassSession.starts_at, Booking.credits)
                      .join(User, User.id == Booking.user_id).join(ClassSession, ClassSession.id == Booking.session_id)
                      .where(Booking.created_at >= since).order_by(Booking.created_at.desc()).limit(FEED_SIZE)).all()
    items += [{"at": r[0], "kind": "booked", "who": r[1], "title": r[2], "studio": studio_name(r[3]),
               "when": r[4].isoformat(timespec="minutes"), "credits": r[5]} for r in rows]

    rows = db.execute(select(Booking.checked_in_at, User.name, ClassSession.title, ClassSession.studio_id, ClassSession.reference_price)
                      .join(User, User.id == Booking.user_id).join(ClassSession, ClassSession.id == Booking.session_id)
                      .where(Booking.checked_in_at >= since).order_by(Booking.checked_in_at.desc()).limit(FEED_SIZE)).all()
    items += [{"at": r[0], "kind": "checkin", "who": r[1], "title": r[2], "studio": studio_name(r[3]),
               "payout": payout_of(r[3], r[4])} for r in rows]

    rows = db.execute(select(Cancellation.at, Cancellation.kind, User.name, ClassSession.title, ClassSession.studio_id,
                             ClassSession.starts_at, Booking.credits, ClassSession.reference_price)
                      .join(Booking, Booking.id == Cancellation.booking_id).join(User, User.id == Booking.user_id)
                      .join(ClassSession, ClassSession.id == Cancellation.session_id)
                      .where(Cancellation.at >= since).order_by(Cancellation.at.desc()).limit(FEED_SIZE)).all()
    items += [{"at": r[0], "kind": "cancel_" + r[1], "who": r[2], "title": r[3], "studio": studio_name(r[4]),
               "when": r[5].isoformat(timespec="minutes"), "credits": r[6],
               "revenue": round(r[6] * price) if r[1] == "late" else 0} for r in rows]

    rows = db.execute(select(Payment.paid_at, User.name, Plan.name_fr, Payment.amount, Payment.method)
                      .join(User, User.id == Payment.user_id).join(Plan, Plan.id == Payment.plan_id)
                      .where(Payment.status == "paid", Payment.paid_at >= since).order_by(Payment.paid_at.desc()).limit(FEED_SIZE)).all()
    items += [{"at": r[0], "kind": "payment", "who": r[1], "title": r[2], "amount": r[3], "method": r[4]} for r in rows]

    rows = db.execute(select(User.created_at, User.name).where(User.role == "member", User.created_at >= since)
                      .order_by(User.created_at.desc()).limit(FEED_SIZE)).all()
    items += [{"at": r[0], "kind": "member", "who": r[1]} for r in rows]

    rows = db.execute(select(StudioApplication.created_at, StudioApplication.name, StudioApplication.city)
                      .where(StudioApplication.created_at >= since).order_by(StudioApplication.created_at.desc()).limit(FEED_SIZE)).all()
    items += [{"at": r[0], "kind": "application", "who": r[1], "title": r[2]} for r in rows]

    # Séances passées sous la barre des 12 h : leurs réservations deviennent acquises à ce moment-là.
    locked = db.execute(select(ClassSession.id, ClassSession.starts_at, ClassSession.title, ClassSession.studio_id,
                               ClassSession.reference_price)
                        .where(ClassSession.status == "open", ClassSession.starts_at > since + lock,
                               ClassSession.starts_at <= now + lock)).all()
    if locked:
        info = {s.id: s for s in locked}
        counts = {}
        for session_id, credits in db.execute(select(Booking.session_id, Booking.credits).where(
                Booking.session_id.in_(info), (Booking.status.in_(("booked", "attended"))) |
                ((Booking.status == "cancelled") & (Booking.refunded.is_(False))))).all():
            c = counts.setdefault(session_id, [0, 0])
            c[0] += 1; c[1] += credits
        for session_id, (n, credits) in counts.items():
            s = info[session_id]
            items.append({"at": s.starts_at - lock, "kind": "lock", "title": s.title, "studio": studio_name(s.studio_id),
                          "when": s.starts_at.isoformat(timespec="minutes"), "n": n,
                          "revenue": round(credits * price), "payout": n * payout_of(s.studio_id, s.reference_price)})

    items.sort(key=lambda x: x["at"], reverse=True)
    for x in items[:FEED_SIZE]:
        x["at"] = x["at"].isoformat(timespec="seconds")
    return items[:FEED_SIZE]
