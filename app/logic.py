"""Règles de gestion : crédits, séances, réservations, annulations, paiements, relevés."""
import math
import secrets
import smtplib

import httpx
from datetime import datetime, timedelta
from email.message import EmailMessage

from sqlalchemy import func, select, update

from .core import (DISCIPLINE_MAX, DISCIPLINE_NAMES, DISCIPLINES, Booking, Cancellation, ClassSession, CreditEntry, Favorite, Payment,
                   PriceGuide, Referral, ReferralUse, Review, Series, Studio, StudioMedia, StudioPlace, User, Waitlist, fold,
                   now_local, settings)

ACTIVE = ("booked", "attended")


class RuleError(Exception):
    """Refus métier. `code` est la clé du message affiché par le site."""

    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


# ---------------------------------------------------------------- crédits
def credits_for(reference_price):
    """RG : crédits = tarif de référence / valeur du crédit, arrondi, minimum 1."""
    return max(1, round(reference_price / settings.credit_value))


def move_credits(db, user, delta, reason, actor_id=None):
    user.credits += delta
    db.add(CreditEntry(user_id=user.id, delta=delta, reason=reason, actor_id=actor_id))


def expire_plan(db, user):
    """Les crédits non utilisés expirent à la fin de la période payée."""
    if user.plan_expires_at and user.plan_expires_at < now_local():
        if user.credits > 0:
            move_credits(db, user, -user.credits, "Expiration de la formule")
        user.plan_id, user.plan_expires_at = None, None
        db.commit()


# ---------------------------------------------------------------- séances
def clean_coach(text):
    """Nom du coach, facultatif : espaces resserrés, 60 caractères au plus. Vide = pas de coach affiché."""
    return " ".join((text or "").split())[:60] or None


def js_weekday(d):
    return (d.weekday() + 1) % 7  # 0 = dimanche, comme dans le site


def ensure_sessions(db):
    """Crée les séances manquantes des cours récurrents sur la fenêtre de réservation."""
    now = now_local()
    series = db.scalars(select(Series).join(Studio, Studio.id == Series.studio_id)
                        .where(Series.is_active, Studio.is_active)).all()
    if not series:
        return
    existing = set(db.execute(
        select(ClassSession.series_id, ClassSession.starts_at)
        .where(ClassSession.series_id.is_not(None), ClassSession.starts_at >= now.replace(hour=0, minute=0, second=0, microsecond=0))
    ).all())
    created = False
    for s in series:
        days = {int(x) for x in s.days.split(",") if x != ""}
        hh, mm = (int(x) for x in s.time.split(":"))
        for offset in range(settings.window_days):
            day = (now + timedelta(days=offset)).date()
            if js_weekday(day) not in days:
                continue
            start = datetime(day.year, day.month, day.day, hh, mm)
            if start <= now or (s.id, start) in existing:
                continue
            db.add(ClassSession(studio_id=s.studio_id, series_id=s.id, discipline=s.discipline, title=s.title,
                                coach=s.coach, starts_at=start, duration=s.duration, capacity=s.capacity,
                                gopass_spots=s.gopass_spots, reference_price=s.reference_price, credits=s.credits))
            created = True
    if created:
        db.commit()


def taken_map(db, session_ids):
    if not session_ids:
        return {}
    rows = db.execute(select(Booking.session_id, func.count()).where(
        Booking.session_id.in_(session_ids), Booking.status.in_(ACTIVE)).group_by(Booking.session_id)).all()
    return dict(rows)


# ---------------------------------------------------------------- réservations
def new_code(db):
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    while True:
        code = "GP-" + "".join(secrets.choice(alphabet) for _ in range(6))
        if not db.scalar(select(Booking.id).where(Booking.code == code)):
            return code


def book(db, user_id, session_id):
    # Verrous sur la séance puis le membre : deux réservations simultanées ne peuvent pas
    # prendre la dernière place ni dépenser deux fois les mêmes crédits.
    sess = db.scalar(select(ClassSession).where(ClassSession.id == session_id).with_for_update())
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if not sess or sess.status != "open" or sess.starts_at <= now_local():
        raise RuleError("eGone", 404)
    if db.scalar(select(Booking.id).where(Booking.user_id == user.id, Booking.session_id == sess.id,
                                          Booking.status.in_(ACTIVE))):
        raise RuleError("eAlready")
    taken = db.scalar(select(func.count()).select_from(Booking).where(
        Booking.session_id == sess.id, Booking.status.in_(ACTIVE)))
    if taken >= sess.gopass_spots:
        raise RuleError("eFull")
    if user.credits < sess.credits:
        raise RuleError("needCredits", 402)
    booking = Booking(user_id=user.id, session_id=sess.id, credits=sess.credits, code=new_code(db))
    db.add(booking)
    move_credits(db, user, -sess.credits, f"Réservation : {sess.title}")
    for entry in db.scalars(select(Waitlist).where(Waitlist.session_id == sess.id, Waitlist.user_id == user.id)).all():
        db.delete(entry)
    db.commit()
    return booking


def refundable(sess):
    return sess.starts_at - now_local() > timedelta(hours=settings.cancel_hours)


def cancel_booking(db, user_id, booking_id):
    """Annule une réservation. Renvoie la réservation et les membres de la liste d'attente qui prennent la place."""
    session_id = db.scalar(select(Booking.session_id).where(Booking.id == booking_id, Booking.user_id == user_id))
    # Même ordre de verrous que pour réserver : la séance d'abord.
    sess = db.scalar(select(ClassSession).where(ClassSession.id == session_id).with_for_update()) if session_id else None
    booking = db.scalar(select(Booking).where(Booking.id == booking_id, Booking.user_id == user_id).with_for_update())
    if not sess or not booking or booking.status != "booked" or sess.starts_at <= now_local():
        raise RuleError("eGone", 404)
    booking.status = "cancelled"
    if refundable(sess):
        booking.refunded = True
        user = db.scalar(select(User).where(User.id == user_id).with_for_update())
        move_credits(db, user, booking.credits, f"Annulation : {sess.title}")
    db.add(Cancellation(booking_id=booking.id, session_id=sess.id, kind="free" if booking.refunded else "late"))
    db.flush()
    promoted = promote_waitlist(db, sess)
    db.commit()
    return booking, promoted


# ---------------------------------------------------------------- liste d'attente
def join_waitlist(db, user_id, session_id):
    sess = db.scalar(select(ClassSession).where(ClassSession.id == session_id).with_for_update())
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if not sess or sess.status != "open" or sess.starts_at <= now_local():
        raise RuleError("eGone", 404)
    if not refundable(sess):
        raise RuleError("eWaitClosed")  # trop tard : une place rendue ne pourrait plus être annulée gratuitement
    if db.scalar(select(Booking.id).where(Booking.user_id == user.id, Booking.session_id == sess.id,
                                          Booking.status.in_(ACTIVE))):
        raise RuleError("eAlready")
    taken = db.scalar(select(func.count()).select_from(Booking).where(
        Booking.session_id == sess.id, Booking.status.in_(ACTIVE)))
    if taken < sess.gopass_spots:
        raise RuleError("eNotFull")
    if user.credits < sess.credits:
        raise RuleError("needCredits", 402)
    if not db.scalar(select(Waitlist.id).where(Waitlist.session_id == sess.id, Waitlist.user_id == user.id)):
        db.add(Waitlist(session_id=sess.id, user_id=user.id))
    db.commit()


def leave_waitlist(db, user_id, session_id):
    for entry in db.scalars(select(Waitlist).where(Waitlist.session_id == session_id, Waitlist.user_id == user_id)).all():
        db.delete(entry)
    db.commit()


def promote_waitlist(db, sess):
    """Donne les places libres aux premiers de la liste d'attente. La séance doit être verrouillée par l'appelant.

    Uniquement tant que l'annulation reste gratuite : personne n'est inscrit d'office à la dernière minute.
    Renvoie la liste des (membre, réservation) créés ; ne valide pas la transaction."""
    promoted = []
    if sess.status != "open" or not refundable(sess):
        return promoted
    taken = db.scalar(select(func.count()).select_from(Booking).where(
        Booking.session_id == sess.id, Booking.status.in_(ACTIVE)))
    for entry in db.scalars(select(Waitlist).where(Waitlist.session_id == sess.id).order_by(Waitlist.id)).all():
        if taken >= sess.gopass_spots:
            break
        user = db.scalar(select(User).where(User.id == entry.user_id).with_for_update())
        if not user or not user.is_active:
            db.delete(entry)
            continue
        expire_plan(db, user)
        if user.credits < sess.credits:
            continue  # reste dans la liste : la place passe à la personne suivante
        booking = Booking(user_id=user.id, session_id=sess.id, credits=sess.credits, code=new_code(db))
        db.add(booking)
        move_credits(db, user, -sess.credits, f"Liste d'attente, place obtenue : {sess.title}")
        db.delete(entry)
        db.flush()
        taken += 1
        promoted.append((user, booking))
    return promoted


def wait_positions(db, user_id):
    """Pour chaque séance où le membre attend : son rang dans la file."""
    out = {}
    for entry in db.scalars(select(Waitlist).where(Waitlist.user_id == user_id)).all():
        out[entry.session_id] = db.scalar(select(func.count()).select_from(Waitlist).where(
            Waitlist.session_id == entry.session_id, Waitlist.id <= entry.id))
    return out


# ---------------------------------------------------------------- fiche des studios : avis, photo, adresse
def studio_extras(db, studio_ids):
    out = {sid: {"rating": None, "reviews": 0, "photo": None, "address": "", "lat": None, "lng": None} for sid in studio_ids}
    if not out:
        return out
    for sid, avg, n in db.execute(select(Review.studio_id, func.avg(Review.rating), func.count())
                                  .where(Review.studio_id.in_(studio_ids)).group_by(Review.studio_id)).all():
        out[sid].update(rating=round(float(avg), 1), reviews=n)
    for sid, at in db.execute(select(StudioMedia.studio_id, StudioMedia.updated_at)
                              .where(StudioMedia.studio_id.in_(studio_ids))).all():
        out[sid]["photo"] = f"/api/studios/{sid}/photo?v={int(at.timestamp())}"
    for place in db.scalars(select(StudioPlace).where(StudioPlace.studio_id.in_(studio_ids))).all():
        out[place.studio_id].update(address=place.address, lat=place.lat, lng=place.lng)
    return out


def add_review(db, user_id, booking_id, rating, comment):
    booking = db.scalar(select(Booking).where(Booking.id == booking_id, Booking.user_id == user_id))
    if not booking or booking.status != "attended":
        raise RuleError("eReviewNo", 403)
    if db.scalar(select(Review.id).where(Review.booking_id == booking.id)):
        raise RuleError("eReviewDone")
    db.add(Review(studio_id=booking.session.studio_id, user_id=user_id, booking_id=booking.id,
                  rating=rating, comment=comment.strip()))
    db.commit()


# ---------------------------------------------------------------- parrainage
def referral_code(db, user):
    """Code de parrainage du membre, créé à la première demande."""
    row = db.get(Referral, user.id)
    if row:
        return row.code
    while True:
        code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(7))
        if not db.scalar(select(Referral.user_id).where(Referral.code == code)):
            break
    db.add(Referral(user_id=user.id, code=code))
    db.commit()
    return code


def link_referral(db, new_user, code):
    """À l'inscription : rattache le nouveau membre à son parrain si le code est valable."""
    if settings.referral_credits <= 0 or not code:
        return
    row = db.scalar(select(Referral).where(Referral.code == code.strip().upper()))
    if row and row.user_id != new_user.id:
        db.add(ReferralUse(referred_id=new_user.id, referrer_id=row.user_id))


def reward_referral(db, user):
    """Au premier paiement du filleul : les crédits offerts vont aux deux. Ne valide pas la transaction."""
    use = db.get(ReferralUse, user.id)
    if settings.referral_credits <= 0 or not use or use.rewarded_at:
        return
    use.rewarded_at = now_local()
    move_credits(db, user, settings.referral_credits, "Parrainage : crédits de bienvenue")
    referrer = db.scalar(select(User).where(User.id == use.referrer_id).with_for_update())
    if referrer and referrer.is_active:
        move_credits(db, referrer, settings.referral_credits, f"Parrainage : {user.name} a pris sa première formule")


def cancel_session(db, sess):
    """Annulation par le studio : toutes les réservations sont remboursées. Renvoie les membres touchés."""
    sess.status = "cancelled"
    for entry in db.scalars(select(Waitlist).where(Waitlist.session_id == sess.id)).all():
        db.delete(entry)
    affected = []
    for b in db.scalars(select(Booking).where(Booking.session_id == sess.id, Booking.status == "booked")).all():
        b.status, b.refunded = "studio_cancelled", True
        db.add(Cancellation(booking_id=b.id, session_id=sess.id, kind="studio"))
        user = db.scalar(select(User).where(User.id == b.user_id).with_for_update())
        move_credits(db, user, b.credits, f"Séance annulée par le studio : {sess.title}")
        affected.append((user, sess))
    return affected


def check_in(db, studio_id, code):
    code = code.strip().upper().replace(" ", "")
    if code and not code.startswith("GP-"):
        code = "GP-" + code
    booking = db.scalar(select(Booking).join(ClassSession, ClassSession.id == Booking.session_id)
                        .where(Booking.code == code, ClassSession.studio_id == studio_id).with_for_update())
    if not booking:
        raise RuleError("checkNo", 404)
    if booking.status != "booked":
        raise RuleError("checkDone")
    if booking.session.starts_at.date() != now_local().date():
        raise RuleError("checkDay")
    booking.status, booking.checked_in_at = "attended", now_local()
    db.commit()
    return booking


# ---------------------------------------------------------------- paiements
def apply_payment(db, payment, actor_id=None):
    """Active la formule payée. Sans effet si le paiement est déjà enregistré (webhook reçu deux fois)."""
    if payment.status == "paid":
        return False
    now = now_local()
    user = db.scalar(select(User).where(User.id == payment.user_id).with_for_update())
    if user.plan_expires_at and user.plan_expires_at < now and user.credits > 0:
        move_credits(db, user, -user.credits, "Expiration de la formule")
    payment.status, payment.paid_at, payment.recorded_by = "paid", now, actor_id
    move_credits(db, user, payment.credits, f"Formule {payment.plan.name_fr}", actor_id)
    user.plan_id = payment.plan_id
    user.plan_expires_at = now + timedelta(days=settings.plan_days)
    reward_referral(db, user)
    give_launch_bonus(db, user, payment)
    db.commit()
    return True


# ---------------------------------------------------------------- offre de lancement
def launch_bonus_credits(plan_credits):
    """Crédits offerts en plus d'une formule : X % arrondi au-dessus (10 → 1, 25 → 3, 45 → 5)."""
    return math.ceil(plan_credits * settings.launch_bonus_rate - 1e-9) if settings.launch_bonus_rate > 0 else 0


def launch_bonus_signup(db, user):
    """La ligne de liste d'attente qui rend ce membre éligible (parmi les N premières), ou None.
    Éligible tant qu'il n'a ni reçu le bonus ni payé de formule auparavant."""
    from .core import LaunchBonus, LaunchSignup, Payment
    if settings.launch_bonus_slots <= 0 or user.role != "member" or db.get(LaunchBonus, user.id):
        return None
    first = db.scalars(select(LaunchSignup).order_by(LaunchSignup.created_at, LaunchSignup.id).limit(settings.launch_bonus_slots)).all()
    row = next((r for r in first if r.email == user.email.lower()), None)
    if not row:
        return None
    if db.scalar(select(LaunchBonus.user_id).where(LaunchBonus.signup_id == row.id)):
        return None
    return row


def give_launch_bonus(db, user, payment):
    """Appelé au premier paiement d'une formule : ajoute le bonus si le membre fait partie des N premiers inscrits."""
    from .core import LaunchBonus, Payment
    row = launch_bonus_signup(db, user)
    if not row:
        return 0
    earlier = db.scalar(select(Payment.id).where(Payment.user_id == user.id, Payment.status == "paid", Payment.id != payment.id).limit(1))
    if earlier:
        return 0
    n = launch_bonus_credits(payment.credits)
    if n <= 0:
        return 0
    move_credits(db, user, n, "Offre de lancement : crédits offerts")
    db.add(LaunchBonus(user_id=user.id, signup_id=row.id, credits=n, payment_id=payment.id))
    return n


# ---------------------------------------------------------------- relevés
def statement(db, studio, month):
    """Réservations dues au studio sur un mois : présences, absences et annulations tardives."""
    start = datetime.strptime(month + "-01", "%Y-%m-%d")
    end = (start + timedelta(days=32)).replace(day=1)
    return dict(statement_range(db, studio, start, end), month=month)


def statement_range(db, studio, start, end):
    """Réservations dues au studio pour les séances de [start, end)."""
    now = now_local()
    rows = db.scalars(select(Booking).join(ClassSession, ClassSession.id == Booking.session_id).where(
        ClassSession.studio_id == studio.id, ClassSession.starts_at >= start, ClassSession.starts_at < end)).all()
    lines, total = [], 0
    for b in rows:
        s = b.session
        if b.status == "attended":
            kind = "attended"
        elif b.status == "booked" and s.starts_at < now:
            kind = "no_show"
        elif b.status == "cancelled" and not b.refunded:
            kind = "late_cancel"
        else:
            continue
        amount = round(s.reference_price * studio.payout_rate)
        total += amount
        lines.append({"date": s.starts_at.isoformat(), "title": s.title, "kind": kind, "amount": amount})
    lines.sort(key=lambda x: x["date"])
    return {"studio": studio.name, "lines": lines, "total": total, "payout_rate": studio.payout_rate}


# ---------------------------------------------------------------- e-mails
MAIL = {
    "booked": {"fr": ("Réservation confirmée", "Votre réservation est confirmée : {title}, {when}, {studio}.\nCode à présenter à l'accueil : {code}"),
               "en": ("Booking confirmed", "Your booking is confirmed: {title}, {when}, {studio}.\nCode to show at the front desk: {code}"),
               "ar": ("تم تأكيد الحجز", "تم تأكيد حجزك: {title}، {when}، {studio}.\nالرمز الذي تُظهره عند الاستقبال: {code}")},
    "studio_cancelled": {"fr": ("Séance annulée par le studio", "La séance {title} du {when} est annulée par {studio}. Vos crédits ont été rendus."),
                         "en": ("Class cancelled by the studio", "The class {title} on {when} was cancelled by {studio}. Your credits have been refunded."),
                         "ar": ("ألغى الاستوديو الحصة", "ألغى {studio} حصة {title} بتاريخ {when}. تمت إعادة أرصدتك.")},
    "paid": {"fr": ("Formule activée", "Votre paiement est enregistré. Formule {plan} activée : {credits} crédits ajoutés."),
             "en": ("Plan activated", "Your payment is recorded. Plan {plan} activated: {credits} credits added."),
             "ar": ("تم تفعيل الاشتراك", "تم تسجيل دفعتك. تم تفعيل اشتراك {plan}: أُضيف {credits} رصيدًا.")},
    "wait_ok": {"fr": ("Une place s'est libérée : vous êtes inscrit", "Une place s'est libérée pour {title}, {when}, {studio}. Vous êtes inscrit et vos crédits ont été débités.\nCode à présenter à l'accueil : {code}\nVous pouvez encore annuler gratuitement depuis Mon pass."),
                "en": ("A spot opened up: you are booked", "A spot opened up for {title}, {when}, {studio}. You are booked and your credits were charged.\nCode to show at the front desk: {code}\nYou can still cancel for free from My pass."),
                "ar": ("توفّر مكان: تم تسجيلك", "توفّر مكان في {title}، {when}، {studio}. تم تسجيلك وخصم أرصدتك.\nالرمز الذي تُظهره عند الاستقبال: {code}\nما زال بإمكانك الإلغاء مجانًا من بطاقتي.")},
    "launch": {"fr": ("Gopass est ouvert", "Bonne nouvelle : Gopass est ouvert !\n\nVous vous étiez inscrit pour être prévenu. Vous pouvez maintenant créer votre compte, choisir votre formule et réserver vos cours dans les studios partenaires :\n{link}\n\nÀ très vite,\nL'équipe Gopass\n\nVous recevez ce message une seule fois, parce que vous vous êtes inscrit sur la liste d'attente. Pour que votre adresse soit effacée, répondez simplement à ce message."),
               "en": ("Gopass is open", "Good news: Gopass is open!\n\nYou asked to be told. You can now create your account, choose your plan and book classes at partner studios:\n{link}\n\nSee you soon,\nThe Gopass team\n\nYou get this message only once, because you joined the waiting list. To have your address deleted, just reply to this message."),
               "ar": ("Gopass مفتوح الآن", "خبر سار: Gopass مفتوح الآن!\n\nلقد سجّلت لتصلك الأخبار. يمكنك الآن إنشاء حسابك واختيار باقتك وحجز حصصك في الاستوديوهات الشريكة:\n{link}\n\nإلى اللقاء قريبًا،\nفريق Gopass\n\nتصلك هذه الرسالة مرة واحدة فقط لأنك سجّلت في قائمة الانتظار. لحذف عنوانك، يكفي أن ترد على هذه الرسالة.")},
    "payout_due": {"fr": ("Virements à faire aux studios", "Des périodes de 30 jours viennent de se terminer. Virements à faire :\n\n{lines}\n\nUne fois le virement fait, validez-le dans l'administration, onglet Versements :\n{link}")},
    "reset": {"fr": ("Réinitialiser votre mot de passe", "Vous avez demandé un nouveau mot de passe Gopass.\nOuvrez ce lien pour le choisir (valable {minutes} minutes, utilisable une seule fois) :\n\n{link}\n\nSi vous n'êtes pas à l'origine de cette demande, ignorez ce message : votre mot de passe reste inchangé."),
              "en": ("Reset your password", "You asked for a new Gopass password.\nOpen this link to choose it (valid for {minutes} minutes, single use):\n\n{link}\n\nIf you did not ask for this, ignore this message: your password stays the same."),
              "ar": ("إعادة تعيين كلمة المرور", "لقد طلبت كلمة مرور جديدة لحسابك في Gopass.\nافتح هذا الرابط لاختيارها (صالح لمدة {minutes} دقيقة ولمرة واحدة فقط):\n\n{link}\n\nإذا لم تطلب ذلك، تجاهل هذه الرسالة: كلمة مرورك لن تتغير.")},
}


def send_mail(to, kind, lang, **values):
    """Envoie un e-mail si l'envoi est configuré ; sinon ne fait rien. Ne bloque jamais une réservation.

    Deux moyens : l'API HTTPS de Brevo (BREVO_API_KEY), ou un serveur SMTP. Retourne True si l'envoi a été accepté."""
    if not settings.mail_enabled:
        return False
    subject, body = MAIL[kind].get(lang, MAIL[kind]["fr"])
    if settings.brevo_api_key:
        try:
            r = httpx.post("https://api.brevo.com/v3/smtp/email", timeout=15,
                           headers={"api-key": settings.brevo_api_key, "accept": "application/json"},
                           json={"sender": {"name": "Gopass", "email": settings.mail_from}, "to": [{"email": to}],
                                 "subject": "Gopass · " + subject, "textContent": body.format(**values)})
            if r.status_code >= 300:
                print("mail error:", r.status_code, r.text[:200])
            return r.status_code < 300
        except Exception as exc:
            print("mail error:", type(exc).__name__)
            return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = "Gopass · " + subject, settings.mail_from, to
    msg.set_content(body.format(**values))
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
            smtp.starttls()
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)
        return True
    except Exception as exc:  # l'e-mail est un plus : on journalise sans faire échouer l'action
        print("mail error:", exc)
        return False


# ---------------------------------------------------------------- disciplines écrites par les studios
def disciplines_in_use(db):
    """Disciplines déjà écrites : celles des cours récurrents, des séances à venir et des fourchettes de prix."""
    seen = set(db.scalars(select(Series.discipline).where(Series.is_active)).all())
    seen |= set(db.scalars(select(ClassSession.discipline).where(ClassSession.starts_at > now_local())).all())
    seen |= set(db.scalars(select(PriceGuide.discipline)).all())
    return seen


def all_disciplines(db):
    extra = sorted((d for d in disciplines_in_use(db) if d not in DISCIPLINES), key=fold)
    return DISCIPLINES + extra


def clean_discipline(db, text, ignore=None):
    """Rend la discipline à enregistrer, ou None si le texte ne convient pas.

    Un nom connu (dans l'une des trois langues) devient sa clé. Une discipline déjà écrite par un autre studio
    est reprise avec la même orthographe : « yoga aérien » et « Yoga Aérien » ne font pas deux filtres.
    `ignore` écarte une discipline de ce rapprochement : celle que l'administration est en train de renommer.
    """
    name = " ".join(str(text or "").split())
    if not 2 <= len(name) <= DISCIPLINE_MAX or any(c in name for c in "<>\"\\") or not any(c.isalpha() for c in name):
        return None
    key = fold(name)
    for d, names in DISCIPLINE_NAMES.items():
        if key == d or key in (fold(n) for n in names):
            return d
    for d in disciplines_in_use(db):
        if d != ignore and fold(d) == key:
            return d
    return name


def studio_disciplines(db):
    """Disciplines écrites par les studios (hors noms connus), avec les studios et le nombre de cours concernés."""
    rows = {}
    names = dict(db.execute(select(Studio.id, Studio.name)).all())

    def note(discipline, studio_id, kind):
        if discipline in DISCIPLINES:
            return
        row = rows.setdefault(discipline, {"name": discipline, "studios": set(), "series": 0, "sessions": 0})
        row["studios"].add(names.get(studio_id, ""))
        row[kind] += 1

    for d, sid in db.execute(select(Series.discipline, Series.studio_id).where(Series.is_active)).all():
        note(d, sid, "series")
    for d, sid in db.execute(select(ClassSession.discipline, ClassSession.studio_id)
                             .where(ClassSession.starts_at > now_local(), ClassSession.status == "open")).all():
        note(d, sid, "sessions")
    for d in db.scalars(select(PriceGuide.discipline)).all():
        if d not in DISCIPLINES:
            rows.setdefault(d, {"name": d, "studios": set(), "series": 0, "sessions": 0})
    return [dict(r, studios=sorted(x for x in r["studios"] if x)) for r in sorted(rows.values(), key=lambda r: fold(r["name"]))]


def rename_discipline(db, old, text):
    """Renomme une discipline écrite par un studio, ou la fusionne si le nouveau nom existe déjà.

    Tous les cours qui la portent suivent, passés compris. La fourchette de prix suit aussi, sauf si la discipline
    d'arrivée a déjà la sienne : celle d'arrivée est alors gardée. Rend (nouveau nom, fusion ?).
    """
    if old in DISCIPLINES:
        raise RuleError("discFixed")
    known = {d for d in db.scalars(select(Series.discipline).distinct()).all()}
    known |= set(db.scalars(select(ClassSession.discipline).distinct()).all())
    known |= set(db.scalars(select(PriceGuide.discipline)).all())
    if old not in known:
        raise RuleError("eGone")
    new = clean_discipline(db, text, ignore=old)
    if not new:
        raise RuleError("badDisc")
    if new == old:
        raise RuleError("discSame")
    merged = new in DISCIPLINES or new in (known - {old})
    db.execute(update(Series).where(Series.discipline == old).values(discipline=new))
    db.execute(update(ClassSession).where(ClassSession.discipline == old).values(discipline=new))
    guide = db.get(PriceGuide, old)
    if guide:
        if db.get(PriceGuide, new):
            db.delete(guide)
        else:
            db.add(PriceGuide(discipline=new, min_price=guide.min_price, max_price=guide.max_price))
            db.delete(guide)
    return new, merged
