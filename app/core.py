"""Configuration, base de données, modèles et sécurité."""
import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import bcrypt
import jwt
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


# ---------------------------------------------------------------- configuration
def _env(name, default=""):
    return os.environ.get(name, default).strip()


class Settings:
    database_url = _env("DATABASE_URL", "sqlite:///./gopass.db")
    secret_key = _env("SECRET_KEY")
    public_url = _env("PUBLIC_URL").rstrip("/")
    admin_email = _env("ADMIN_EMAIL").lower()
    admin_password = _env("ADMIN_PASSWORD")
    chargily_secret_key = _env("CHARGILY_SECRET_KEY")
    chargily_base_url = _env("CHARGILY_BASE_URL", "https://pay.chargily.net/test/api/v2").rstrip("/")
    credit_value = int(_env("CREDIT_VALUE_DZD", "400"))
    cancel_hours = int(_env("CANCEL_HOURS", "12"))
    payout_rate = float(_env("PAYOUT_RATE", "0.75"))
    # jours laissés pour faire le virement après la fin d'une période de 30 jours
    payout_delay_days = int(_env("PAYOUT_DELAY_DAYS", "0"))
    window_days = int(_env("BOOKING_WINDOW_DAYS", "7"))
    plan_days = int(_env("PLAN_DURATION_DAYS", "30"))
    seed_demo = _env("SEED_DEMO") == "1"
    smtp_host = _env("SMTP_HOST")
    smtp_port = int(_env("SMTP_PORT", "587"))
    smtp_user = _env("SMTP_USER")
    smtp_password = _env("SMTP_PASSWORD")
    mail_from = _env("MAIL_FROM")
    # offre de lancement : les N premières adresses de la liste d'attente reçoivent X % de crédits en plus sur leur première formule
    launch_bonus_slots = int(_env("LAUNCH_BONUS_SLOTS", "10"))
    launch_bonus_rate = float(_env("LAUNCH_BONUS_RATE", "0.10"))
    referral_credits = int(_env("REFERRAL_CREDITS", "0"))  # crédits offerts au parrain et au filleul ; 0 = parrainage fermé
    # Notifications push des applications : contenu du fichier « compte de service » de Firebase (JSON), tel quel.
    firebase_service_account = _env("FIREBASE_SERVICE_ACCOUNT")
    # WhatsApp (API officielle de Meta). Sans ces deux valeurs, aucun message WhatsApp n'est envoyé.
    whatsapp_token = _env("WHATSAPP_TOKEN")
    whatsapp_phone_id = _env("WHATSAPP_PHONE_ID")
    whatsapp_api_version = _env("WHATSAPP_API_VERSION", "v23.0")
    brevo_api_key = _env("BREVO_API_KEY")  # envoi par API HTTPS (Railway bloque SMTP hors offre Pro)

    @property
    def mail_enabled(self):
        return bool(self.mail_from and (self.brevo_api_key or self.smtp_host))
    timezone = _env("TIMEZONE", "Africa/Algiers")


settings = Settings()

IS_SQLITE = settings.database_url.startswith("sqlite")
if not settings.secret_key:
    if not IS_SQLITE:
        raise RuntimeError("SECRET_KEY est obligatoire en production : ajoutez-la dans les variables Railway.")
    settings.secret_key = secrets.token_hex(32)  # développement local uniquement


def _db_url(url):
    # Railway fournit postgres:// ou postgresql:// ; SQLAlchemy attend le pilote psycopg (v3).
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


engine = create_engine(
    _db_url(settings.database_url),
    pool_pre_ping=True,
    connect_args={"check_same_thread": False} if IS_SQLITE else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def now_local():
    """Heure locale d'Algérie, sans fuseau : toutes les dates de cours sont stockées ainsi."""
    return datetime.now(ZoneInfo(settings.timezone)).replace(tzinfo=None)


# ---------------------------------------------------------------- modèles
class Base(DeclarativeBase):
    pass


# "pilates" désigne le Pilates Reformer : la clé date de la première version et reste pour les cours déjà créés.
DISCIPLINES = ["pilates", "pilates_sol", "barre", "pilates_appareils", "yoga", "boxe", "danse", "natation", "cross", "stretching"]
# Chaque studio écrit sa discipline lui-même. Si son texte correspond à l'un de ces noms, on garde la clé :
# le nom est alors traduit dans les trois langues. Sinon la discipline s'affiche telle que le studio l'a écrite.
DISCIPLINE_NAMES = {
    "pilates": ["Pilates Reformer", "Reformer Pilates", "بيلاتس ريفورمر", "Reformer"],
    "pilates_sol": ["Pilates au sol", "Mat Pilates", "بيلاتس أرضي", "Pilates sol", "Pilates mat"],
    "barre": ["Pilates barre", "Barre Pilates", "بيلاتس بار", "Barre"],
    "pilates_appareils": ["Pilates Cadillac et Chair", "Cadillac and Chair Pilates", "بيلاتس كاديلاك وتشير"],
    "yoga": ["Yoga", "يوغا"], "boxe": ["Boxe", "Boxing", "ملاكمة"], "danse": ["Danse", "Dance", "رقص"],
    "natation": ["Natation", "Swimming", "سباحة"], "cross": ["Cross-training", "Cross training", "كروس ترينينغ"],
    "stretching": ["Stretching", "تمدّد"],
}
DISCIPLINE_MAX = 40


def fold(text):
    return " ".join(str(text).split()).casefold()


class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    name_fr: Mapped[str] = mapped_column(String(60))
    name_en: Mapped[str] = mapped_column(String(60))
    name_ar: Mapped[str] = mapped_column(String(60))
    desc_fr: Mapped[str] = mapped_column(String(200), default="")
    desc_en: Mapped[str] = mapped_column(String(200), default="")
    desc_ar: Mapped[str] = mapped_column(String(200), default="")
    credits: Mapped[int] = mapped_column(Integer)
    price_dzd: Mapped[int] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)


class Studio(Base):
    __tablename__ = "studios"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    city: Mapped[str] = mapped_column(String(80))
    area: Mapped[str] = mapped_column(String(120), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    payout_rate: Mapped[float] = mapped_column(Float, default=0.75)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(10), default="member")  # member | studio | admin
    lang: Mapped[str] = mapped_column(String(2), default="fr")
    credits: Mapped[int] = mapped_column(Integer, default=0)
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"), nullable=True)
    plan_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    studio_id: Mapped[int | None] = mapped_column(ForeignKey("studios.id"), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)
    plan: Mapped[Plan | None] = relationship()


class Series(Base):
    """Cours récurrent : republié chaque semaine aux jours indiqués (0 = dimanche … 6 = samedi)."""
    __tablename__ = "series"
    id: Mapped[int] = mapped_column(primary_key=True)
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), index=True)
    discipline: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(120))
    coach: Mapped[str | None] = mapped_column(String(60), nullable=True)   # facultatif
    days: Mapped[str] = mapped_column(String(20))  # "0,2,4"
    time: Mapped[str] = mapped_column(String(5))  # "18:30"
    duration: Mapped[int] = mapped_column(Integer)
    capacity: Mapped[int] = mapped_column(Integer)
    gopass_spots: Mapped[int] = mapped_column(Integer)
    reference_price: Mapped[int] = mapped_column(Integer)
    credits: Mapped[int] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class ClassSession(Base):
    """Une séance datée. Les séances d'une série sont créées automatiquement pour la fenêtre de réservation."""
    __tablename__ = "sessions"
    __table_args__ = (UniqueConstraint("series_id", "starts_at", name="uq_series_start"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), index=True)
    series_id: Mapped[int | None] = mapped_column(ForeignKey("series.id"), nullable=True)
    discipline: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(120))
    coach: Mapped[str | None] = mapped_column(String(60), nullable=True)   # facultatif ; peut différer du cours récurrent
    starts_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    duration: Mapped[int] = mapped_column(Integer)
    capacity: Mapped[int] = mapped_column(Integer)
    gopass_spots: Mapped[int] = mapped_column(Integer)
    reference_price: Mapped[int] = mapped_column(Integer)
    credits: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(10), default="open")  # open | cancelled
    studio: Mapped[Studio] = relationship()


class Booking(Base):
    __tablename__ = "bookings"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id"), index=True)
    credits: Mapped[int] = mapped_column(Integer)
    code: Mapped[str] = mapped_column(String(12), unique=True, index=True)
    # booked | cancelled | studio_cancelled | attended
    status: Mapped[str] = mapped_column(String(20), default="booked")
    refunded: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    session: Mapped[ClassSession] = relationship()
    user: Mapped[User] = relationship()


class CreditEntry(Base):
    """Journal des mouvements de crédits : chaque débit ou crédit laisse une trace."""
    __tablename__ = "credit_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(200))
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    amount: Mapped[int] = mapped_column(Integer)
    credits: Mapped[int] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(10))  # online | cash
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending | paid | failed
    provider_ref: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    recorded_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    user: Mapped[User] = relationship()
    plan: Mapped[Plan] = relationship()


class Cancellation(Base):
    """Trace datée de chaque annulation, pour le fil en direct de l'administration.
    free : plus de 12 h avant, crédits rendus. late : moins de 12 h avant, dû au studio. studio : séance annulée par le studio."""
    __tablename__ = "cancellations"
    id: Mapped[int] = mapped_column(primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), index=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)


class StudioApplication(Base):
    __tablename__ = "studio_applications"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    city: Mapped[str] = mapped_column(String(80))
    email: Mapped[str] = mapped_column(String(200))
    disciplines: Mapped[str] = mapped_column(String(300))
    handled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


PLACE_KINDS = ("studio", "gym", "pool", "other")


class ApplicationDetail(Base):
    """Complément d'une demande de partenariat : qui joindre, où se trouve le lieu. Table à part : la table des
    demandes existe déjà en production et create_all n'y ajoute pas de colonnes."""
    __tablename__ = "application_details"
    application_id: Mapped[int] = mapped_column(ForeignKey("studio_applications.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), default="studio")
    contact_name: Mapped[str] = mapped_column(String(80), default="")
    phone: Mapped[str] = mapped_column(String(24), default="")
    area: Mapped[str] = mapped_column(String(120), default="")
    address: Mapped[str] = mapped_column(String(200), default="")
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    link: Mapped[str] = mapped_column(String(200), default="")
    message: Mapped[str] = mapped_column(Text, default="")


class StudioContact(Base):
    """Personne à joindre dans un studio. Réservé à l'administration : jamais affiché aux membres."""
    __tablename__ = "studio_contacts"
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), default="studio")
    contact_name: Mapped[str] = mapped_column(String(80), default="")
    phone: Mapped[str] = mapped_column(String(24), default="")
    link: Mapped[str] = mapped_column(String(200), default="")


class ContactMessage(Base):
    __tablename__ = "contact_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    email: Mapped[str] = mapped_column(String(200))
    message: Mapped[str] = mapped_column(Text)
    handled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


# Les tables ci-dessous ont été ajoutées après la mise en ligne : elles sont créées au démarrage,
# sans modifier les tables existantes.
class Waitlist(Base):
    """File d'attente d'une séance complète, dans l'ordre d'inscription."""
    __tablename__ = "waitlist"
    __table_args__ = (UniqueConstraint("session_id", "user_id", name="uq_wait"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    session: Mapped[ClassSession] = relationship()


class Favorite(Base):
    __tablename__ = "favorites"
    __table_args__ = (UniqueConstraint("user_id", "studio_id", name="uq_fav"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"))


class Review(Base):
    """Avis laissé après une séance dont l'arrivée a été validée : un avis par réservation."""
    __tablename__ = "reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), unique=True)
    rating: Mapped[int] = mapped_column(Integer)
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    user: Mapped[User] = relationship()
    studio: Mapped[Studio] = relationship()


class StudioMedia(Base):
    """Photo du studio, gardée en base : le disque de l'hébergeur est effacé à chaque déploiement."""
    __tablename__ = "studio_media"
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), primary_key=True)
    content_type: Mapped[str] = mapped_column(String(30))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class StudioPlace(Base):
    __tablename__ = "studio_places"
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), primary_key=True)
    address: Mapped[str] = mapped_column(String(200), default="")
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lng: Mapped[float | None] = mapped_column(Float, nullable=True)


class Referral(Base):
    """Code de parrainage d'un membre."""
    __tablename__ = "referrals"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    code: Mapped[str] = mapped_column(String(12), unique=True, index=True)


class ReferralUse(Base):
    """Un filleul et son parrain. La récompense part au premier paiement du filleul."""
    __tablename__ = "referral_uses"
    referred_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    referrer_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    rewarded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PriceGuide(Base):
    """Fourchette de prix conseillée aux studios pour une discipline, réglée par l'administration."""
    __tablename__ = "price_guides"
    discipline: Mapped[str] = mapped_column(String(60), primary_key=True)
    min_price: Mapped[int] = mapped_column(Integer)
    max_price: Mapped[int] = mapped_column(Integer)


class DeviceToken(Base):
    """Appareil d'un utilisateur autorisé à recevoir des notifications (jeton Firebase)."""
    __tablename__ = "device_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token: Mapped[str] = mapped_column(String(400), unique=True)
    platform: Mapped[str] = mapped_column(String(10), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class MemberPhone(Base):
    """Numéro WhatsApp d'un membre et son accord pour y recevoir les notifications. Table à part : la table des
    comptes existe déjà en production et create_all n'y ajoute pas de colonnes."""
    __tablename__ = "member_phones"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), default="")
    whatsapp_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class PushSent(Base):
    """Rappels déjà envoyés, pour ne jamais envoyer deux fois le même."""
    __tablename__ = "push_sent"
    __table_args__ = (UniqueConstraint("kind", "ref", name="uq_push_once"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    ref: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class Payout(Base):
    """Reversement mensuel réglé à un studio."""
    __tablename__ = "payouts"
    __table_args__ = (UniqueConstraint("studio_id", "month", name="uq_payout_month"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), index=True)
    month: Mapped[str] = mapped_column(String(7))  # "2026-11"
    amount: Mapped[int] = mapped_column(Integer)
    paid_by: Mapped[int] = mapped_column(Integer)
    paid_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class Settlement(Base):
    """Virement fait à un studio pour une période de 30 jours comptée depuis sa date de début.
    period : 0 pour les 30 premiers jours, 1 pour les 30 suivants, etc. Le montant est figé au moment du règlement."""
    __tablename__ = "settlements"
    __table_args__ = (UniqueConstraint("studio_id", "period", name="uq_settlement_period"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), index=True)
    period: Mapped[int] = mapped_column(Integer)
    period_start: Mapped[datetime] = mapped_column(DateTime)
    period_end: Mapped[datetime] = mapped_column(DateTime)
    amount: Mapped[int] = mapped_column(Integer)
    count: Mapped[int] = mapped_column(Integer, default=0)
    reference: Mapped[str] = mapped_column(String(80), default="")     # référence du virement, facultative
    paid_by: Mapped[int] = mapped_column(Integer)
    paid_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class StudioBank(Base):
    """Coordonnées bancaires d'un studio pour ses virements. Lues par l'administration et par le gérant du studio, jamais publiques."""
    __tablename__ = "studio_banks"
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), primary_key=True)
    holder: Mapped[str] = mapped_column(String(120))
    bank: Mapped[str] = mapped_column(String(80))
    rib: Mapped[str] = mapped_column(String(20))      # 20 chiffres, sans espaces
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class StudioDocument(Base):
    """Justificatif déposé par un studio (photo ou PDF), gardé en base. Lu par l'administration et le gérant seulement.
    kind : rc (registre de commerce ou carte d'artisan / auto-entrepreneur), nif (carte fiscale), rib (RIB ou chèque barré).
    status : received (à vérifier), verified, rejected."""
    __tablename__ = "studio_documents"
    __table_args__ = (UniqueConstraint("studio_id", "kind", name="uq_studio_document"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    content_type: Mapped[str] = mapped_column(String(30))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    size: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(10), default="received")
    note: Mapped[str] = mapped_column(String(200), default="")      # motif du refus, montré au studio
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reviewed_by: Mapped[int | None] = mapped_column(Integer, nullable=True)


class AppSetting(Base):
    """Réglages modifiables depuis l'administration, sans redéployer (ex. prelaunch = "1")."""
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(String(200), default="")


class LaunchSignup(Base):
    """Inscription à la liste d'attente avant l'ouverture. kind : member (veut s'entraîner) ou studio."""
    __tablename__ = "launch_signups"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    city: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(10), default="member")
    phone: Mapped[str | None] = mapped_column(String(24), nullable=True)      # WhatsApp, facultatif
    lang: Mapped[str] = mapped_column(String(2), default="fr")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LaunchBonus(Base):
    """Bonus de lancement déjà accordé : une seule fois par personne."""
    __tablename__ = "launch_bonuses"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    signup_id: Mapped[int] = mapped_column(Integer, unique=True)
    credits: Mapped[int] = mapped_column(Integer)
    payment_id: Mapped[int] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class StudioClosure(Base):
    """Fermeture d'un studio demandée par son gérant. Le studio reste en base pour les virements et la comptabilité."""
    __tablename__ = "studio_closures"
    studio_id: Mapped[int] = mapped_column(ForeignKey("studios.id"), primary_key=True)
    closed_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    sessions_cancelled: Mapped[int] = mapped_column(Integer, default=0)
    bookings_refunded: Mapped[int] = mapped_column(Integer, default=0)


class AdminLog(Base):
    __tablename__ = "admin_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(60))
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


# ---------------------------------------------------------------- sécurité
COOKIE = "gp_session"
TOKEN_DAYS = 30


def hash_password(password):
    return bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt()).decode()


def check_password(password, hashed):
    try:
        return bcrypt.checkpw(password.encode()[:72], hashed.encode())
    except ValueError:
        return False


def make_token(user_id):
    payload = {"sub": str(user_id), "exp": datetime.now(timezone.utc) + timedelta(days=TOKEN_DAYS)}
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


RESET_MINUTES = 30


def _fingerprint(user):
    # Lié au mot de passe actuel : dès qu'il change, le lien ne fonctionne plus (usage unique).
    return hashlib.sha256(user.password_hash.encode()).hexdigest()[:24]


def make_reset_token(user):
    """Jeton de réinitialisation. Sans champ "sub" : il ne peut pas servir de session."""
    payload = {"use": "reset", "rid": user.id, "fp": _fingerprint(user),
               "exp": datetime.now(timezone.utc) + timedelta(minutes=RESET_MINUTES)}
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def read_reset_token(token, db):
    try:
        data = jwt.decode(token, settings.secret_key, algorithms=["HS256"])
        if data.get("use") != "reset":
            return None
        user = db.get(User, int(data["rid"]))
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        return None
    if not user or not user.is_active or not secrets.compare_digest(data.get("fp", ""), _fingerprint(user)):
        return None
    return user


def read_token(token):
    try:
        return int(jwt.decode(token, settings.secret_key, algorithms=["HS256"])["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None
