"""Application Gopass : API + site servis par le même service."""
import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect, select, text

from . import logic, payouts, push
from .api import router
from .extras import router as extras_router
from .launch import router as launch_router
from .core import IS_SQLITE, Base, Plan, Series, SessionLocal, Studio, User, engine, hash_password, settings

WEB = Path(__file__).resolve().parent.parent / "web"

DEMO_STUDIOS = [
    ("Atelier Reformer", "Alger", "Hydra", "Petit studio de Pilates sur machines, groupes de six.", [
        ("pilates", "Pilates Reformer débutant", "0,2,4", "18:30", 50, 6, 3, 3200),
        ("barre", "Barre sculpt", "1,3,6", "09:00", 45, 12, 5, 1200)]),
    ("Yoga Lumière", "Alger", "El Biar", "Yoga doux, vinyasa et étirements, du matin au soir.", [
        ("yoga", "Yoga doux", "0,1,3", "10:00", 60, 16, 6, 800),
        ("stretching", "Stretching du soir", "2,4", "19:00", 45, 14, 6, 800),
        ("yoga", "Vinyasa flow", "5,6", "11:00", 60, 16, 6, 1200)]),
    ("Ring Club", "Alger", "Bab Ezzouar", "Boxe cardio et cross-training en petits groupes.", [
        ("boxe", "Boxe cardio", "1,3,6", "18:00", 60, 20, 8, 400),
        ("cross", "Cross-training", "0,2,4", "07:00", 45, 14, 6, 800)]),
    ("Studio Cadence", "Oran", "Bir El Djir", "Danse moderne et barre au sol, tous niveaux.", [
        ("danse", "Danse moderne", "1,4,6", "17:30", 60, 18, 8, 800),
        ("barre", "Barre au sol", "0,3", "12:30", 45, 12, 5, 1200)]),
    ("Bassin Bleu", "Oran", "Centre-ville", "Natation adultes et aquagym en bassin couvert.", [
        ("natation", "Natation adultes", "0,2,4,6", "08:00", 45, 10, 4, 800),
        ("natation", "Aquagym", "1,3,5", "10:30", 45, 14, 6, 400)]),
    ("Maison Souffle", "Annaba", "Centre-ville", "Pilates Reformer et yoga dans un cadre calme.", [
        ("pilates", "Pilates Reformer", "0,1,3,4", "18:00", 50, 5, 2, 2800),
        ("yoga", "Yoga du matin", "2,5,6", "08:30", 60, 12, 5, 800)]),
]


def seed():
    with SessionLocal() as db:
        if not db.scalar(select(Plan.id).limit(1)):
            db.add_all([
                Plan(name_fr="Découverte", name_en="Starter", name_ar="اكتشاف", credits=10, price_dzd=4000, sort=1,
                     desc_fr="Pour bouger de temps en temps.", desc_en="For moving every now and then.",
                     desc_ar="لمن يتحرّك من حين لآخر."),
                Plan(name_fr="Régulier", name_en="Regular", name_ar="منتظم", credits=25, price_dzd=9500, sort=2,
                     desc_fr="Pour une à deux séances par semaine.", desc_en="For one or two classes a week.",
                     desc_ar="لحصة أو حصتين في الأسبوع."),
                Plan(name_fr="Intensif", name_en="Intensive", name_ar="مكثّف", credits=45, price_dzd=16000, sort=3,
                     desc_fr="Pour s'entraîner presque tous les jours.", desc_en="For training almost every day.",
                     desc_ar="لمن يتمرّن تقريبًا كل يوم."),
            ])
        if settings.admin_email and settings.admin_password and \
                not db.scalar(select(User.id).where(User.email == settings.admin_email)):
            db.add(User(name="Admin", email=settings.admin_email, role="admin",
                        password_hash=hash_password(settings.admin_password)))
        if settings.seed_demo and not db.scalar(select(Studio.id).limit(1)):
            demo_password = os.environ.get("DEMO_PASSWORD", "").strip()
            for i, (name, city, area, desc, classes) in enumerate(DEMO_STUDIOS, start=1):
                studio = Studio(name=name, city=city, area=area, description=desc, payout_rate=settings.payout_rate)
                db.add(studio)
                db.flush()
                for d, title, days, time, dur, cap, spots, ref in classes:
                    db.add(Series(studio_id=studio.id, discipline=d, title=title, days=days, time=time, duration=dur,
                                  capacity=cap, gopass_spots=spots, reference_price=ref, credits=logic.credits_for(ref)))
                if len(demo_password) >= 8:
                    db.add(User(name=name, email=f"studio{i}@demo.gopass", role="studio", studio_id=studio.id,
                                password_hash=hash_password(demo_password)))
        db.commit()


async def reminders():
    """Toutes les cinq minutes : rappels avant un cours et formules qui expirent bientôt."""
    while True:
        await asyncio.sleep(300)
        try:
            await asyncio.to_thread(push.send_due)
        except Exception as exc:
            print("reminder error:", type(exc).__name__)
        try:        # e-mail à l'administration quand un virement à un studio devient à faire
            await asyncio.to_thread(payouts.notify_due)
        except Exception as exc:
            print("payout notice error:", type(exc).__name__)


def widen_disciplines():
    """Les disciplines sont écrites librement par les studios : les colonnes créées à 20 ou 30 caractères passent à 60.

    create_all ne modifie pas une table qui existe déjà, d'où cette retouche. Elle ne touche à aucune donnée et peut
    être rejouée à chaque démarrage. SQLite ne limite pas la longueur : rien à faire.
    """
    if IS_SQLITE:
        return
    with engine.begin() as conn:
        for table in ("series", "sessions", "price_guides"):
            conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN discipline TYPE VARCHAR(60)"))


# Index ajoutés après la mise en ligne sur des tables existantes : create_all ne les crée pas.
# Ils accélèrent les écrans en direct de l'administration. Mêmes noms que ceux de SQLAlchemy : rejouable sans risque.
LATE_INDEXES = (("ix_bookings_created_at", "bookings", "created_at"), ("ix_bookings_checked_in_at", "bookings", "checked_in_at"),
                ("ix_payments_paid_at", "payments", "paid_at"), ("ix_users_created_at", "users", "created_at"))


# Colonnes ajoutées après la mise en ligne. Toutes facultatives (NULL) : l'ajout est immédiat et ne touche à aucune donnée.
LATE_COLUMNS = (("series", "coach", "VARCHAR(60)"), ("sessions", "coach", "VARCHAR(60)"), ("launch_signups", "phone", "VARCHAR(24)"))


def add_columns():
    """create_all n'ajoute pas de colonne à une table existante : on ajoute celles qui manquent. Rejouable."""
    have = {table: {c["name"] for c in inspect(engine).get_columns(table)} for table in {t for t, _, _ in LATE_COLUMNS}}
    with engine.begin() as conn:
        for table, column, kind in LATE_COLUMNS:
            if column not in have[table]:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {kind}"))


def add_indexes():
    with engine.begin() as conn:
        for name, table, column in LATE_INDEXES:
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})"))


@asynccontextmanager
async def lifespan(app):
    Base.metadata.create_all(engine)
    widen_disciplines()
    add_columns()
    add_indexes()
    seed()
    task = asyncio.create_task(reminders()) if push.any_enabled() or settings.mail_enabled else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Gopass", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(router)
app.include_router(extras_router)
app.include_router(launch_router)


@app.get("/health")
def health():
    return {"ok": True}


class FreshPages(StaticFiles):
    """La page du site est revérifiée à chaque visite : après une mise à jour, personne ne garde l'ancienne version.
    Le navigateur ne la retélécharge que si elle a changé. Les autres fichiers (polices, carte) restent en cache."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if path in ("", ".") or path.endswith(".html") or response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", FreshPages(directory=WEB, html=True), name="web")
