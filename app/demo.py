"""Comptes de démonstration : deux studios avec leurs cours, et un membre avec des crédits.

Créés à la demande depuis l'administration. Les mots de passe sont tirés au hasard à chaque fois et
renvoyés une seule fois : ils ne sont écrits nulle part dans le code. Relancer remet les mots de passe
à neuf et recharge les crédits du membre, sans rien créer en double.
"""
import secrets
from datetime import timedelta

from sqlalchemy import select

from . import logic
from .core import Series, Studio, StudioContact, StudioPlace, User, hash_password, now_local

DOMAIN = "demo.gopass-dz.com"
MEMBER = {"name": "Client Démo", "email": f"client@{DOMAIN}", "credits": 25}
STUDIOS = [
    {"name": "Démo · Atelier Reformer", "city": "Alger", "area": "Hydra", "email": f"studio1@{DOMAIN}", "manager": "Gérante Démo",
     "phone": "0550 00 00 01", "address": "Rue des Frères Bouadou, Hydra", "lat": 36.7432, "lng": 3.0333,
     "description": "Studio de démonstration. Pilates sur reformer en petits groupes, tous niveaux.",
     "classes": [("Pilates Reformer", "Reformer débutant", "Sarah", [0, 2, 4], "18:30", 50, 2400),
                 ("Pilates Reformer", "Reformer intermédiaire", "Lina", [1, 3], "19:30", 50, 2800),
                 ("Pilates", "Pilates mat", "Sarah", [5], "10:00", 60, 1600)]},
    {"name": "Démo · Zen Yoga", "city": "Oran", "area": "Akid Lotfi", "email": f"studio2@{DOMAIN}", "manager": "Gérant Démo",
     "phone": "0550 00 00 02", "address": "Boulevard de l'ALN, Akid Lotfi", "lat": 35.7097, "lng": -0.5684,
     "description": "Studio de démonstration. Yoga doux et dynamique, en français et en arabe.",
     "classes": [("Yoga", "Hatha yoga", "Karim", [1, 3, 5], "09:00", 60, 1200),
                 ("Yoga", "Vinyasa", "Nora", [0, 2], "19:00", 60, 1400),
                 ("Yoga", "Yoga doux", "", [6], "11:00", 75, 1000)]},
]


def new_password():
    """Lisible et sûr : gp- suivi de 3 groupes de 4 caractères sans lettres ambiguës."""
    abc = "abcdefghjkmnpqrstuvwxyz23456789"
    return "gp-" + "-".join("".join(secrets.choice(abc) for _ in range(4)) for _ in range(3))


def create(db):
    out = []
    for spec in STUDIOS:
        manager = db.scalar(select(User).where(User.email == spec["email"]))
        studio = db.get(Studio, manager.studio_id) if manager and manager.studio_id else None
        if not studio:
            studio = Studio(name=spec["name"], city=spec["city"], area=spec["area"], description=spec["description"], payout_rate=0.75)
            db.add(studio); db.flush()
        studio.is_active = True
        if not db.get(StudioContact, studio.id):
            db.add(StudioContact(studio_id=studio.id, contact_name=spec["manager"], phone=spec["phone"].replace(" ", "")))
        if not db.get(StudioPlace, studio.id):
            db.add(StudioPlace(studio_id=studio.id, address=spec["address"], lat=spec["lat"], lng=spec["lng"]))
        if not db.scalar(select(Series.id).where(Series.studio_id == studio.id, Series.is_active)):
            for disc, title, coach, days, time, duration, price in spec["classes"]:
                db.add(Series(studio_id=studio.id, discipline=logic.clean_discipline(db, disc) or disc, title=title, coach=coach or None,
                              days=",".join(map(str, days)), time=time, duration=duration, capacity=12, gopass_spots=5,
                              reference_price=price, credits=logic.credits_for(price)))
        password = new_password()
        if manager:
            manager.password_hash, manager.is_active, manager.role, manager.studio_id = hash_password(password), True, "studio", studio.id
        else:
            db.add(User(name=spec["manager"], email=spec["email"], password_hash=hash_password(password), role="studio", studio_id=studio.id))
        out.append({"kind": "studio", "label": spec["name"], "email": spec["email"], "password": password})

    member = db.scalar(select(User).where(User.email == MEMBER["email"]))
    password = new_password()
    if not member:
        member = User(name=MEMBER["name"], email=MEMBER["email"], password_hash=hash_password(password), role="member", credits=0)
        db.add(member); db.flush()
    member.password_hash, member.is_active, member.role = hash_password(password), True, "member"
    if member.credits < MEMBER["credits"]:
        logic.move_credits(db, member, MEMBER["credits"] - member.credits, "Crédits de démonstration")
    member.plan_expires_at = now_local() + timedelta(days=30)
    out.append({"kind": "member", "label": MEMBER["name"], "email": MEMBER["email"], "password": password, "credits": member.credits})
    db.commit()
    logic.ensure_sessions(db)
    return out
