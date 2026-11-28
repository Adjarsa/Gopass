"""Tests des règles de gestion (base SQLite temporaire)."""
import hashlib, hmac, json, os, tempfile
from datetime import datetime, timedelta

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db")
os.environ.update(ADMIN_EMAIL="admin@test.dz", ADMIN_PASSWORD="motdepasse1", CHARGILY_SECRET_KEY="test_sk", CANCEL_HOURS="12")

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import core, logic
from app.main import app


def client():
    return TestClient(app)


def login(c, email, password="motdepasse1"):
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def test_full_flow():
    with client() as admin, client() as member, client() as studio, client() as other:
        login(admin, "admin@test.dz")
        # --- studio créé par l'administrateur
        r = admin.post("/api/admin/studios", json={"name": "Studio Test", "city": "Alger", "area": "Hydra",
                       "manager_name": "Gérante", "manager_email": "studio@test.dz", "manager_password": "motdepasse1"})
        assert r.status_code == 200, r.text
        login(studio, "studio@test.dz")
        # --- cours récurrent tous les jours : 2 places Gopass sur 6, tarif 3 200 DA -> 8 crédits
        body = {"title": "Reformer", "discipline": "pilates", "time": "23:55", "duration": 50, "capacity": 6,
                "spots": 2, "reference_price": 3200, "days": [0, 1, 2, 3, 4, 5, 6]}
        assert studio.post("/api/studio/series", json=dict(body, spots=9)).status_code == 422   # > capacité
        assert studio.post("/api/studio/series", json=dict(body, days=[])).status_code == 422
        assert studio.post("/api/studio/series", json=body).status_code == 200
        dash = studio.get("/api/studio/dashboard").json()
        assert dash["series"][0]["credits"] == 8 and len(dash["sessions"]) >= 6
        sessions = member.get("/api/sessions").json()
        far, near = sessions[-1], sessions[0]                   # la plus lointaine et la plus proche
        assert far["credits"] == 8 and far["left"] == 2
        # --- compte membre
        assert member.post("/api/bookings", json={"session_id": far["id"]}).status_code == 401
        assert member.post("/api/auth/register", json={"name": "Lina", "email": "bad", "password": "motdepasse1"}).status_code == 422
        assert member.post("/api/auth/register", json={"name": "Lina", "email": "lina@test.dz", "password": "court"}).status_code == 422
        r = member.post("/api/auth/register", json={"name": "Lina", "email": "Lina@Test.dz", "password": "motdepasse1"})
        assert r.status_code == 200 and r.json()["credits"] == 0
        assert other.post("/api/auth/register", json={"name": "X", "email": "lina@test.dz", "password": "motdepasse1"}).status_code == 409
        assert member.post("/api/bookings", json={"session_id": far["id"]}).status_code == 402   # pas de crédits
        # --- paiement en espèces enregistré par l'administrateur (formule 25 crédits)
        plans = member.get("/api/plans").json()
        regular = [p for p in plans if p["credits"] == 25][0]
        assert member.post("/api/admin/payments/cash", json={"email": "lina@test.dz", "plan_id": regular["id"]}).status_code == 403
        assert admin.post("/api/admin/payments/cash", json={"email": "lina@test.dz", "plan_id": regular["id"]}).status_code == 200
        assert member.get("/api/me").json()["credits"] == 25
        # --- réservation, doublon, crédits débités
        me = member.post("/api/bookings", json={"session_id": far["id"]}).json()
        assert me["credits"] == 17 and me["bookings"][0]["code"].startswith("GP-")
        assert member.post("/api/bookings", json={"session_id": far["id"]}).status_code == 400   # déjà réservé
        # --- dernière place : un second membre la prend, un troisième est refusé
        other.post("/api/auth/register", json={"name": "Sara", "email": "sara@test.dz", "password": "motdepasse1"})
        admin.post("/api/admin/payments/cash", json={"email": "sara@test.dz", "plan_id": regular["id"]})
        assert other.post("/api/bookings", json={"session_id": far["id"]}).status_code == 200
        with client() as third:
            third.post("/api/auth/register", json={"name": "Ines", "email": "ines@test.dz", "password": "motdepasse1"})
            admin.post("/api/admin/payments/cash", json={"email": "ines@test.dz", "plan_id": regular["id"]})
            r = third.post("/api/bookings", json={"session_id": far["id"]})
            assert r.status_code == 400 and r.json()["detail"] == "eFull"
        # --- le studio ne peut pas descendre sous les places prises ni dépasser la capacité
        assert studio.patch(f"/api/studio/sessions/{far['id']}", json={"spots": 1}).status_code == 422
        assert studio.patch(f"/api/studio/sessions/{far['id']}", json={"spots": 7}).status_code == 422
        assert studio.patch(f"/api/studio/sessions/{far['id']}", json={"spots": 3}).status_code == 200
        # --- annulation à plus de 12 h : crédits rendus
        bid = me["bookings"][0]["id"]
        assert other.post(f"/api/bookings/{bid}/cancel").status_code == 404                     # pas sa réservation
        me = member.post(f"/api/bookings/{bid}/cancel").json()
        assert me["credits"] == 25 and me["bookings"][0]["status"] == "cancelled" and me["bookings"][0]["refunded"]
        # --- annulation à moins de 12 h : crédits perdus
        with core.SessionLocal() as db:
            s = db.get(core.ClassSession, near["id"])
            soon = core.now_local() + timedelta(hours=2)
            if soon.date() != core.now_local().date():      # tard le soir : rester sur la même journée
                soon = core.now_local().replace(hour=23, minute=59)
            s.starts_at = soon
            db.commit()
        me = member.post("/api/bookings", json={"session_id": near["id"]}).json()
        assert me["credits"] == 17
        late = me["bookings"][0]
        assert member.post(f"/api/bookings/{late['id']}/cancel").json()["credits"] == 17
        # --- validation d'une arrivée : mauvais studio, puis bon code, puis code déjà utilisé
        me = member.post("/api/bookings", json={"session_id": near["id"]}).json()
        code = me["bookings"][0]["code"]
        assert me["credits"] == 9
        assert studio.post("/api/studio/checkin", json={"code": "GP-ZZZZZZ"}).status_code == 404
        assert studio.post("/api/studio/checkin", json={"code": code.lower()[3:]}).json()["name"] == "Lina"
        assert studio.post("/api/studio/checkin", json={"code": code}).status_code == 400
        # --- le studio annule une séance : remboursement automatique
        sara = other.get("/api/me").json()
        assert sara["credits"] == 17
        assert studio.post(f"/api/studio/sessions/{far['id']}/cancel").status_code == 200
        sara = other.get("/api/me").json()
        assert sara["credits"] == 25 and sara["bookings"][0]["status"] == "studio_cancelled"
        assert far["id"] not in [s["id"] for s in member.get("/api/sessions").json()]
        assert studio.post(f"/api/studio/sessions/{far['id']}/restore").status_code == 200
        # --- suppression de la série : les séances à venir disparaissent du catalogue
        sid = studio.get("/api/studio/dashboard").json()["series"][0]["id"]
        assert studio.delete(f"/api/studio/series/{sid}").status_code == 200
        assert member.get("/api/sessions").json() == []
        # --- relevé : la présence validée et l'annulation tardive sont dues au studio (75 % de 3 200 DA)
        st = studio.get("/api/studio/statement", params={"month": core.now_local().strftime("%Y-%m")}).json()
        kinds = sorted(l["kind"] for l in st["lines"])
        assert kinds == ["attended", "late_cancel"] and st["total"] == 4800
        # --- ajustement de crédits par l'administrateur, avec motif
        uid = [m for m in admin.get("/api/admin/members", params={"q": "lina"}).json()][0]["id"]
        assert admin.post(f"/api/admin/members/{uid}/credits", json={"delta": -100, "reason": "test"}).status_code == 422
        assert admin.post(f"/api/admin/members/{uid}/credits", json={"delta": 3, "reason": "geste commercial"}).status_code == 200
        assert member.get("/api/me").json()["credits"] == 12
        # --- accès réservés
        assert member.get("/api/studio/dashboard").status_code == 403
        assert studio.get("/api/admin/overview").status_code == 403
        assert admin.get("/api/admin/overview").json()["counts"]["studios"] == 1


def test_online_payment_webhook(monkeypatch):
    class FakeResponse:
        def raise_for_status(self): pass
        def json(self): return {"id": "chk_123", "checkout_url": "https://pay.example/chk_123"}
    sent = {}
    def fake_post(url, **kw):
        sent.update(url=url, **kw)
        return FakeResponse()
    monkeypatch.setattr("app.api.httpx.post", fake_post)
    with client() as c:
        c.post("/api/auth/register", json={"name": "Nour", "email": "nour@test.dz", "password": "motdepasse1"})
        plan = c.get("/api/plans").json()[0]
        r = c.post("/api/payments/checkout", json={"plan_id": plan["id"]})
        assert r.json()["url"] == "https://pay.example/chk_123"
        assert sent["json"]["amount"] == plan["price"] and sent["json"]["currency"] == "dzd"
        assert sent["headers"]["Authorization"] == "Bearer test_sk"
        assert c.get("/api/me").json()["credits"] == 0                       # rien tant que le paiement n'est pas confirmé
        payload = json.dumps({"type": "checkout.paid", "data": {"id": "chk_123", "status": "paid"}}).encode()
        good = hmac.new(b"test_sk", payload, hashlib.sha256).hexdigest()
        assert c.post("/api/webhooks/chargily", content=payload).status_code == 400                       # sans signature
        assert c.post("/api/webhooks/chargily", content=payload, headers={"signature": "x" * 64}).status_code == 403
        assert c.post("/api/webhooks/chargily", content=payload, headers={"signature": good}).status_code == 200
        assert c.get("/api/me").json()["credits"] == plan["credits"]
        assert c.post("/api/webhooks/chargily", content=payload, headers={"signature": good}).status_code == 200
        assert c.get("/api/me").json()["credits"] == plan["credits"]         # webhook rejoué : pas de double crédit


def test_credits_rule_and_expiry():
    assert [logic.credits_for(p) for p in (200, 400, 800, 1200, 2800, 3200, 4000, 4800)] == [1, 1, 2, 3, 7, 8, 10, 12]
    with client() as c:
        c.post("/api/auth/register", json={"name": "Exp", "email": "exp@test.dz", "password": "motdepasse1"})
        with core.SessionLocal() as db:
            u = db.scalar(select(core.User).where(core.User.email == "exp@test.dz"))
            u.credits, u.plan_expires_at = 7, core.now_local() - timedelta(days=1)
            db.commit()
        assert c.get("/api/me").json()["credits"] == 0                       # formule expirée : crédits perdus


def test_application_approval_and_password_change():
    with client() as admin, client() as visitor, client() as manager:
        login(admin, "admin@test.dz")
        r = visitor.post("/api/applications", json={"name": "Studio Zen", "city": "Annaba", "email": "Zen@Studio.dz", "disciplines": "yoga, pilates"})
        assert r.status_code == 200
        app_id = [a for a in admin.get("/api/admin/overview").json()["applications"] if a["name"] == "Studio Zen"][0]["id"]
        assert visitor.post(f"/api/admin/applications/{app_id}/approve", json={}).status_code == 401
        r = admin.post(f"/api/admin/applications/{app_id}/approve", json={"manager_name": "Amel"})
        assert r.status_code == 200, r.text
        creds = r.json()
        assert creds["email"] == "zen@studio.dz" and len(creds["password"]) == 12
        assert admin.post(f"/api/admin/applications/{app_id}/approve", json={}).status_code == 404      # déjà validée
        # le gérant se connecte avec le mot de passe provisoire et accède à son espace
        me = login(manager, creds["email"], creds["password"])
        assert me["role"] == "studio" and manager.get("/api/studio/dashboard").json()["studio"]["name"] == "Studio Zen"
        # changement de mot de passe : l'ancien est exigé, le nouveau fait 8 caractères au moins
        assert manager.post("/api/auth/password", json={"current": "faux", "new": "nouveaupass1"}).status_code == 403
        assert manager.post("/api/auth/password", json={"current": creds["password"], "new": "court"}).status_code == 422
        assert manager.post("/api/auth/password", json={"current": creds["password"], "new": "nouveaupass1"}).status_code == 200
        with client() as again:
            assert again.post("/api/auth/login", json={"email": creds["email"], "password": creds["password"]}).status_code == 401
            login(again, creds["email"], "nouveaupass1")
        # une demande dont l'adresse a déjà un compte est refusée proprement
        visitor.post("/api/applications", json={"name": "Doublon", "city": "Oran", "email": "zen@studio.dz", "disciplines": "boxe"})
        dup = [a for a in admin.get("/api/admin/overview").json()["applications"] if a["name"] == "Doublon"][0]["id"]
        r = admin.post(f"/api/admin/applications/{dup}/approve", json={})
        assert r.status_code == 409 and r.json()["detail"] == "eEmailUsed"


def test_admin_console():
    with client() as admin, client() as member:
        login(admin, "admin@test.dz")
        month = core.now_local().strftime("%Y-%m")
        ov = admin.get("/api/admin/overview").json()
        studio = [s for s in ov["studios"] if s["name"] == "Studio Test"][0]
        # --- modification d'un studio
        body = {"name": "Studio Test", "city": "Alger", "area": "Hydra", "description": "Reformer en petit groupe.", "payout_rate": 0.8}
        assert member.put(f"/api/admin/studios/{studio['id']}", json=body).status_code == 401
        assert admin.put(f"/api/admin/studios/{studio['id']}", json=dict(body, payout_rate=1.5)).status_code == 422
        assert admin.put(f"/api/admin/studios/{studio['id']}", json=body).status_code == 200
        after = [s for s in admin.get("/api/admin/overview").json()["studios"] if s["id"] == studio["id"]][0]
        assert after["desc"] == "Reformer en petit groupe." and after["payout_rate"] == 0.8
        # --- fiche membre : réservations, mouvements de crédits, paiements
        uid = admin.get("/api/admin/members", params={"q": "lina@test.dz"}).json()[0]["id"]
        detail = admin.get(f"/api/admin/members/{uid}").json()
        assert detail["email"] == "lina@test.dz" and len(detail["bookings"]) == 3 and detail["payments"][0]["method"] == "cash"
        assert sum(e["delta"] for e in detail["ledger"]) == detail["credits"]          # le journal explique le solde
        # --- reversement : 2 réservations dues à 3 200 DA, au nouveau taux de 80 %
        st = [s for s in admin.get("/api/admin/statements", params={"month": month}).json() if s["studio_id"] == studio["id"]][0]
        assert st["total"] == 5120 and st["paid_at"] is None
        assert admin.post("/api/admin/payouts", json={"studio_id": studio["id"], "month": month}).status_code == 200
        assert admin.post("/api/admin/payouts", json={"studio_id": studio["id"], "month": month}).status_code == 409
        st = [s for s in admin.get("/api/admin/statements", params={"month": month}).json() if s["studio_id"] == studio["id"]][0]
        assert st["paid_at"] and st["paid_amount"] == 5120
        assert admin.post("/api/admin/payouts/undo", json={"studio_id": studio["id"], "month": month}).status_code == 200
        zen = [s for s in admin.get("/api/admin/overview").json()["studios"] if s["name"] == "Studio Zen"][0]
        assert admin.post("/api/admin/payouts", json={"studio_id": zen["id"], "month": month}).status_code == 422   # rien à reverser
        # --- nouvelle formule
        plan = {"name_fr": "Essai", "name_en": "Trial", "name_ar": "تجربة", "credits": 4, "price_dzd": 1800, "is_active": True, "sort": 0}
        assert admin.post("/api/admin/plans", json=plan).status_code == 200
        assert "Essai" in [p["name"][0] for p in member.get("/api/plans").json()]
        # --- exports et journal
        r = admin.get("/api/admin/export/members.csv")
        assert r.status_code == 200 and "lina@test.dz" in r.text and r.text.startswith("\ufeff") and "attachment" in r.headers["content-disposition"]
        assert "Espèces" in admin.get("/api/admin/export/payments.csv").text
        assert "Studio Test" in admin.get("/api/admin/export/statements.csv", params={"month": month}).text
        assert member.get("/api/admin/export/members.csv").status_code == 401
        actions = [l["action"] for l in admin.get("/api/admin/logs").json()]
        assert {"studio.update", "payout.paid", "payout.undo", "plan.create"} <= set(actions)


def test_forgot_password(monkeypatch):
    sent = []
    monkeypatch.setattr(logic, "send_mail", lambda to, kind, lang, **v: sent.append((to, kind, v)))
    with client() as c:
        body = {"email": "lina@test.dz"}
        # --- sans envoi d'e-mails configuré : la fonction est fermée
        assert c.post("/api/auth/forgot", json=body).status_code == 503
        monkeypatch.setattr(core.settings, "mail_from", "bonjour@gopass.test")
        monkeypatch.setattr(core.settings, "brevo_api_key", "k")
        assert c.get("/api/config").json()["mail"] is True
        # --- même réponse pour un compte inconnu, sans e-mail envoyé
        assert c.post("/api/auth/forgot", json={"email": "inconnu@test.dz"}).status_code == 200 and not sent
        assert c.post("/api/auth/forgot", json=body).status_code == 200
        to, kind, values = sent[0]
        assert to == "lina@test.dz" and kind == "reset" and "/#reinit=" in values["link"]
        token = values["link"].split("#reinit=")[1]
        # --- le lien ne sert pas de session et un jeton de session ne sert pas de lien
        c.cookies.set(core.COOKIE, token)
        assert c.get("/api/me").status_code == 401
        c.cookies.clear()
        uid = core.read_token(token)
        assert uid is None
        assert c.post("/api/auth/reset", json={"token": core.make_token(1), "new": "nouveaupasse1"}).status_code == 400
        assert c.post("/api/auth/reset", json={"token": token, "new": "court"}).status_code == 422
        # --- nouveau mot de passe, puis le lien est mort
        assert c.post("/api/auth/reset", json={"token": token, "new": "nouveaupasse1"}).status_code == 200
        assert c.post("/api/auth/reset", json={"token": token, "new": "encoreunautre1"}).status_code == 400
        assert c.post("/api/auth/login", json={"email": "lina@test.dz", "password": "motdepasse1"}).status_code == 401
        assert c.post("/api/auth/login", json={"email": "lina@test.dz", "password": "nouveaupasse1"}).status_code == 200
        c.post("/api/auth/logout")
        # --- frein : 3 demandes par heure et par adresse
        assert [c.post("/api/auth/forgot", json=body).status_code for _ in range(3)] == [200, 200, 429]
        # remet le mot de passe d'origine pour les autres tests
        login(c, "lina@test.dz", "nouveaupasse1")
        assert c.post("/api/auth/password", json={"current": "nouveaupasse1", "new": "motdepasse1"}).status_code == 200
